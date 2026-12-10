"""A dropped approval push still asks — over Telegram, when the session has no chat of its own.

An approval raised in a session whose only surface is Conduit goes out as a push. When the relay has
refused this pairing (or the local delivery queue is full) ``client.enqueue`` returns falsy and the
prompt is DROPPED: the wait then runs to ``approvals.timeout`` and the agent's caller reads that
silence as a refusal. The write is blocked — correct — but the user never heard the ask at all, which
is the one thing an approval must never do. ``clarify`` has had a native fallback for exactly this
drop since its middleware first shipped ("the clarify middleware MUST NOT ignore a drop ... instead of
polling an answer that can never arrive", ``client.py``). An approval had none. This is that fallback
for approvals, and it stays as small as the clarify one.

* **One prompt when the push goes.** It runs only on ``not queued`` — the very signal
  ``_pre_approval_request`` already reads before telling the Bot Chat a wait was pushed — and never
  for a coalesced follower, whose leader's answer it adopts anyway.
* **Never a second prompt for a chat that can show it itself.** A messaging platform's turn
  (telegram, discord, the Conduit app's relay chats) is delivered the prompt natively by the gateway;
  this fires only where there is no such chat — a local/desktop turn, which is the session that can be
  read as a refusal only through its push.
* **Fail closed on the write, never fail silent on the ask.** Nothing here decides anything: a tap
  resolves the *same* gateway approval the push would have carried, through the plugin's own
  ``calls._resolve_approval`` (the one a Watch call answer already uses), so the write still runs
  under Hermes' approval gate and an unanswered prompt still denies.

The prompt is the plugin's own native Telegram message (``ctx.register_platform_handler``): a plugin
reaches a messaging platform itself, core sends nothing there for a plugin card. Its target is the
profile's ``TELEGRAM_HOME_CHANNEL`` — the same DM the native approval cards and cron deliveries go to.
The chat id is never written to a log line; the session and the request id are.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import os
import re
import sys
import threading
import uuid
from pathlib import Path
from typing import Any, Optional

logger = logging.getLogger(__name__)

# Our own callback_data namespace; core's approval buttons use ``appr:``, so a tap can only be ours.
PREFIX = "capx"
_CALLBACK_RE = re.compile(r"^%s:" % PREFIX)
# Telegram's own limit is 64 bytes: "capx:" + a 10-char token + ":" + a choice word fits easily. The
# payload is opaque by design — the session key and command live in the process, never in the button.
_TOKEN_HEX = 10
# Show the whole command up to here. Beyond it the user is shown a truncated command, so only Deny is
# offered (mirroring core, which starts a request Deny-only until a card has shown the whole command).
_COMMAND_MAX = 3000
# display.language-independent button labels for the four native approval tiers.
_CHOICES = (
    ("once", "✅ Approve once"),
    ("session", "✅ Approve this session"),
    ("always", "✅ Always approve"),
    ("deny", "⛔ Deny"),
)
_OUTCOME = {"once": "Approved (once)", "session": "Approved for this session",
            "always": "Always approved", "deny": "Denied", "settled": "Answered elsewhere",
            "expired": "Expired"}

_lock = threading.Lock()
# token -> {session_key, command, command_sha, chat_id, message_id, choices}; in-process only: the
# process that sent the prompt is the one whose Telegram SDK receives the tap.
_pending: dict[str, dict[str, Any]] = {}
# session_key -> live tokens, so a prompt answered on another surface is struck off here too.
_by_session: dict[str, set[str]] = {}
# Every Telegram adapter wired in this process: {"bot", "loop", "adapter", "home"}. A profile with a
# Telegram adapter appends one; ``capx`` taps arrive on whichever of them the prompt was sent through.
_bots: list[dict[str, Any]] = []
# ``id()`` of every Application already armed in this process: the factory at connect() and the
# self-arm below both reach here, and PTB dispatches only the FIRST handler per group.
_armed_apps: set[int] = set()


def install(ctx: Any) -> None:
    """Wire the Telegram handler this fallback sends through. Optional throughout: a Hermes without a
    platform-handler API leaves the push path exactly as it was."""
    register = getattr(ctx, "register_platform_handler", None)
    try:
        if callable(register):
            register("telegram", _factory)
        else:
            register = getattr(ctx, "register_telegram_handler", None)
            if callable(register):
                register(_factory)
    except Exception:  # noqa: BLE001 — the fallback is best-effort; the push path is untouched
        logger.warning("conduit_push: could not arm the Telegram approval fallback", exc_info=True)
    # A plugin installed into a RUNNING gateway loads after its Telegram adapter already connected, and
    # the late-load re-wire only fires where the runner could subscribe it — so arm here as well.
    _arm_from_live_gateway()


def _factory(native: Any, adapter: Any = None) -> None:
    """Invoked at ``connect()`` with ``(native, adapter)`` — ``native`` is the live PTB ``Application``.
    The loop is the one ``connect()`` runs on, which is the one a tap and a send must be scheduled on."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    _arm(native, adapter, loop, source="adapter connect")


def _arm(native: Any, adapter: Any, loop: Any, *, source: str) -> bool:
    """Keep the bot and the loop a prompt must be scheduled on, and register our own callback query
    handler so a tap resolves the approval it was rendered for. Scoped with ``pattern=`` and put in an
    earlier group than core's catch-all, so a tap that is not ours still reaches the core button
    flows (the PTB SDK dispatches each group in turn and stops at the first match).

    Idempotent per ``native``: PTB dispatches only the FIRST handler of a group, and both the factory
    and the self-arm below can reach the same Application. True when this call armed it."""
    bot = getattr(native, "bot", None)
    if bot is None:
        return False
    with _lock:
        if id(native) in _armed_apps:
            return False
        _armed_apps.add(id(native))
        _bots.append({"bot": bot, "loop": loop, "adapter": adapter, "home": _adapter_home(adapter)})
    try:
        from telegram.ext import CallbackQueryHandler
        handler = CallbackQueryHandler(_on_tap, pattern=_CALLBACK_RE)
        add = getattr(native, "add_handler", None)
        if not callable(add):
            logger.warning("conduit_push: Telegram approval fallback has no handler API; its taps stay "
                           "unanswered, and the push a drop replaced is already over")
            return False
        try:
            add(handler, group=-1)
        except TypeError:  # an SDK without handler groups
            add(handler)
        logger.info("conduit_push: Telegram approval fallback armed (%s)", source)
        return True
    except Exception:  # noqa: BLE001 — a Hermes without PTB, or without its handler API
        logger.warning("conduit_push: Telegram approval fallback handler not wired", exc_info=True)
        return False


def _arm_from_live_gateway() -> int:
    """Arm from the gateway this process serves, when the plugin loaded AFTER its Telegram adapter
    connected: a drop must find a bot, and that late-load re-wire only fires where the runner could
    subscribe it. The runner is reached exactly the way this plugin's chats already reach it
    (``gateway_chats._runner``), the loop is the gateway's own, and the Application is the adapter's.

    Idempotent and never raising: outside a gateway — the CLI, the dashboard, a test — this is a
    no-op, and the push path is untouched either way. Returns how many adapters it armed now."""
    try:
        runner = getattr(sys.modules.get("gateway.run_api"), "_ACTIVE_RUNNER", None)
        if runner is None:
            return 0
        loop = getattr(runner, "_gateway_loop", None)
        if loop is None:
            return 0
        armed = 0
        for adapter in list((getattr(runner, "adapters", None) or {}).values()):
            if _platform_name(adapter) != "telegram":
                continue
            native = getattr(adapter, "_app", None)
            if native is None:
                continue
            if _arm(native, adapter, loop, source="live gateway"):
                armed += 1
        return armed
    except Exception:  # noqa: BLE001 — best-effort; the push path is untouched
        logger.debug("conduit_push: no Telegram adapter to arm from the live gateway", exc_info=True)
        return 0


def _platform_name(adapter: Any) -> str:
    """The platform a live adapter serves, as a token (``telegram``)."""
    platform = getattr(adapter, "platform", None)
    return str(getattr(platform, "value", platform) or "").strip().lower()


def present(session_key: str, command: str, description: str) -> bool:
    """Ask a dropped approval's question over Telegram. Returns whether a prompt went out.

    Called only when the Conduit push was dropped and the session has no chat of its own; a healthy
    push never reaches here, so the user still gets exactly one prompt when the pairing works."""
    try:
        if not session_key or _has_own_chat(session_key):
            return False
        # A gateway that loaded this plugin after its Telegram adapter connected arms here, so the ask
        # below finds a bot. A no-op once the factory has armed at connect().
        _arm_from_live_gateway()
        chat_id = _home_channel()
        if not chat_id:
            logger.info("Conduit approval push dropped for %s and no Telegram home channel is set — "
                        "the prompt is unasked", session_key)
            return False
        sent = _send(session_key, command, description, chat_id)
        if sent:
            logger.info("Conduit approval push dropped for %s — asked over Telegram instead", session_key)
        else:
            logger.info("Conduit approval push dropped for %s — the Telegram fallback could not send",
                        session_key)
        return sent
    except Exception:  # noqa: BLE001 — a fallback must never break the approval itself
        logger.warning("conduit_push: Telegram approval fallback failed for %s", session_key, exc_info=True)
        return False


def dismiss(session_key: str) -> None:
    """Strike off any Telegram prompt for ``session_key`` whose approval was answered elsewhere, so a
    stale Approve button cannot resolve a later, unrelated wait in the same session."""
    if not session_key:
        return
    with _lock:
        tokens = _by_session.pop(session_key, set())
        records = []
        for token in tokens:
            rec = _pending.pop(token, None)
            if rec is not None:
                records.append(rec)
    for rec in records:
        _schedule(rec, _strike(rec, "settled"))


# --------------------------------------------------------------------------------------------------
# Sending
# --------------------------------------------------------------------------------------------------

def _send(session_key: str, command: str, description: str, chat_id: str) -> bool:
    rec = _pick_bot(chat_id)
    if rec is None:
        return False
    command = command or ""
    shown = command if len(command) <= _COMMAND_MAX else command[:_COMMAND_MAX] + "…"
    whole = len(command) <= _COMMAND_MAX
    token = uuid.uuid4().hex[:_TOKEN_HEX]
    text = _prompt_text(description, shown, whole)
    keyboard = _keyboard(token, whole)
    message = _schedule(rec, _send_message(rec, chat_id, text, keyboard))
    if message is None:
        return False
    message_id = getattr(message, "message_id", None)
    with _lock:
        _pending[token] = {"session_key": session_key, "command": command,
                           "command_sha": hashlib.sha256(command.encode("utf-8")).hexdigest(),
                           "chat_id": chat_id, "message_id": message_id, "bot": rec["bot"],
                           "loop": rec["loop"], "whole": whole}
        _by_session.setdefault(session_key, set()).add(token)
    return True


async def _send_message(rec: dict, chat_id: str, text: str, keyboard: Any) -> Any:
    # parse_mode is left unset on purpose: the command is shown verbatim, and Telegram legacy Markdown
    # would need every metacharacter escaped (the house rule is no hand-escaping of message text).
    return await rec["bot"].send_message(chat_id=chat_id, text=text, reply_markup=keyboard)


def _prompt_text(description: str, shown_command: str, whole: bool) -> str:
    lines = ["🔐 Approval needed"]
    if description:
        lines += ["", description]
    if shown_command:
        lines += ["", "Command:", shown_command if whole else shown_command + "\n(the command was shortened; only Deny is offered here)"]
    lines += ["", "Tap below, or answer in Hermes. Silence is not consent — the command does NOT run "
                  "unless it is approved."]
    return "\n".join(lines)


def _keyboard(token: str, whole: bool) -> Any:
    from telegram import InlineKeyboardButton, InlineKeyboardMarkup
    offered = _CHOICES if whole else (("deny", "⛔ Deny"),)
    rows, row = [], []
    for code, label in offered:
        row.append(InlineKeyboardButton(label, callback_data="%s:%s:%s" % (PREFIX, token, code)))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    return InlineKeyboardMarkup(rows)


def _schedule(rec: dict, coro: Any, timeout: float = 10.0) -> Any:
    """Run ``coro`` on the adapter's loop from whichever thread called in, and return its result."""
    loop = rec.get("loop") if isinstance(rec, dict) else None
    if loop is not None and loop.is_running():
        return asyncio.run_coroutine_threadsafe(coro, loop).result(timeout=timeout)
    # No captured loop (a factory that ran outside a running loop): best effort, only works from it.
    return asyncio.get_event_loop().run_until_complete(coro)


# --------------------------------------------------------------------------------------------------
# Answering
# --------------------------------------------------------------------------------------------------

async def _on_tap(update: Any, context: Any) -> None:
    query = getattr(update, "callback_query", None)
    parts = str(getattr(query, "data", "") or "").split(":")
    if len(parts) != 3 or parts[0] != PREFIX:
        return
    token, choice = parts[1], parts[2]
    with _lock:
        rec = _pending.pop(token, None)
        if rec is not None:
            _by_session.get(rec["session_key"], set()).discard(token)
    if rec is None:
        await _answer(query, "This approval is no longer waiting.")
        return
    resolved = _resolve(rec, choice)
    if resolved:
        logger.info("Approval %s answered over the Telegram fallback for %s", choice, rec["session_key"])
        await _strike(rec, choice, query=query)
    else:
        # Already answered or timed out on another surface: never let a stale tap reach a later wait.
        await _strike(rec, "settled", query=query)


def _resolve(rec: dict, choice: str) -> int:
    """Resolve the pending approval this prompt was rendered for, by its request id — never merely
    the oldest in the session, and never another queued behind it. The plugin's own answer path: the
    same id-and-command match a Watch call answer uses."""
    try:
        from . import calls as _calls
        return int(_calls._resolve_approval(rec["session_key"], rec["command"],
                                            {"choice": choice, "command_sha": rec.get("command_sha")}) or 0)
    except Exception:  # noqa: BLE001
        logger.warning("conduit_push: the Telegram fallback could not resolve its approval", exc_info=True)
        return 0


async def _strike(rec: dict, choice: str, query: Any = None) -> None:
    """Replace the prompt with its outcome and take the buttons away, once."""
    label = _OUTCOME.get(choice, choice)
    try:
        await rec["bot"].edit_message_text(chat_id=rec["chat_id"], message_id=rec["message_id"],
                                           text="🔐 %s" % label, reply_markup=None)
    except Exception:  # noqa: BLE001 — the tap still counted; the message may already be gone
        try:
            await rec["bot"].edit_message_reply_markup(chat_id=rec["chat_id"], message_id=rec["message_id"],
                                                       reply_markup=None)
        except Exception:  # noqa: BLE001
            pass
    await _answer(query, label)


async def _answer(query: Any, text: str) -> None:
    if query is not None:
        try:
            await query.answer(text)
        except Exception:  # noqa: BLE001
            pass


# --------------------------------------------------------------------------------------------------
# Where and whether to ask
# --------------------------------------------------------------------------------------------------

def _has_own_chat(session_key: str) -> bool:
    """Whether the session is on a messaging platform, which delivers the prompt itself. The turn's
    own platform is read first (a plugin gets no platform of its own); the session key's is the
    fallback. Unknown is treated as no chat, so the ask is never dropped."""
    from . import reply_sources
    platform = None
    try:
        platform = reply_sources.current_platform()
    except Exception:  # noqa: BLE001
        platform = None
    if not platform:
        platform = _platform_of(session_key)
    try:
        return bool(reply_sources.is_messaging(platform))
    except Exception:  # noqa: BLE001 — an older Hermes: fall back to the key's own name
        return (platform or "").lower() in reply_sources._MESSAGING_FALLBACK  # type: ignore[attr-defined]


def _platform_of(session_key: str) -> str:
    """The platform token in a session key (``agent:main:telegram:dm:…`` -> ``telegram``)."""
    parts = str(session_key or "").split(":")
    return parts[2].strip().lower() if len(parts) >= 3 else ""


def _home_channel() -> str:
    """The profile's Telegram home chat: the env var core itself reads for cron delivery, else the
    profile's ``.env`` (a multiplexed gateway may hold another profile's value in its process env)."""
    env = (os.environ.get("TELEGRAM_HOME_CHANNEL") or "").strip()
    if env:
        return env
    try:
        from hermes_constants import get_hermes_home
        env_file = Path(get_hermes_home()) / ".env"
        if env_file.is_file():
            for line in env_file.read_text(encoding="utf-8", errors="replace").splitlines():
                name, _, value = line.partition("=")
                if name.strip() == "TELEGRAM_HOME_CHANNEL":
                    return value.strip().strip('"').strip("'")
    except Exception:  # noqa: BLE001
        pass
    return ""


def _pick_bot(chat_id: str) -> Optional[dict]:
    with _lock:
        entries = list(_bots)
    if not entries:
        return None
    for rec in entries:
        if rec.get("home") and rec["home"] == chat_id:
            return rec
    return entries[0] if len(entries) == 1 else entries[-1]


def _adapter_home(adapter: Any) -> str:
    """Best-effort: the chat id the adapter considers its own home. Empty when it says nothing."""
    for name in ("home_channel", "default_chat_id", "chat_id", "home_chat", "_home_channel"):
        try:
            value = getattr(adapter, name, None)
        except Exception:  # noqa: BLE001
            continue
        if isinstance(value, str) and value.strip():
            return value.strip()
        if isinstance(value, int):
            return str(value)
    return ""
