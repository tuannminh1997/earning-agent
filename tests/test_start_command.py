import asyncio
from types import SimpleNamespace

import bot


class _Msg:
    def __init__(self):
        self.replies = []
        self.deleted = False

    async def reply_text(self, text, *args, **kwargs):
        self.replies.append((text, kwargs))

    async def delete(self):
        self.deleted = True
        return True


def test_start_replies_with_invite_and_webapp_button(monkeypatch):
    monkeypatch.setenv("MINI_APP_URL", "https://example.com")
    msg = _Msg()
    update = SimpleNamespace(effective_message=msg)

    asyncio.run(bot.start_command(update, None))

    assert len(msg.replies) == 1
    text, kwargs = msg.replies[0]
    assert text == "Mời bạn:"
    assert kwargs.get("reply_markup") is not None, "phải kèm nút mở Mini App"
    assert msg.deleted is True, "tin nhắn /start phải tự xóa"


def test_start_without_url_reports_missing_config(monkeypatch):
    monkeypatch.delenv("MINI_APP_URL", raising=False)
    msg = _Msg()
    update = SimpleNamespace(effective_message=msg)

    asyncio.run(bot.start_command(update, None))

    assert msg.replies[0][0] == "Mini App hiện chưa được cấu hình."
