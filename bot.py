import os

from dotenv import load_dotenv
from telegram import (
    BotCommandScopeChat,
    MenuButtonCommands,
    MenuButtonWebApp,
    Update,
    WebAppInfo,
)
from telegram.ext import Application, CallbackQueryHandler, CommandHandler, ContextTypes, MessageHandler, filters

load_dotenv()

from credentials.auth import ADMIN_USER_IDS, init_auth_db
from scheduler.symbol_control import register_symbol_jobs
from core.analyze import shutdown_background_tasks
from api.server import start_miniapp_server, stop_miniapp_server
from scheduler.miniapp_telegram import miniapp_launch_markup

BOT_TOKEN = os.getenv("BOT_TOKEN")


async def setup_bot_menu(app: Application) -> None:
    # Every legacy chat command is retired: the whole product lives in the
    # Mini App now. Telegram keeps old command menus server-side, so they are
    # explicitly cleared with an empty list.
    await app.bot.set_my_commands([])
    for admin_id in ADMIN_USER_IDS:
        await app.bot.set_my_commands([], scope=BotCommandScopeChat(chat_id=admin_id))
    print("[BOT_MENU] Cleared chat command menus; the Mini App is the only entry point", flush=True)

    miniapp_url = os.getenv("MINI_APP_URL", "").strip()
    if miniapp_url:
        await app.bot.set_chat_menu_button(
            menu_button=MenuButtonWebApp(text="Open Teopard Agent", web_app=WebAppInfo(url=miniapp_url))
        )
    else:
        await app.bot.set_chat_menu_button(menu_button=MenuButtonCommands())


async def shutdown_bot(app: Application) -> None:
    await shutdown_background_tasks()
    stop_miniapp_server()


async def drop_user_message(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Mini App era: every chat message is deleted and never processed."""
    message = update.effective_message
    if not message:
        return
    try:
        await message.delete()
    except Exception:
        # Old/forwarded messages may be undeletable; still never reply.
        pass


async def start_command(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Offer the Mini App on /start, then remove the user's command message."""
    message = update.effective_message
    if not message:
        return

    keyboard = miniapp_launch_markup()
    if keyboard:
        await message.reply_text("Mời bạn:", reply_markup=keyboard)
    else:
        await message.reply_text("Mini App hiện chưa được cấu hình.")

    try:
        await message.delete()
    except Exception:
        # Deleting a command may fail for old or otherwise undeletable messages.
        pass


async def drop_user_callback(update: Update, context: ContextTypes.DEFAULT_TYPE) -> None:
    """Legacy inline buttons only clear their own spinner; nothing else happens."""
    query = update.callback_query
    if not query:
        return
    try:
        await query.answer()
    except Exception:
        pass


def main() -> None:
    
    if not BOT_TOKEN:
        raise RuntimeError("Thiếu BOT_TOKEN trong file .env")

    # Create the whitelist before the HTTP server can answer the first request.
    init_auth_db()
    start_miniapp_server()
    app = (
        Application.builder()
        .token(BOT_TOKEN)
        .post_init(setup_bot_menu)
        .post_shutdown(shutdown_bot)
        .build()
    )

    register_symbol_jobs(app)
    app.add_handler(CommandHandler("start", start_command, filters=filters.ChatType.PRIVATE))
    app.add_handler(MessageHandler(filters.ChatType.PRIVATE, drop_user_message))
    app.add_handler(CallbackQueryHandler(drop_user_callback))

    app.run_polling()


if __name__ == "__main__":
    main()
