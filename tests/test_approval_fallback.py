"""An approval whose Conduit push was dropped is asked over Telegram instead.

The drop is the signal ``client.enqueue`` gives when the relay has refused this pairing or the
local queue is full; the push path then has nothing to show the user, and the wait runs to
``approvals.timeout``, which the agent's caller reads as a refusal. ``clarify`` has had a native
fallback for that drop since it shipped; an approval had none (``approval_fallback``). These tests
pin the three things that make it safe to ship: exactly one prompt when the push goes, no second
prompt for a session a platform already shows the wait to, and a tap resolving the *same* gateway
wait the push would have carried — through the plugin's own answer path, so the write still runs
under Hermes' approval gate.
"""
import asyncio
import contextlib
import hashlib
import logging
import pathlib
import sys
import types

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))

# A real python-telegram-bot is never shadowed: in a Hermes install the plugin sends through the
# gateway's own, and these tests only run without one by standing in for the three names it uses.
if "telegram" not in sys.modules:
    try:
        import telegram  # noqa: F401 — a real one is used, never shadowed
    except ImportError:
        _telegram = types.ModuleType("telegram")
        _telegram.InlineKeyboardButton = lambda text, callback_data=None: types.SimpleNamespace(
            text=text, callback_data=callback_data)
        _telegram.InlineKeyboardMarkup = lambda rows: types.SimpleNamespace(rows=rows)
        _ext = types.ModuleType("telegram.ext")
        _ext.CallbackQueryHandler = lambda callback, pattern=None: types.SimpleNamespace(
            callback=callback, pattern=pattern)
        _telegram.ext = _ext
        sys.modules["telegram"] = _telegram
        sys.modules["telegram.ext"] = _ext

import test_turn_end_pushes as turn_ends  # noqa: E402 — the plugin as that file loads it, with its fixtures

plugin = turn_ends.plugin
pushed = turn_ends.pushed
fallback = plugin.approval_fallback

# A stand-in chat id for the profile's Telegram home. Nothing here talks to Telegram.
HOME = "555000111"
# A turn whose only surface is Conduit: no messaging platform shows the prompt itself.
CONDUIT_ONLY = "agent:main:local:dm:local-" + "a" * 64
# A turn the platform does show it to.
NATIVE = "agent:main:telegram:dm:" + HOME


class Bot:
    """The slice of PTB's Bot the fallback uses: it sends, and it edits what it sent."""

    def __init__(self):
        self.sent = []
        self.edits = []

    async def send_message(self, chat_id=None, text=None, reply_markup=None, **kwargs):
        message_id = 1000 + len(self.sent) + 1
        self.sent.append({"chat_id": str(chat_id), "text": text, "reply_markup": reply_markup,
                          "message_id": message_id})
        return types.SimpleNamespace(message_id=message_id)

    async def edit_message_text(self, chat_id=None, message_id=None, text=None, reply_markup=None, **kwargs):
        self.edits.append({"chat_id": str(chat_id), "message_id": message_id, "text": text})
        return True


class Application:
    """The adapter's PTB Application, as far as arming touches it."""

    def __init__(self):
        self.bot = Bot()
        self.handlers = []

    def add_handler(self, handler, group=None):
        self.handlers.append((handler, group))


class Platform:
    value = "telegram"


class Query:
    def __init__(self, data):
        self.data = data
        self.answers = []

    async def answer(self, text=None, **kwargs):
        self.answers.append(text)


class Update:
    def __init__(self, data):
        self.callback_query = Query(data)


def tap(token, choice):
    return Update("capx:%s:%s" % (token, choice))


def buttons(message):
    """The keyboard's buttons, whichever InlineKeyboardMarkup the process has: the real one keeps
    them on ``inline_keyboard``, the stand-in above on ``rows``."""
    keyboard = message["reply_markup"]
    rows = getattr(keyboard, "rows", None) or getattr(keyboard, "inline_keyboard", ()) or ()
    return [button for row in rows for button in row]


def choices(message):
    return [getattr(button, "callback_data", "").rsplit(":", 1)[-1] for button in buttons(message)]


@contextlib.contextmanager
def _state_as_it_was():
    """The module's own process-wide state, put back: every test file shares one imported copy of
    the plugin, and a prompt left in ``_pending`` would be one another file's test could tap."""
    saved = (dict(fallback._pending),
             {session: set(tokens) for session, tokens in fallback._by_session.items()},
             list(fallback._bots),
             set(fallback._armed_apps))
    fallback._pending.clear()
    fallback._by_session.clear()
    fallback._bots.clear()
    fallback._armed_apps.clear()
    try:
        yield
    finally:
        fallback._pending.clear()
        fallback._pending.update(saved[0])
        fallback._by_session.clear()
        fallback._by_session.update(saved[1])
        fallback._bots[:] = saved[2]
        fallback._armed_apps.clear()
        fallback._armed_apps.update(saved[3])


@pytest.fixture
def telegram(monkeypatch):
    """The plugin with a Conduit relay that can be made to drop, and a Telegram home to ask on.

    ``enqueue`` is left as the tests of this file set it. The fallback is NOT armed here: the two
    ways in (the adapter's factory, and the live gateway) are each set up by the test that pins
    them."""
    monkeypatch.setattr(plugin.calls, "alert", lambda *args, **kwargs: None)
    monkeypatch.setattr(plugin.calls, "note_waiting", lambda *args, **kwargs: False)
    resolved = []
    monkeypatch.setattr(plugin.calls, "_resolve_approval",
                        lambda session_key, command, answer: resolved.append((session_key, command, answer)) or 1)
    monkeypatch.setenv("TELEGRAM_HOME_CHANNEL", HOME)
    # No gateway in this process: the turn's own platform is unknown, so the session key's name
    # decides. That is the desktop/local case — the session whose only surface is Conduit.
    monkeypatch.setattr(plugin.reply_sources, "current_platform", lambda: "")
    loop = asyncio.new_event_loop()
    asyncio.set_event_loop(loop)
    app = Application()
    adapter = types.SimpleNamespace(platform=Platform(), home_channel=HOME)
    with _state_as_it_was():
        yield types.SimpleNamespace(app=app, adapter=adapter, loop=loop, resolved=resolved)
    loop.close()
    asyncio.set_event_loop(None)


@pytest.fixture
def armed(telegram):
    """The same, with the adapter's factory armed: how a booting gateway wires it."""
    fallback._factory(telegram.app, telegram.adapter)
    return telegram


def _asked(monkeypatch, queued=False, **kwargs):
    monkeypatch.setattr(plugin, "enqueue", (lambda *args, **kw: True) if queued else (lambda *args, **kw: False))
    plugin._pre_approval_request(session_key=CONDUIT_ONLY, session_id=CONDUIT_ONLY, turn_id="t",
                                 command="rm -rf build", description="Delete the build folder",
                                 **kwargs)


def test_a_dropped_push_is_asked_over_telegram_with_the_whole_command(armed, monkeypatch):
    _asked(monkeypatch)
    [message] = armed.app.bot.sent
    assert message["chat_id"] == HOME, "the profile's own Telegram home, the DM the push would have gone to"
    assert "Delete the build folder" in message["text"]
    assert "rm -rf build" in message["text"], "the whole command is shown, so Approve can be offered"
    assert choices(message) == ["once", "session", "always", "deny"]
    assert len(fallback._pending) == 1, "exactly one prompt went out"


def test_a_tap_answers_the_very_wait_the_prompt_was_rendered_for(armed, monkeypatch):
    _asked(monkeypatch)
    [token] = list(fallback._pending)
    armed.loop.run_until_complete(fallback._on_tap(tap(token, "session"), None))
    assert armed.resolved == [(CONDUIT_ONLY, "rm -rf build",
                               {"choice": "session", "command_sha": hashlib.sha256(b"rm -rf build").hexdigest()})], \
        "resolved through the plugin's own answer path, by request id — never merely the oldest in the session"
    assert fallback._pending == {}, "the prompt is spent"
    [edit] = armed.app.bot.edits
    assert edit["text"] == "🔐 Approved for this session"
    assert edit["message_id"] == armed.app.bot.sent[0]["message_id"], "the prompt itself is what changes"


def test_a_push_that_went_asks_only_through_conduit(armed, monkeypatch):
    seen = []
    monkeypatch.setattr(plugin, "enqueue", lambda event, *args, **kwargs: seen.append(event) or True)
    plugin._pre_approval_request(session_key=CONDUIT_ONLY, session_id=CONDUIT_ONLY, turn_id="t",
                                 command="rm -rf build", description="Delete the build folder")
    assert [event["type"] for event in seen] == ["approval.needed"]
    assert armed.app.bot.sent == [] and fallback._pending == {}, "the phone's own prompt is the only one"


def test_a_session_the_platform_shows_the_wait_to_gets_no_second_prompt(armed, monkeypatch):
    monkeypatch.setattr(plugin, "enqueue", lambda *args, **kwargs: False)
    plugin._pre_approval_request(session_key=NATIVE, session_id=NATIVE, turn_id="t",
                                 command="rm -rf build", description="Delete the build folder")
    assert armed.app.bot.sent == [], "the gateway delivers a messaging platform's approval itself"


def test_a_turn_the_gateway_bound_to_a_platform_asks_nothing_even_from_a_conduit_key(armed, monkeypatch):
    # A Conduit relay chat whose turn the gateway bound to Telegram: the prompt reaches the user
    # there anyway, and a second one for the same wait would be a second question to answer.
    monkeypatch.setattr(plugin.reply_sources, "current_platform", lambda: "telegram")
    monkeypatch.setattr(plugin, "enqueue", lambda *args, **kwargs: False)
    plugin._pre_approval_request(session_key=CONDUIT_ONLY, session_id=CONDUIT_ONLY, turn_id="t",
                                 command="rm -rf build", description="Delete the build folder")
    assert armed.app.bot.sent == []


def test_a_coalesced_follower_asks_nothing(armed, monkeypatch):
    _asked(monkeypatch, coalesced=True)
    assert armed.app.bot.sent == [], "a follower adopts its leader's answer, so it has no question of its own"


def test_a_command_too_long_to_show_offers_only_deny(armed, monkeypatch):
    monkeypatch.setattr(plugin, "enqueue", lambda *args, **kwargs: False)
    plugin._pre_approval_request(session_key=CONDUIT_ONLY, session_id=CONDUIT_ONLY, turn_id="t",
                                 command="x" * (fallback._COMMAND_MAX + 1), description="Delete the build folder")
    [message] = armed.app.bot.sent
    assert "shortened" in message["text"], "the user is told they are not seeing all of it"
    assert choices(message) == ["deny"], "and only Deny is offered, as core's own card does"


def test_a_prompt_whose_wait_was_answered_elsewhere_is_struck_off(armed, monkeypatch):
    _asked(monkeypatch)
    [token] = list(fallback._pending)
    fallback.dismiss(CONDUIT_ONLY)
    assert fallback._pending == {}
    [edit] = armed.app.bot.edits
    assert edit["text"] == "🔐 Answered elsewhere", "a stale Approve button cannot answer a later wait"
    # And the tap that button would have sent reaches nothing.
    armed.loop.run_until_complete(fallback._on_tap(tap(token, "always"), None))
    assert armed.resolved == []


def test_a_stale_tap_that_reaches_nothing_still_strikes_the_prompt_off(armed, monkeypatch):
    monkeypatch.setattr(plugin.calls, "_resolve_approval", lambda *args, **kwargs: 0)
    _asked(monkeypatch)
    [token] = list(fallback._pending)
    armed.loop.run_until_complete(fallback._on_tap(tap(token, "always"), None))
    assert fallback._pending == {}
    assert armed.app.bot.edits[-1]["text"] == "🔐 Answered elsewhere", \
        "the wait was answered or timed out on another surface first"


def test_a_plugin_loaded_late_arms_itself_once_from_the_live_gateway(telegram, monkeypatch):
    """The gateway's late-load re-wire does not reach a plugin loaded after its adapter connected
    (no handler factory call), so the plugin takes the runner the way its own chats already do."""
    module = sys.modules.get("gateway.run_api") or types.ModuleType("gateway.run_api")
    monkeypatch.setitem(sys.modules, "gateway.run_api", module)
    runner = types.SimpleNamespace(_gateway_loop=telegram.loop,
                                   adapters={Platform(): telegram.adapter})
    monkeypatch.setattr(telegram.adapter, "_app", telegram.app, raising=False)
    monkeypatch.setattr(module, "_ACTIVE_RUNNER", runner, raising=False)
    assert fallback._arm_from_live_gateway() == 1
    assert fallback._arm_from_live_gateway() == 0, "arming twice would register a second handler for the same taps"
    assert len(fallback._bots) == 1 and len(telegram.app.handlers) == 1
    # And the dropped push that made it matter is asked on the bot it just armed.
    monkeypatch.setattr(plugin, "enqueue", lambda *args, **kwargs: False)
    plugin._pre_approval_request(session_key=CONDUIT_ONLY, session_id=CONDUIT_ONLY, turn_id="t",
                                 command="rm -rf build", description="Delete the build folder")
    assert len(telegram.app.bot.sent) == 1


def test_a_dropped_push_with_no_telegram_home_sends_nothing_and_says_so(armed, monkeypatch, caplog):
    monkeypatch.delenv("TELEGRAM_HOME_CHANNEL", raising=False)
    monkeypatch.setattr(plugin, "enqueue", lambda *args, **kwargs: False)
    with caplog.at_level(logging.INFO):
        plugin._pre_approval_request(session_key=CONDUIT_ONLY, session_id=CONDUIT_ONLY, turn_id="t",
                                     command="rm -rf build", description="Delete the build folder")
    assert armed.app.bot.sent == []
    assert any("no Telegram home channel" in record.getMessage() for record in caplog.records), \
        "a push with nowhere to fall back to is said out loud, not swallowed"


def test_the_chat_id_never_reaches_a_log_line(armed, monkeypatch, caplog):
    with caplog.at_level(logging.INFO):
        _asked(monkeypatch)
        [token] = list(fallback._pending)
        armed.loop.run_until_complete(fallback._on_tap(tap(token, "deny"), None))
    assert caplog.records, "what the fallback did is in the log"
    for record in caplog.records:
        assert HOME not in record.getMessage(), "the chat id is never written to a log line"
    said = [record.getMessage() for record in caplog.records]
    assert any("asked over Telegram instead" in line for line in said)
    assert any("answered over the Telegram fallback" in line for line in said)
