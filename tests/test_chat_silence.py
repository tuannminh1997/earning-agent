"""The bot chat is Mini App-only: input is deleted, never processed, never answered."""

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import bot


def test_message_is_deleted_and_never_answered():
    message = SimpleNamespace(delete=AsyncMock())
    update = SimpleNamespace(effective_message=message)
    asyncio.run(bot.drop_user_message(update, None))
    message.delete.assert_awaited_once()


def test_delete_failure_is_swallowed_still_no_reply():
    message = SimpleNamespace(delete=AsyncMock(side_effect=RuntimeError("no rights")))
    update = SimpleNamespace(effective_message=message)
    # Must not raise: an undeletable message still gets zero processing.
    asyncio.run(bot.drop_user_message(update, None))
    message.delete.assert_awaited_once()


def test_update_without_message_is_ignored():
    asyncio.run(bot.drop_user_message(SimpleNamespace(effective_message=None), None))


def test_legacy_callback_only_clears_spinner():
    query = SimpleNamespace(answer=AsyncMock())
    update = SimpleNamespace(callback_query=query)
    asyncio.run(bot.drop_user_callback(update, None))
    query.answer.assert_awaited_once()


def test_main_registers_only_silence_and_jobs(monkeypatch):
    """No legacy command/text handlers may be registered anymore."""
    registered = []

    class FakeApp:
        def add_handler(self, handler, **kwargs):
            registered.append(handler)

        job_queue = None

    def fake_register_jobs(app):
        registered.append("jobs")

    monkeypatch.setattr(bot, "register_symbol_jobs", fake_register_jobs)
    monkeypatch.setattr(bot, "init_auth_db", lambda: None)
    monkeypatch.setattr(bot, "start_miniapp_server", lambda: None)
    monkeypatch.setattr(bot, "BOT_TOKEN", "123456:TEST-TOKEN")

    class FakeBuilder:
        def token(self, value):
            return self

        def post_init(self, value):
            return self

        def post_shutdown(self, value):
            return self

        def build(self):
            return FakeApp()

    class FakeApplication:
        @staticmethod
        def builder():
            return FakeBuilder()

    monkeypatch.setattr(bot, "Application", FakeApplication)
    # run_polling lives on the built app instance, not the module.
    FakeApp.run_polling = lambda self=None: None

    bot.main()

    kinds = ["jobs" if isinstance(entry, str) else type(entry).__name__ for entry in registered]
    assert kinds.count("jobs") == 1
    handlers = [k for k in kinds if k != "jobs"]
    # /start launches the Mini App; all other chat input remains silent.
    assert len(handlers) == 3
    assert handlers.count("CommandHandler") == 1
    assert handlers.count("MessageHandler") == 1
    assert handlers.count("CallbackQueryHandler") == 1
