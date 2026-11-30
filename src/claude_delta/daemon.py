"""
Bridge daemon: the only process holding an open connection to Delta Chat
(deltachat-rpc-server). Serves the pending queue from sqlite (store.py) —
session chat creation, sending, receiving.

Configuration — environment variables:
  DELTA_ADDR, DELTA_PASSWORD  — bot mailbox
  DELTA_PEER_ADDR             — user's address(es), comma-separated (personal accounts)
  DELTA_ACCOUNTS_DIR          — where deltachat-core keeps its own db
  DELTA_STORE_DB              — path to the drop-box sqlite (store.py)
  DELTA_SPAWN_BACKENDS        — control-chat "/new-session" clients for the "code" agent
                                 (Claude Code CLI), "name=cmd,..." (default: proxy=claude-proxy,
                                 deep=claude-deep,mimo=claude-mimo,kimi=claude-kimi — this
                                 deployment's own wrapper scripts, override or clear for another)
  DELTA_SPAWN_PI_MODELS       — control-chat "/new-session" clients for the "pi" agent,
                                 "name=provider/model,..." (default: gpt=sub2api/gpt-6.2-sol,
                                 mimo=xiaomi/mimo-v2.6-pro — matches this deployment's
                                 DELTA_SPAWN_BACKENDS model choice for the same client name;
                                 unlike the "code" backends above, pi is natively
                                 multi-provider, so a client here is just a provider/model
                                 pair fed straight to `pi --provider --model`, no wrapper
                                 script). "/new-session <client> ..." with no agent word
                                 still means "code" (see _split_agent_client) — only
                                 "/new-session pi <client> ..." reaches this registry.
  DELTA_SPAWN_FOLDERS         — control-chat "/new-session"/"/list-folders" working
                                 directories, "name=path,..." (default: vault=~/obsidian_vault
                                 only — this deployment's own project folders, each
                                 presumably with its own .mcp.json; every path must already
                                 be trust-accepted for every backend in DELTA_SPAWN_BACKENDS)
  DELTA_SPAWN_DEFAULT_FOLDER  — which DELTA_SPAWN_FOLDERS name "/new-session" uses when
                                 none is given explicitly (default: vault)
  DELTA_SPAWN_READY_TIMEOUT_SEC — how long to wait for a spawned pane to
                                 start reading input before giving up (default: 20)
  DELTA_FILES_DIR             — fallback for files received in session chats when the
                                 session's own scratchpad can't be located (normally they
                                 go there, see attachments.py; default: ~/.local/share/claude-delta/files)
  DELTA_FILES_MAX_MB          — larger attachments are refused with a chat notice (default: 50)
  DELTA_FILES_KEEP_DAYS       — attachments older than this are removed (default: 14)
  DELTA_STT_IDLE_UNLOAD_SEC   — whisper model unloads after this long without a
                                 transcription, reloads on next voice message (default: 600)

Loop: every iteration (a few seconds) processes pending session_requests
and pending outbox, then checks for new messages across all armed
sessions. Once every FALLBACK_RESTART_SEC the daemon forces
stop_io()/start_io() — a safety net in case the core's internal IMAP
scheduler silently got stuck (see docs/design.md in the vault).
"""
import hashlib
import logging
import os
import re
import shlex
import signal
import subprocess
import sys
import time
import uuid

from . import attachments, mux, ocr, sleepinhibit, store, stt
from .bridge import Bridge
from .prompt_detect import (
    extract_context,
    extract_limit_notice,
    format_for_chat,
    format_limit_notice,
    is_limit_notice,
    is_permission_prompt,
)

VOICE_VIEW_TYPES = {"Voice", "Audio"}
IMAGE_VIEW_TYPES = {"Image", "Sticker"}

# Received-file storage (fallback root only), see attachments.py. Read at import like the
# DELTA_SPAWN_* settings below; every one has a working default.
FILES_DIR = os.environ.get("DELTA_FILES_DIR", attachments.DEFAULT_ROOT)
FILES_MAX_BYTES = int(float(os.environ.get("DELTA_FILES_MAX_MB", "50")) * 1024 * 1024)
FILES_KEEP_DAYS = float(os.environ.get("DELTA_FILES_KEEP_DAYS", "14"))
FILES_CLEANUP_INTERVAL_SEC = 6 * 3600

STT_IDLE_UNLOAD_SEC = float(os.environ.get("DELTA_STT_IDLE_UNLOAD_SEC", str(stt.IDLE_UNLOAD_SEC)))

LOOP_INTERVAL_SEC = 5
FALLBACK_RESTART_SEC = 10 * 60  # 10 minutes, see design.md

# /mode <target> — a chat command the daemon handles itself, never typed
# into the pane as a regular message (see _process_mode_commands). Only
# an explicit slash-command is recognized, deliberately not free-form
# text like "switch to manual": the daemon has no NLU, and matching
# loosely (bare "auto"/"manual" words) risks firing on an ordinary chat
# reply that happens to contain one.
# Four distinct modes (confirmed live 2026-09-08, see journal — an
# earlier version of this code wrongly merged "accept-edits" into
# "auto", a misread of the pane that made two real, different
# permission levels look like one flickering label). Ring order,
# Shift-Tab always moves forward: manual -> accept-edits -> plan -> auto.
_MODE_COMMAND_RE = re.compile(r"^/mode\s+(\S+)\s*$", re.IGNORECASE)
_MODE_ALIASES = {"acceptedits": "accept-edits", "edits": "accept-edits", "bypass": "auto"}
MODE_CYCLE_MAX_PRESSES = 6  # one full lap of the 4-state ring is 4, plus margin

# Sent as its own injected line right after every delivered batch (never
# merged into the delivered text itself — that stays verbatim, see
# mux.send_keys). Long sessions lose track of the standing /delta-chat
# rule (context compaction, or it just wasn't salient when the reply
# actually mattered) and answer normally instead of via `send` — the
# reply then never reaches the phone. Repeating the rule at the moment
# it's actually needed is cheaper than hoping it's still in attention
# from whenever `on` ran (reported live 2026-08-11: session replied
# in-pane only, chat never got a response).
#
# Deliberately just a stable, language-neutral tag, not the instruction
# text itself — the daemon has no business knowing what language a given
# session/skill runs in, and duplicating the rule's wording in both
# daemon.py and the skill doc would drift. What the tag *means* is
# documented exactly once, in deploy/commands/delta-chat.md, which
# `/delta-chat on` already reads and follows regardless of language.
_DELTA_CHAT_REMINDER_TAG = "[delta-chat:reminder]"

# Control-chat protocol (2026-09-14, see design.md "План: control-протокол
# через личные сообщения"): the bot's own 1:1 chat with the known peer —
# resolved once at startup via Bridge.control_chats() (one per peer) — accepts a small
# set of session-management commands, parsed here and never passed
# through to any tmux pane (there isn't one for this chat_id anyway, it's
# not in the sessions table). Same "no separate sender check" reasoning
# as the rest of this module's trust model: a 1:1 chat can only ever
# contain the bot and that one contact.
# Leading "/" optional and a short alias accepted alongside the full
# name (2026-09-14, on request — typing exact hyphenated command names
# on a phone keyboard was the actual complaint). Safe to loosen here
# specifically: this is the one chat that never reaches a tmux pane (see
# the trust-model comment above), so a false-positive match here costs
# nothing worse than an unexpected reply, never a misfired keystroke
# into someone's session. Unmatched text still falls through to
# _CONTROL_HELP (see _process_control_commands) — every miss is
# self-documenting, not a silent no-op.
_LIST_BACKENDS_COMMAND_RE = re.compile(r"^/?(?:list-backends|lb)\s*$", re.IGNORECASE)
_LIST_FOLDERS_COMMAND_RE = re.compile(r"^/?(?:list-folders|lf)\s*$", re.IGNORECASE)
_LIST_SESSIONS_COMMAND_RE = re.compile(r"^/?(?:list-sessions|ls)\s*$", re.IGNORECASE)
_DELETE_SESSION_COMMAND_RE = re.compile(r"^/?(?:delete-session|ds)\s+(\S+)\s*$", re.IGNORECASE)
_NEW_SESSION_COMMAND_RE = re.compile(r"^/?(?:new-session|ns)\s+(\S+)(?:\s+(.+))?$", re.IGNORECASE | re.DOTALL)

def _parse_name_value_pairs(spec: str) -> dict[str, str]:
    """"name=value,name=value" -> {name: value}. Shared parser for every
    control-chat registry below (backends, folders) — never hardcode
    these dicts themselves in source (2026-09-14 review: the backend set
    and the folder set are entirely this deployment's own choices, not
    something the daemon's logic should know by name) — the env file is
    the only place either is actually spelled out, same as every other
    host-specific value (DELTA_ADDR, DELTA_PEER_ADDR, ...)."""
    pairs = {}
    for pair in spec.split(","):
        name, sep, value = pair.strip().partition("=")
        if sep and name and value:
            pairs[name] = value
    return pairs


# Every backend wrapper this deployment knows how to spawn for the
# control-chat "/new-session" command, and the actual command each name runs.
# Each one carries its own CLAUDE_CONFIG_DIR (this daemon's default,
# battle-tested locally: proxy -> ~/.claude, deep -> ~/.claude-deepseek,
# mimo -> ~/.claude-mimo, kimi -> ~/.claude-kimi) — spawning the wrapper *script* by name here,
# never `claude` with flags reproduced in this file, so a config change
# in one wrapper (model, proxy, env) never needs mirroring here. Override
# via DELTA_SPAWN_BACKENDS in the env file for a different deployment
# (different wrapper names, or none at all) without touching source.
_BACKENDS = _parse_name_value_pairs(os.environ.get(
    "DELTA_SPAWN_BACKENDS", "proxy=claude-proxy,deep=claude-deep,mimo=claude-mimo,kimi=claude-kimi",
))

# Agent names "/new-session" accepts as an explicit first word (see
# _split_agent_client) — "code" is the Claude Code CLI path above
# (_BACKENDS, one wrapper script per client), "pi" is the pi coding
# agent, which talks to providers natively via --provider/--model, so
# its clients (_PI_MODELS below) are just provider/model pairs, not
# commands. Fixed in source, not env-configurable like _BACKENDS/_FOLDERS
# — these are the two multiplexer-spawnable agents this daemon's mux
# layer actually knows how to drive, not a deployment choice.
_AGENTS = frozenset({"pi", "code"})

# Clients for the "pi" agent — "name=provider/model,...", same shape as
# _BACKENDS but a provider/model pair instead of a command, since pi
# (unlike claude) takes the provider right on its command line and
# needs no per-client wrapper script. Checked fresh against
# ~/.pi/agent/models.json on every spawn (_pi_model_catalog_has) rather
# than trusted blind: that file is hand-edited and a renamed or removed
# model must surface as a clear control-chat error, not a pane left
# running a dead model.
_PI_MODELS = _parse_name_value_pairs(os.environ.get(
    "DELTA_SPAWN_PI_MODELS", "gpt=sub2api/gpt-6.2-sol,mimo=xiaomi/mimo-v2.6-pro",
))

# Working directories "/new-session" can spawn into, by name — this
# deployment's project folders, presumably each with its own .mcp.json
# (2026-09-14, on request). Every path here must already be
# trust-accepted for every backend in _BACKENDS: a fresh cwd's first-run
# trust dialog is a real risk — it isn't one of the shapes
# is_permission_prompt()/is_limit_notice() recognize, so it would sit on
# screen unforwarded and undetected, silently wedging the new session
# forever with nobody able to answer it. DEFAULT_FOLDER_NAME picks which
# entry "/new-session <backend> <task>" (no folder token) uses.
_FOLDERS = _parse_name_value_pairs(os.environ.get(
    "DELTA_SPAWN_FOLDERS", "vault=~/obsidian_vault",
))
DEFAULT_FOLDER_NAME = os.environ.get("DELTA_SPAWN_DEFAULT_FOLDER", "vault")

# Upper bound on mux.wait_ready() after opening a fresh pane — see its
# docstring for why this is a poll, not a sleep. A pane that never
# becomes ready within this bound (dead backend, bad API key, network
# down) gets reported back to the control chat instead of typed into blind.
SPAWN_READY_TIMEOUT_SEC = float(os.environ.get("DELTA_SPAWN_READY_TIMEOUT_SEC", "20"))

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("claude_delta.daemon")

_running = True

# session_id -> hash of the captured text seen on the *previous* poll but
# not yet confirmed stable (see _process_tmux_prompts). Not persisted —
# a daemon restart just costs one extra stability-wait cycle, harmless.
_pending_prompt_hash: dict[str, str] = {}

# session_ids where the *previous* poll saw neither shape (prompt nor
# limit banner) but a hash was still on record, so the clear hasn't been
# confirmed yet — mirrors _pending_prompt_hash's stability guard, but for
# the opposite transition. Without this, a single blank render frame
# between two polls of the *same still-open* prompt (tmux redraw/scroll
# racing the capture) got read as "resolved", and the prompt reappearing
# next poll then looked brand new and got re-forwarded — confirmed from
# logs 2026-08-20: chat 26 forwarded an identical #773636 prompt three
# times in ~90s (reliability pass 2026-08-27).
_pending_clear: set[str] = set()


def _hash_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "ignore")).hexdigest()


def _handle_signal(signum, frame):
    global _running
    log.info("получен сигнал %s, завершаюсь", signum)
    _running = False


_LAST_PEER_KEY = "last_peer_contact_id"


def _default_peer(db_path: str, peer_contact_ids: tuple[int, ...]) -> int | None:
    """Owner for a session armed from the terminal (no control chat to
    tell whose it is): the peer who last wrote to the bot — that's the
    account the user is on right now — else the first configured one."""
    last = store.get_state(db_path, _LAST_PEER_KEY)
    if last is not None and int(last) in peer_contact_ids:
        return int(last)
    return peer_contact_ids[0] if peer_contact_ids else None


def _process_session_requests(bridge: Bridge, db_path: str, peer_contact_ids: tuple[int, ...]):
    for req in store.pending_session_requests(db_path):
        session_id, name = req["session_id"], req["name"]
        try:
            peer = _default_peer(db_path, peer_contact_ids)
            if peer is None:
                raise RuntimeError("нет ни одного peer key-contact")
            chat_id = bridge.create_session_group(name, peer)
            store.fulfill_session_request(db_path, session_id, chat_id, peer)
            log.info("сессия %s: создан чат id=%s, peer contact_id=%s", session_id, chat_id, peer)
        except Exception as e:
            store.fail_session_request(db_path, session_id, repr(e))
            log.exception("сессия %s: ошибка создания чата", session_id)


def _process_renames(bridge: Bridge, db_path: str):
    for item in store.pending_renames(db_path):
        try:
            bridge.rename_chat(item["chat_id"], item["name"])
            store.mark_rename_applied(db_path, item["id"])
            log.info("сессия %s: чат %s переименован в %r", item["session_id"], item["chat_id"], item["name"])
        except Exception as e:
            store.mark_rename_error(db_path, item["id"], repr(e))
            log.exception("rename #%s: ошибка переименования", item["id"])


def _process_deletions(bridge: Bridge, db_path: str):
    for item in store.pending_deletions(db_path):
        try:
            bridge.delete_chat(item["chat_id"])
            store.mark_deletion_applied(db_path, item["id"])
            # No chat left to ever rearm back into — unlike disarm, this
            # drops the row entirely (see store.remove_session).
            store.remove_session(db_path, item["session_id"])
            log.info("сессия %s: чат %s удалён по команде", item["session_id"], item["chat_id"])
        except Exception as e:
            store.mark_deletion_error(db_path, item["id"], repr(e))
            log.exception("deletion #%s: ошибка удаления чата", item["id"])


def _format_backend_list() -> str:
    code = ("\n".join(f"  {name} -> {cmd}" for name, cmd in _BACKENDS.items())
            if _BACKENDS else "  не настроено (DELTA_SPAWN_BACKENDS пуст)")
    pi = ("\n".join(f"  {name} -> {spec}" for name, spec in _PI_MODELS.items())
          if _PI_MODELS else "  не настроено (DELTA_SPAWN_PI_MODELS пуст)")
    return f"code:\n{code}\npi:\n{pi}"


def _split_agent_client(token: str, rest: str) -> tuple[str, str, str]:
    """token/rest are exactly what _NEW_SESSION_COMMAND_RE captured, i.e.
    "ns <token> <rest...>". "ns <client> ..." — token not an agent name —
    implies agent="code", this deployment's original one-token form, kept
    working rather than broken by adding the agent word. "ns pi <client>
    ..." / "ns code <client> ..." name the agent explicitly and take the
    client from rest's first word. Same "look it up in the registry,
    don't guess" pattern as _split_folder_and_task: _AGENTS is the only
    thing consulted, nothing inferred from what the client name looks
    like."""
    if token.lower() in _AGENTS:
        client, _, new_rest = (rest or "").strip().partition(" ")
        return token.lower(), client, new_rest
    return "code", token, rest


def _pi_model_catalog_has(provider: str, model: str) -> bool:
    """True if `pi --list-models <provider>/<model>` lists this exact
    pair right now. Queried fresh on every spawn rather than trusted from
    DELTA_SPAWN_PI_MODELS alone — ~/.pi/agent/models.json is hand-edited,
    and a renamed/removed model there must surface as a clear
    control-chat error, not a pane left running a dead model (same
    "don't type blind into something that might not be there" principle
    as wait_ready below). Exact-equality match on the first two columns,
    not just "did the query return something": pi's search is fuzzy, so
    e.g. "xiaomi/mimo-v2.6-pro" also matches
    "xiaomi/mimo-v2.6-pro-ultraspeed" in the output.

    No separate `pi auth check` call: gpt/mimo (DELTA_SPAWN_PI_MODELS'
    only entries as of 2026-11-30) are both static-API-key providers
    baked straight into models.json, so catalog presence already implies
    readiness. An OAuth-style provider added later would need that
    check added back just for itself.
    """
    try:
        out = subprocess.run(["pi", "--list-models", f"{provider}/{model}"],
                             capture_output=True, text=True, timeout=10, check=True).stdout
    except Exception:
        log.exception("pi --list-models %s/%s: не удалось выполнить", provider, model)
        return False
    for line in out.splitlines()[1:]:
        cols = line.split()
        if len(cols) >= 2 and cols[0] == provider and cols[1] == model:
            return True
    return False


# The armed-chat behavioral contract (ask via `send` instead of stopping,
# proactive updates, what the [delta-chat:reminder] tag means, ...) lives
# in ~/.claude/commands/delta-chat.md for the "code" agent — but that's a
# Claude Code slash command, invisible to a pi session (different
# extension/skill system entirely, no shared discovery). Without an
# equivalent, a /new-session pi session gets the exact same forwarded
# prompts and injected chat text as a code session, with no way to know
# what any of it means. This file is pi's version of that contract,
# fed in via --append-system-prompt at spawn time (see _handle_new_command)
# — trimmed to just the behavioral rules, since the on/check/off dispatch
# mechanics it skips are already done by the daemon itself for a
# /new-session spawn (chat created, session registered) before the pane
# ever starts.
_PI_CONTEXT_PATH = os.path.normpath(os.path.join(
    os.path.dirname(__file__), "..", "..", "deploy", "pi-delta-chat-context.md"))


def _pi_system_prompt(session_id: str) -> str | None:
    """Text for pi's --append-system-prompt, with {SESSION_ID} filled in
    so it can call `claude-delta send/send-file/rename/close` with a
    literal session_id — pi has no $CLAUDE_CODE_SESSION_ID-equivalent env
    var for cli.py's _session_id() to fall back on. None (logged, not
    raised) if the file can't be read: the pi session still starts, just
    without knowing the armed-chat contract — better than refusing to
    spawn over a missing doc file."""
    try:
        with open(_PI_CONTEXT_PATH, encoding="utf-8") as f:
            text = f.read()
    except OSError:
        log.exception("не удалось прочитать %s — pi-сессия поднимется без контекста armed-чата",
                       _PI_CONTEXT_PATH)
        return None
    return text.replace("{SESSION_ID}", session_id)


def _format_folder_list() -> str:
    if not _FOLDERS:
        return "папки не настроены (DELTA_SPAWN_FOLDERS пуст)"
    lines = []
    for name, path in _FOLDERS.items():
        default_tag = " (по умолчанию)" if name == DEFAULT_FOLDER_NAME else ""
        lines.append(f"{name} -> {path}{default_tag}")
    return "\n".join(lines)


def _split_folder_and_task(rest: str) -> tuple[str, str]:
    """rest is everything "/new-session <backend>" received after the
    backend name. If its first word names a configured folder (_FOLDERS),
    that's the folder and everything after it is the task; otherwise the
    whole thing is the task and DEFAULT_FOLDER_NAME applies. Same
    "look it up in the registry, don't guess" pattern as backend
    selection — no fuzzy distinction between "a folder name" and "the
    first word of a task that happens to also be one", the registry
    itself decides."""
    rest = rest.strip()
    if not rest:
        return DEFAULT_FOLDER_NAME, ""
    first, _, remainder = rest.partition(" ")
    if first in _FOLDERS:
        return first, remainder.strip()
    return DEFAULT_FOLDER_NAME, rest


def _format_session_list(db_path: str, peer_contact_id: int) -> str:
    sessions = store.all_sessions(db_path, peer_contact_id)
    if not sessions:
        return "нет ни одной сессии"
    lines = [
        f"{s['session_id'][:8]}  {s['status']}  chat={s['chat_id']}  tmux={s.get('tmux_target') or '—'}"
        for s in sessions
    ]
    return "\n".join(lines)


def _handle_delete_command(db_path: str, prefix: str, peer_contact_id: int) -> str:
    sess = store.find_session_by_prefix(db_path, prefix, peer_contact_id)
    if sess is None:
        return f"не нашёл однозначную сессию по {prefix!r} — сверься с /list-sessions"
    store.enqueue_deletion(db_path, sess["session_id"], sess["chat_id"])
    return f"удаляю чат сессии {prefix} (chat_id={sess['chat_id']})"


def _handle_new_command(bridge: Bridge, db_path: str, token: str, rest: str,
                        peer_contact_id: int) -> str:
    """token/rest are exactly what _NEW_SESSION_COMMAND_RE captured — see
    _split_agent_client for how the agent word is optional. What's left
    of rest after that is "[folder] [task]", see _split_folder_and_task.
    Both folder and task are optional independent of each other:
    "/new-session deep" (default folder, no task), "/new-session deep
    pirelli" (folder, no task), "/new-session deep pirelli чини баг"
    (both), "/new-session deep чини баг" (default folder, task — "чини"
    isn't a configured folder name so the whole rest stays the task). No
    task just spins the session up and leaves it waiting; the user then
    talks to it normally through its own (freshly created) group chat,
    same as any other session — skips the wait_ready/send_keys dance
    entirely in that case, nothing to type yet so nothing to wait ready
    for."""
    agent, client, rest = _split_agent_client(token, rest)
    # Generated here, not just before spawn_cmd below, because the pi
    # branch needs it already baked into --append-system-prompt (see
    # _pi_system_prompt) — pi has no $CLAUDE_CODE_SESSION_ID-equivalent
    # env var for `claude-delta send` to fall back on, so the session_id
    # has to be spelled out verbatim for it up front.
    session_id = str(uuid.uuid4())

    if agent == "code":
        cmd = _BACKENDS.get(client.lower())
        if cmd is None:
            return f"не знаю клиента {client!r} для code — есть {', '.join(_BACKENDS)}"
    else:  # agent == "pi"
        spec = _PI_MODELS.get(client.lower())
        if spec is None:
            return f"не знаю клиента {client!r} для pi — есть {', '.join(_PI_MODELS)}"
        provider, _, model = spec.partition("/")
        if not _pi_model_catalog_has(provider, model):
            return (f"{provider}/{model} (клиент {client!r} для pi) не нашёл в каталоге pi "
                    f"прямо сейчас — сверься с `pi --list-models` и DELTA_SPAWN_PI_MODELS")
        cmd = f"pi --provider {provider} --model {model}"
        prompt = _pi_system_prompt(session_id)
        if prompt:
            cmd += f" --append-system-prompt {shlex.quote(prompt)}"

    folder_name, task = _split_folder_and_task(rest)
    cwd = _FOLDERS.get(folder_name)
    if cwd is None:
        return f"не знаю папку {folder_name!r} — есть {', '.join(_FOLDERS)} (проверь DELTA_SPAWN_DEFAULT_FOLDER)"

    # expanduser THEN quote — folder names/paths can (and do: project
    # names in this deployment are Russian phrases with spaces) contain
    # spaces; quoting a literal "~/..." would break tilde expansion
    # since that only happens unquoted, so expand first, quote the
    # already-absolute result.
    cwd_arg = shlex.quote(os.path.expanduser(cwd))
    spawn_cmd = f"cd {cwd_arg} && {cmd} --session-id {session_id}"
    try:
        mux_name = mux.default_backend().NAME
        target = mux.spawn_session(spawn_cmd, name=f"delta-{session_id[:8]}")
    except Exception:
        log.exception("сессия %s: не удалось поднять панель (%s, DELTA_MUX=%s)",
                      session_id, cmd, os.environ.get("DELTA_MUX", "tmux"))
        return "не получилось поднять новую сессию (см. DELTA_MUX и лог демона)"

    chat_name = task[:60] if task else f"{cmd} — {session_id[:8]}"
    try:
        chat_id = bridge.create_session_group(chat_name, peer_contact_id)
    except Exception:
        log.exception("сессия %s: чат не создан, но панель %s уже открыта", session_id, target)
        return f"панель поднята ({mux_name}), но чат создать не вышло — см. лог демона (панель осталась, прибрать вручную)"

    store.create_session_direct(db_path, session_id, chat_id, target, peer_contact_id)

    if not task:
        # Nothing to type in — the pane is left exactly as the backend
        # started it, and this session behaves like any other armed one
        # from here on: the user just writes into its (now-promoted)
        # group chat, normal delivery picks it up.
        store.enqueue_outbox(db_path, session_id, chat_id, f"сессия {session_id[:8]} поднята ({cmd}), жду задачу")
        log.info("сессия %s: создана по команде /new-session %s %s %s без задачи, панель %s",
                 session_id, agent, client, folder_name, target)
        return f"поднимаю {cmd} в {folder_name}, session={session_id[:8]}, без задачи — пиши прямо в её чат"

    # Block here until the pane's status line proves the TUI is actually
    # reading keystrokes (see mux.wait_ready) — typing blind into a pane
    # that hasn't switched stdin to raw mode yet risked losing the first
    # message outright (see design.md). This holds up the daemon's main
    # loop for the wait, same trade-off cycle_to_mode already makes
    # elsewhere in this codebase for tmux interactions.
    if not mux.wait_ready(target, timeout_sec=SPAWN_READY_TIMEOUT_SEC):
        log.warning("сессия %s: панель %s не отдала признаков готовности за %sс",
                     session_id, target, SPAWN_READY_TIMEOUT_SEC)
        store.enqueue_outbox(
            db_path, session_id, chat_id,
            f"сессия поднята, но панель не откликнулась за {SPAWN_READY_TIMEOUT_SEC:.0f}с — "
            "возможно, ещё стартует или бэкенд не поднялся; напиши сюда сама задача, когда будет видно ответ",
        )
        return f"session={session_id[:8]}: панель не ответила за {SPAWN_READY_TIMEOUT_SEC:.0f}с — см. чат"

    try:
        mux.send_keys(target, task)
    except Exception:
        log.exception("сессия %s: чат и окно созданы, но задачу напечатать не вышло", session_id)
        store.enqueue_outbox(
            db_path, session_id, chat_id,
            "сессия поднята, но задачу напечатать не вышло — набери её сюда ещё раз",
        )
        return f"session={session_id[:8]} поднята, но задачу напечатать не вышло — см. чат"

    store.enqueue_outbox(db_path, session_id, chat_id, f"сессия {session_id[:8]} поднята ({cmd})")
    log.info("сессия %s: создана по команде /new-session %s %s %s, панель %s",
             session_id, agent, client, folder_name, target)
    return f"поднимаю {cmd} в {folder_name}, session={session_id[:8]}, задача отправлена"


def _control_help() -> str:
    """Built fresh, not a module-level constant: the client lists must
    track _BACKENDS/_PI_MODELS (DELTA_SPAWN_BACKENDS/DELTA_SPAWN_PI_MODELS),
    same reasoning as _format_backend_list — a hint listing stale client
    names is worse than no hint."""
    return (
        "команды (слэш необязателен):\n"
        "list-backends / lb\n"
        "list-folders / lf\n"
        "list-sessions / ls\n"
        "delete-session <id> / ds <id>\n"
        "new-session [pi|code] <клиент> [папка] [задача] / ns [pi|code] <клиент> [папка] [задача]\n"
        f"  code: {', '.join(_BACKENDS) or '(не настроено)'}\n"
        f"  pi: {', '.join(_PI_MODELS) or '(не настроено)'}\n"
        "  без pi|code — как раньше, клиент для code (напр. ns mimo personal)"
    )


def _process_control_commands(bridge: Bridge, db_path: str, control_chat_id: int,
                              peer_contact_id: int):
    """Control-chat command dispatcher — see the module-level comment
    above _LIST_BACKENDS_COMMAND_RE for the trust model. Runs
    independently of the armed_sessions loop that every other _process_*
    function here iterates: this chat_id is deliberately never a
    session's chat_id, so _process_tmux_delivery would never reach it
    even if left unconsumed."""
    msgs = store.peek_unconsumed(db_path, control_chat_id)
    if not msgs:
        return
    for m in msgs:
        text = m["text"].strip()
        try:
            if _LIST_BACKENDS_COMMAND_RE.match(text):
                reply = _format_backend_list()
            elif _LIST_FOLDERS_COMMAND_RE.match(text):
                reply = _format_folder_list()
            elif _LIST_SESSIONS_COMMAND_RE.match(text):
                reply = _format_session_list(db_path, peer_contact_id)
            elif match := _DELETE_SESSION_COMMAND_RE.match(text):
                reply = _handle_delete_command(db_path, match.group(1), peer_contact_id)
            elif match := _NEW_SESSION_COMMAND_RE.match(text):
                rest = (match.group(2) or "").strip()
                reply = _handle_new_command(bridge, db_path, match.group(1), rest, peer_contact_id)
            else:
                reply = _control_help()
        except Exception:
            # Defense in depth on top of mux.wait_ready's own fix
            # (2026-09-14): whatever the cause, an unhandled exception
            # here must never leave the message unconsumed — that's what
            # turned one bad "/new-session" into a spawn-a-pane-every-tick retry
            # storm that ran for ~6 minutes and created 64 chats before
            # anyone noticed (see design.md). mark_consumed below is
            # unconditional specifically so this can never repeat for
            # *any* future exception, not just the one already fixed.
            log.exception("control-команда %r: необработанная ошибка", text[:80])
            reply = "внутренняя ошибка при выполнении команды — см. лог демона"
        store.mark_consumed(db_path, "control", [m["id"]])
        store.enqueue_outbox(db_path, "control", control_chat_id, reply)


def _process_outbox(bridge: Bridge, db_path: str):
    for item in store.pending_outbox(db_path):
        try:
            if item.get("file"):
                bridge.send_file(item["chat_id"], item["file"], item["text"])
            else:
                bridge.send_text(item["chat_id"], item["text"])
            store.mark_outbox_sent(db_path, item["id"])
            log.info("outbox #%s отправлен в чат %s", item["id"], item["chat_id"])
        except Exception as e:
            store.mark_outbox_error(db_path, item["id"], repr(e))
            log.exception("outbox #%s: ошибка отправки", item["id"])


def _attachment_suffix(msg: dict, sess: dict, log_label: str) -> str:
    """Saves msg's attachment (see attachments.py) and returns the
    " <path> (<mime>, <size>)" fragment for the injected text. Failure
    modes stay visible in the text itself — a silently dropped file would
    look to the user like the session ignored it."""
    src = msg["file"]
    try:
        cwd = mux.pane_path(sess["tmux_target"]) if sess.get("tmux_target") else None
        dest_dir = attachments.session_dir(sess["session_id"], cwd, FILES_DIR, msg["chat_id"])
        dest = attachments.save(src, dest_dir, msg["id"], FILES_MAX_BYTES)
    except attachments.TooLarge as e:
        size = attachments.human_size(e.args[0])
        log.warning("сессия %s: файл msg_id=%s слишком большой (%s)", log_label, msg["id"], size)
        return f" не сохранён: {size} больше лимита {attachments.human_size(FILES_MAX_BYTES)}"
    except Exception:
        log.exception("сессия %s: ошибка сохранения файла msg_id=%s", log_label, msg["id"])
        return " не сохранён (ошибка на стороне демона)"
    meta = ", ".join(p for p in (msg.get("file_mime"), attachments.human_size(os.path.getsize(dest))) if p)
    log.info("сессия %s: файл msg_id=%s сохранён в %s", log_label, msg["id"], dest)
    return f" {dest} ({meta})"


def _process_inbox(bridge: Bridge, db_path: str, control_chat_ids: frozenset[int] = frozenset(),
                   peer_contact_ids: frozenset[int] = frozenset()):
    """One account-wide fetch (see Bridge.fetch_all_fresh_messages),
    routed to armed sessions by chat_id — replaces the old per-session
    chat.get_messages() loop (reliability pass 2026-08-10, see the
    docstring on fetch_all_fresh_messages for why that scaled badly).

    control_chat_ids (2026-09-14): the extra chat_ids worth storing
    messages for even though it's never in the sessions table — without
    it, _process_control_commands would starve forever (peek_unconsumed
    on a chat_id nothing ever wrote to). Also why this function can no
    longer bail out early just because there are no armed sessions: the
    control chat matters *most* exactly when nothing is armed yet (that's
    when "/new-session" gets used).

    peer_contact_ids (2026-10-11): routing by chat_id alone trusted
    whoever is a member of a session group — but any Delta Chat group
    member can add others (incl. via the group's QR invite), and their
    messages would then be typed straight into the tmux pane. Only
    messages from a peer's key-contact are accepted; with no peer
    resolved (empty set) nothing is, fail closed. Both arguments are
    sets (one control chat per peer, 2026-10-12) — membership stays O(1)
    per message. A session chat additionally accepts only its own peer
    (sessions.peer_contact_id; NULL on legacy rows = any peer). The last
    accepted sender is remembered as the default owner for sessions
    armed from the terminal (see _default_peer)."""
    sessions_by_chat = {s["chat_id"]: s for s in store.armed_sessions(db_path)}
    if not sessions_by_chat and not control_chat_ids:
        return

    processed_by_chat: dict[int, list[int]] = {}
    for msg in bridge.fetch_all_fresh_messages():
        chat_id = msg["chat_id"]
        sess = sessions_by_chat.get(chat_id)
        if sess is None and chat_id not in control_chat_ids:
            # Not an armed session's chat and not the control chat (old
            # test/closed chat) — fetch_all_fresh_messages already marked
            # it seen account-wide; nothing else to do with it here.
            continue
        owner = sess.get("peer_contact_id") if sess else None
        if msg["from_id"] not in peer_contact_ids or (owner is not None and msg["from_id"] != owner):
            log.warning("чат %s: сообщение msg_id=%s от contact_id=%s — не peer этого чата, отброшено",
                        chat_id, msg["id"], msg["from_id"])
            continue
        store.set_state(db_path, _LAST_PEER_KEY, str(msg["from_id"]))
        log_label = sess["session_id"] if sess else "control"
        text = msg["text"]
        if msg["view_type"] in VOICE_VIEW_TYPES and msg["file"]:
            try:
                transcript = stt.transcribe(msg["file"])
                text = f"[голосовое] {transcript}"
            except Exception:
                log.exception("сессия %s: ошибка распознавания msg_id=%s", log_label, msg["id"])
                text = "[голосовое — распознать не удалось]"
        elif msg["view_type"] in IMAGE_VIEW_TYPES and msg["file"]:
            caption = msg["text"].strip() if msg["text"] else ""
            try:
                recognized = ocr.recognize(msg["file"])
                body = " — ".join(p for p in (caption, recognized) if p) or "текст не найден"
            except Exception:
                log.exception("сессия %s: ошибка OCR msg_id=%s", log_label, msg["id"])
                body = f"{caption} (распознать не удалось)" if caption else "распознать не удалось"
            text = f"[изображение] {body}"
            if sess is not None:
                text += _attachment_suffix(msg, sess, log_label)
        elif msg["file"] and sess is not None:
            # Any other attachment (PDF, office, log, archive, ...): the
            # session gets a stable path to open, not the content itself.
            caption = msg["text"].strip() if msg["text"] else ""
            text = f"[файл]{_attachment_suffix(msg, sess, log_label)}"
            if caption:
                text += f" — {caption}"
        store.store_inbox_message(db_path, chat_id, msg["id"], text)
        log.info("сессия %s: новое сообщение (msg_id=%s) %r", log_label, msg["id"], text[:60])
        processed_by_chat.setdefault(chat_id, []).append(msg["id"])

    # Delete only after everything (including STT) has been processed —
    # see the comment in Bridge.delete_processed.
    for chat_id, ids in processed_by_chat.items():
        try:
            bridge.delete_processed(ids)
        except Exception:
            log.exception("чат %s: ошибка удаления обработанных сообщений", chat_id)


def _live_target(db_path: str, sess: dict) -> str | None:
    """The session's pane target if the pane is still there — possibly
    under a new id, re-stored here (herdr `pane move` re-ids a pane, see
    mux.relocate) — or None when it's really gone. Only the two
    dispatcher loops that tear a session down on None use this; nothing
    else may decide a pane is dead."""
    target = sess["tmux_target"]
    if mux.pane_alive(target):
        return target
    moved = mux.relocate(target, sess["session_id"])
    if moved and moved != target and mux.pane_alive(moved):
        log.info("сессия %s: панель переехала %s -> %s", sess["session_id"], target, moved)
        store.retarget(db_path, sess["session_id"], moved)
        return moved
    return None


def _clear_pane_state(db_path: str, session_id: str, chat_id: int):
    """A session's pane was confirmed gone (_live_target() is None, the
    only condition either call site below uses this under) —
    disarms it and queues its chat for deletion, on top of dropping every
    tmux-registration-scoped bit of state (both dedup hashes, both
    stability-pending entries).

    Healthcheck added 2026-09-14, on request: previously this only
    cleared tmux_target and left the session 'armed' forever — nothing
    was ever listening again, but nothing said so either. Two sessions
    sat exactly like that for about a month before being found by manual
    /list-sessions inspection and cleaned by hand. Same deletion queue
    /delete-session and cli.cmd_close already use (store.enqueue_deletion)
    — actual chat.delete() happens later, in _process_deletions; it is
    local to the bot's own account only (see Bridge.delete_chat)."""
    store.disarm_session(db_path, session_id)
    store.clear_tmux(db_path, session_id)
    store.enqueue_deletion(db_path, session_id, chat_id)
    _pending_prompt_hash.pop(f"{session_id}:last_prompt_hash", None)
    _pending_prompt_hash.pop(f"{session_id}:last_limit_hash", None)
    _pending_clear.discard(session_id)


def _process_tmux_prompts(db_path: str):
    """tmux dispatcher: detects the harness's permission prompt in
    registered panes and forwards it verbatim to Delta Chat — without
    this step the session physically cannot reach the chat itself while
    it's blocked on the dialog (see design.md, "Architectural pivot")."""
    for sess in store.armed_sessions(db_path):
        target = sess.get("tmux_target")
        if not target:
            continue
        session_id, chat_id = sess["session_id"], sess["chat_id"]

        target = _live_target(db_path, sess)
        if target is None:
            log.info("сессия %s: панель %s больше не существует, разоружаю и удаляю чат",
                     session_id, sess["tmux_target"])
            _clear_pane_state(db_path, session_id, chat_id)
            continue

        try:
            text = mux.capture_pane(target)
        except Exception:
            log.exception("сессия %s: ошибка capture-pane на %s", session_id, target)
            continue

        # Two independent shapes worth forwarding: an interactive
        # permission prompt (cursor + numbered options — needs a
        # decision), or a passive usage-limit banner (no options — just
        # tells the human why the session went quiet, see
        # prompt_detect.is_limit_notice for why it needs its own check).
        # Separate hash columns (last_prompt_hash/last_limit_hash) — a
        # banner can sit underneath a prompt that opens and resolves on
        # top of it; sharing one column meant the banner's dedup got
        # clobbered by the prompt's and got re-sent every time the prompt
        # cleared (reliability pass 2026-08-10).
        if is_permission_prompt(text):
            # Whatever transient blank frame may have been on record
            # (the pane clearly shows a prompt right now) is moot —
            # discard it so a later real blank frame gets its own full
            # two-poll confirmation instead of inheriting this one.
            _pending_clear.discard(session_id)
            hash_field = "last_prompt_hash"
            # Hashing extract_context (includes the command/tool detail),
            # not just the cursor-line-onward tail — two different Bash
            # approvals that happen to share the same "1. Yes / 2. No"
            # options previously hashed identically and the second one
            # silently never got forwarded (confirmed on real fixtures,
            # reliability pass 2026-08-10). extract_context already stops
            # at the harness's rule line, so it's not reintroducing the
            # earlier animated-scrollback instability — that lived above
            # the rule line, outside extract_context's range.
            hash_source = extract_context(text)
            forward_text = format_for_chat(text)
        elif is_limit_notice(text):
            _pending_clear.discard(session_id)
            hash_field = "last_limit_hash"
            hash_source = extract_limit_notice(text)
            forward_text = format_limit_notice(text)
        else:
            # Neither shape is showing — whatever was last known is
            # *probably* resolved (by *some* means, not necessarily our
            # own injection, e.g. answered directly at the keyboard).
            # Stale "still waiting" state otherwise breaks the next
            # distinct occurrence's dedup and misleads delivery-time
            # decisions. But a single blank poll is exactly as unreliable
            # here as it is for a freshly-appearing prompt (mid-render
            # capture, tmux redraw/scroll) — clearing on it immediately
            # made the *same* still-open prompt look brand new the
            # moment it reappeared next poll, and get re-forwarded
            # (confirmed 2026-08-20, see _pending_clear's docstring). So
            # this needs the same two-poll confirmation _pending_prompt_hash
            # already gives new prompts, just for the opposite transition.
            if sess.get("last_prompt_hash") or sess.get("last_limit_hash"):
                if session_id in _pending_clear:
                    store.set_last_prompt_hash(db_path, session_id, None)
                    store.set_last_limit_hash(db_path, session_id, None)
                    _pending_prompt_hash.pop(f"{session_id}:last_prompt_hash", None)
                    _pending_prompt_hash.pop(f"{session_id}:last_limit_hash", None)
                    _pending_clear.discard(session_id)
                else:
                    _pending_clear.add(session_id)
            else:
                _pending_clear.discard(session_id)
            continue

        h = _hash_text(hash_source)
        pending_key = f"{session_id}:{hash_field}"
        if h == sess.get(hash_field):
            continue  # this exact prompt/banner was already forwarded
        if _pending_prompt_hash.get(pending_key) != h:
            # First time seeing this text — wait for confirmation on the
            # next poll that it's stable (guards against capturing
            # mid-render).
            _pending_prompt_hash[pending_key] = h
            continue

        try:
            # Into the outbox, the same path as regular outgoing messages
            # (_process_outbox) — don't duplicate error handling/retries.
            store.enqueue_outbox(db_path, session_id, chat_id, forward_text)
        except Exception:
            log.exception("сессия %s: ошибка форвардинга промпта", session_id)
            continue
        if hash_field == "last_prompt_hash":
            store.set_last_prompt_hash(db_path, session_id, h)
        else:
            store.set_last_limit_hash(db_path, session_id, h)
        _pending_prompt_hash.pop(pending_key, None)
        log.info("сессия %s: %s форварднут в чат %s", session_id, hash_field, chat_id)


# Design note (2026-08-10): earlier versions of this function tagged
# non-dialog injections ("[Delta Chat] ...", later with an embedded
# `send` command) so the session could tell a phone message apart from
# direct keyboard input. Reverted on request — the point of tmux
# injection is to be *indistinguishable* from someone physically typing:
# raw text in, Enter, exactly what a human at the keyboard would produce,
# queued by the harness's own input handling rather than landing wherever
# the cursor happens to be. What the session does with any given turn
# (mirror a reply back to the chat, stay quiet, etc.) is entirely
# delta-chat.md's judgment call — no code-side tagging or nudging.
def _process_mode_commands(db_path: str):
    """Intercepts /mode <target> chat messages before regular tmux
    delivery would type them into the pane as a normal message — handled
    entirely here instead, via mux.cycle_to_mode(), and answered with a
    chat reply (never injected into the pane).

    This exists specifically to keep the running Claude Code session out
    of the loop: a session pressing Shift-Tab itself and landing mid-ring
    on Plan Mode gets gated by the harness on its very next tool call,
    turning one mode switch into an expensive forced ExitPlanMode
    round-trip (confirmed live, repeatedly, 2026-09-08 — see journal).
    The daemon is a plain process with no such gate; mux.cycle_to_mode()
    can press through Plan Mode as many times as it needs and only ever
    reports the final state once it's done, so the session's next tool
    call (whenever that happens) sees a settled mode, never a transient
    one, regardless of what the ring did in between."""
    for sess in store.armed_sessions(db_path):
        target = sess.get("tmux_target")
        if not target:
            continue
        session_id, chat_id = sess["session_id"], sess["chat_id"]

        msgs = store.peek_unconsumed(db_path, chat_id)
        if not msgs:
            continue
        if not mux.pane_alive(target):
            continue  # _process_tmux_prompts/_process_tmux_delivery already log+clear this

        for m in msgs:
            match = _MODE_COMMAND_RE.match(m["text"].strip())
            if not match:
                continue
            requested = match.group(1).lower()
            want = _MODE_ALIASES.get(requested, requested)
            if want not in mux._MODE_MARKERS:
                reply = f"не знаю режим {requested!r} — есть {', '.join(mux._MODE_MARKERS)}"
                reached = None
            elif is_permission_prompt(mux.capture_pane(target)):
                # Found live 2026-09-08: pressing Shift-Tab while a Y/N
                # permission prompt is showing overwrites the status
                # line with the prompt itself — cycle_to_mode's parser
                # sees neither manual/auto/plan text at all and burns
                # every attempt returning None, and what Shift-Tab
                # actually does to an *open* prompt's own key handling is
                # unknown (could silently pick an option) — not worth
                # risking. Refuse instead of pressing blindly; the user
                # resolves the prompt (through the forwarded prompt
                # message itself) and just resends /mode.
                reply = "сейчас открыт permission-промпт — сначала ответь на него, потом снова /mode"
                reached = None
            else:
                try:
                    reached = mux.cycle_to_mode(target, want, max_presses=MODE_CYCLE_MAX_PRESSES)
                except Exception:
                    log.exception("сессия %s: ошибка cycle_to_mode(%s)", session_id, want)
                    reached = None
                reply = (
                    f"режим: {reached}" if reached == want
                    else f"не дожал до {want} за {MODE_CYCLE_MAX_PRESSES} попыток, сейчас: {reached}"
                )
            # A distinct consumer tag, same reasoning as
            # dispatcher:<session_id> in _process_tmux_delivery — this
            # message must not also be typed into the pane by that path.
            store.mark_consumed(db_path, f"mode-command:{session_id}", [m["id"]])
            store.enqueue_outbox(db_path, session_id, chat_id, reply)
            log.info("сессия %s: /mode %s -> %s", session_id, requested, reached)


def _process_tmux_delivery(db_path: str):
    """Injects Delta Chat replies directly into the tmux pane — replaces
    the in-session /loop poll entirely for tmux-registered sessions.

    Uses peek_unconsumed/mark_consumed rather than the atomic
    fetch_unconsumed: a message must only count as delivered once
    send_keys has actually run. Marking it consumed at read time (the
    original approach — same pattern manual CLI `check` still uses,
    fine there since printing to stdout can't itself fail) meant a dead
    pane between the read and the send lost the message outright — and
    by then the only other copy, on the bot's mail server, had already
    been deleted by _process_inbox (reliability pass 2026-08-10)."""
    for sess in store.armed_sessions(db_path):
        target = sess.get("tmux_target")
        if not target:
            continue
        session_id, chat_id = sess["session_id"], sess["chat_id"]

        # A separate "consumer" tag — doesn't collide with manual CLI
        # `check` (that one uses consumed_by=session_id; here — its own
        # prefix) *for messages neither has claimed yet*. Once either
        # side claims a message it's gone for the other — by design,
        # each message should be delivered through exactly one path for
        # a given session, not both.
        msgs = store.peek_unconsumed(db_path, chat_id)
        if not msgs:
            continue

        target = _live_target(db_path, sess)
        if target is None:
            log.info("сессия %s: панель %s больше не существует, разоружаю и удаляю чат",
                     session_id, sess["tmux_target"])
            _clear_pane_state(db_path, session_id, chat_id)
            continue

        consumer = f"dispatcher:{session_id}"
        delivered_any = False
        for m in msgs:
            try:
                mux.send_keys(target, m["text"])
            except Exception:
                log.exception("сессия %s: ошибка send-keys в %s", session_id, target)
                break  # leave this and later messages unconsumed — retried next tick, in order
            store.mark_consumed(db_path, consumer, [m["id"]])
            log.info("сессия %s: ответ инжектирован в %s: %r", session_id, target, m["text"][:60])
            delivered_any = True

        if delivered_any:
            try:
                mux.send_keys(target, _DELTA_CHAT_REMINDER_TAG)
            except Exception:
                log.exception("сессия %s: не удалось отправить напоминание в %s", session_id, target)
        # Deliberately NOT resetting last_prompt_hash/last_limit_hash
        # here (earlier versions did, unconditionally, "the pane
        # changed"). If the reply didn't actually resolve the dialog —
        # free text the harness didn't accept, or delivery raced a
        # detection poll — the prompt is still showing next tick with
        # the *same* content, and resetting the hash made it look "new"
        # again: same prompt re-forwarded roughly every 10s until
        # someone answers it for real (confirmed live 2026-08-10 — the
        # rapid-fire "форварднут" bursts during testing). Letting
        # _process_tmux_prompts's own detection be the sole authority —
        # it already clears both hashes the moment neither shape is
        # showing anymore — means a still-open prompt is correctly
        # recognized as already-forwarded, and a genuinely new one (the
        # pane necessarily passes through a non-prompt state first) gets
        # detected fresh regardless.


def run():
    addr = os.environ["DELTA_ADDR"]
    password = os.environ["DELTA_PASSWORD"]
    peer_addr = os.environ["DELTA_PEER_ADDR"]
    accounts_dir = os.environ.get("DELTA_ACCOUNTS_DIR", "./accounts")
    db_path = os.environ.get("DELTA_STORE_DB", "./bridge.sqlite3")

    signal.signal(signal.SIGTERM, _handle_signal)
    signal.signal(signal.SIGINT, _handle_signal)

    log.info("старт демона, ящик=%s, peer=%s", addr, peer_addr)

    last_restart = time.time()
    last_files_cleanup = 0.0
    with Bridge(accounts_dir, addr, password, peer_addr) as bridge:
        # Resolved once, not per-loop-iteration — it's a stable 1:1 chat
        # with a contact that isn't going to change mid-run. Best-effort:
        # missing key-contact (no prior secure-join) shouldn't take the
        # rest of the daemon down, just the control-chat feature.
        try:
            # Ordered as in DELTA_PEER_ADDR — the first one is the
            # fallback owner, see _default_peer.
            peer_order = tuple(c.id for c in bridge.peer_contacts())
            log.info("peer contact_ids=%s", list(peer_order))
        except Exception:
            log.exception("peer key-contact не найден — входящие сообщения не принимаются")
            peer_order = ()
        peer_contact_ids = frozenset(peer_order)
        try:
            control_chats = bridge.control_chats()
            log.info("control-чаты (chat_id: peer contact_id): %s", control_chats)
        except Exception:
            log.exception("не удалось получить control-чат — команды /list-backends,/list-sessions,/delete-session,/new-session недоступны")
            control_chats = {}
        control_chat_ids = frozenset(control_chats)

        while _running:
            try:
                _process_session_requests(bridge, db_path, peer_order)
                _process_renames(bridge, db_path)
                _process_tmux_prompts(db_path)  # may add to outbox — before _process_outbox
                _process_outbox(bridge, db_path)  # before deletions: let a pending "session closed" notice out first
                _process_deletions(bridge, db_path)
                _process_inbox(bridge, db_path, control_chat_ids, peer_contact_ids)
                _process_mode_commands(db_path)  # claims /mode messages before regular delivery below
                for control_chat_id, control_peer in control_chats.items():
                    _process_control_commands(bridge, db_path, control_chat_id, control_peer)
                _process_tmux_delivery(db_path)  # consumes what _process_inbox stored above
                sleepinhibit.update(should_hold=bool(store.armed_sessions(db_path)))
            except Exception:
                log.exception("ошибка в цикле демона")

            stt.unload_if_idle(STT_IDLE_UNLOAD_SEC)  # cheap when nothing is loaded, see stt.py

            if time.time() - last_files_cleanup > FILES_CLEANUP_INTERVAL_SEC:
                try:
                    removed = attachments.cleanup(FILES_DIR, FILES_KEEP_DAYS)
                    if removed:
                        log.info("чистка вложений: удалено %d файл(ов) старше %s дн.", removed, FILES_KEEP_DAYS)
                except Exception:
                    log.exception("ошибка чистки вложений")
                last_files_cleanup = time.time()

            if time.time() - last_restart > FALLBACK_RESTART_SEC:
                log.info("периодический перезапуск IO (fallback, см. design.md)")
                bridge.account.stop_io()
                bridge.account.start_io()
                last_restart = time.time()

            time.sleep(LOOP_INTERVAL_SEC)

    sleepinhibit.shutdown()
    log.info("демон остановлен")


if __name__ == "__main__":
    sys.exit(run())
