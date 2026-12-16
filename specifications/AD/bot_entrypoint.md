# AD — `bot.py` (process entry point)

## Purpose
Boots the whole process: loads env, creates the auth DB, starts the Mini App HTTP server, builds
the Telegram `Application`, registers background jobs and starts polling. All legacy chat
commands are retired; the Mini App is the only UI.

## Public API / entry points
| Symbol | Role |
|---|---|
| `main()` | entry point (`if __name__ == "__main__": main()`) |
| `setup_bot_menu(app)` | `post_init`: clears every chat command menu; installs the Mini App menu button (`MenuButtonWebApp`) when `MINI_APP_URL` is set, or falls back to `MenuButtonCommands()` when unset |
| `shutdown_bot(app)` | `post_shutdown`: `shutdown_background_tasks()` + `stop_miniapp_server()` |
| `start_command(update, context)` | `/start` in private chat: replies with the Mini App button (or `"Mini App hiện chưa được cấu hình."` when `MINI_APP_URL` is blank), then deletes the command message |
| `drop_user_message` / `drop_user_callback` | every other private message is deleted; inline callbacks only stop their spinner |

## Inputs / outputs
Requires `BOT_TOKEN` (raises `RuntimeError("Thiếu BOT_TOKEN trong file .env")` when missing) and
optionally `MINI_APP_URL`, `ADMIN_USER_IDS`. Side effects: DB creation, HTTP listener start, job
queue registration, long-polling loop.

## Data / state it owns
None of its own; it is the composition root. Order matters:
`init_auth_db()` → `start_miniapp_server()` → build `Application` → `register_symbol_jobs(app)`
→ handlers → `run_polling()`.

## Dependencies
* **Depends on**: `python-dotenv`, `python-telegram-bot` (`Application`, handlers, `WebAppInfo`,
  `MenuButtonWebApp`, `MenuButtonCommands`), `credentials.auth`, `scheduler.symbol_control`,
  `core.analyze` (`shutdown_background_tasks`), `api.server`, `scheduler.miniapp_telegram`.
* **Depended on by**: `systemd/teopard-bot.service` and the VPS deploy tooling —
  `scripts/deploy.sh be|all` and the Windows launcher `deploy_vps.bat` (`scripts/deploy_vps.py`).
  See [`deployment.md`](./deployment.md) for the topology, verbs, smoke checks, failure modes and
  rollback, and [`vps_setup.md`](./vps_setup.md) for first-time provisioning.

## Deployment notes
* Runs from `/opt/teopard_bot` with `.venv/bin/python`; DB at `/data/bot.db`.
* `start_miniapp_server()` binds the HTTP API to `127.0.0.1:8787` (`MINIAPP_HOST` /
  `MINIAPP_PORT`) **inside this process** — restarting `teopard-bot` briefly drops `/api/`
  too, and the UI shell (a separate `teopard-bot-ui` unit on `:3000`) stays up with empty data.
* Secrets come from `/opt/teopard_bot/.env` (600, never committed) plus the Fernet key file
  named by `DATA_ENCRYPTION_KEY_FILE` (`/etc/teopard_bot/data_encryption_key`, 640).

## Failure modes
* Missing `BOT_TOKEN` → immediate, explicit `RuntimeError` (no half-started process).
* The auth table is created **before** the HTTP server can answer a first request, so no
  unauthenticated request hits a missing table.
* Message deletion failures (old/forwarded messages) are swallowed; the bot never replies.
* `post_shutdown` stops active background watchers, stops both `streams.futures_user_stream` and
  `streams.spot_user_stream` (`stop_all_user_streams`), and closes the HTTP listener so a restart
  does not leave a stale listener or leaked `listenKey`.
