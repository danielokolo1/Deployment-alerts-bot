"""Entry point: python -m dabot.main [config.toml]"""
from __future__ import annotations

import asyncio
import logging
import os
import sys

from dotenv import load_dotenv
from telegram import Update
from telegram.constants import ParseMode
from telegram.ext import Application, ApplicationBuilder

from .app import App
from .config import load_config
from .db import Database
from .dispatcher import Dispatcher
from .reminders import reminder_loop
from .tgui import BOT_COMMANDS, register

log = logging.getLogger("dabot")


async def _housekeeping(app: App) -> None:
    while True:
        await asyncio.sleep(60)
        parts = []
        for k, m in app.monitors.items():
            st = m.status
            lat = f"{st.avg_latency:.1f}s" if st.avg_latency is not None else "-"
            parts.append(f"{k}={st.state.value}@{st.last_block} lat={lat}")
        log.info("health: %s", " | ".join(parts))
        try:
            await app.db.prune_deployments(30)
        except Exception:  # noqa: BLE001
            log.exception("prune failed")


def build(config_path: str) -> Application:
    load_dotenv()
    cfg = load_config(config_path)
    logging.basicConfig(level=getattr(logging, cfg.log_level.upper(), logging.INFO),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    if not cfg.bot_token:
        raise SystemExit("TELEGRAM_BOT_TOKEN is not set (see .env.example)")
    if not cfg.admin_ids:
        raise SystemExit("TELEGRAM_ADMIN_IDS is not set: the bot refuses to run without an admin")

    db = Database(cfg.db_path)
    disp = Dispatcher(cfg, db)
    app = App(cfg, db, disp)

    async def post_init(application: Application) -> None:
        await db.open()
        await disp.load()
        application.bot_data["app"] = app
        disp.start(application.bot)
        app.start_monitors()
        app.background.append(asyncio.create_task(reminder_loop(disp), name="reminders"))
        app.background.append(asyncio.create_task(_housekeeping(app), name="housekeeping"))
        try:
            await application.bot.set_my_commands(BOT_COMMANDS)
        except Exception:  # noqa: BLE001
            log.warning("could not set bot commands")
        chains = ", ".join(c.name for c in cfg.chains.values())
        await disp.notify(f"✅ <b>Deployment alert bot started</b>\nMonitoring: {chains}\nSend /menu to open the dashboard.")
        log.info("started; admins=%s chains=%s", cfg.admin_ids, list(cfg.chains))

    async def post_shutdown(application: Application) -> None:
        await app.stop()
        await disp.stop()
        await db.close()

    application = (ApplicationBuilder().token(cfg.bot_token).concurrent_updates(True)
                   .post_init(post_init).post_shutdown(post_shutdown).build())
    register(application)
    return application


def main() -> None:
    path = sys.argv[1] if len(sys.argv) > 1 else os.environ.get("DABOT_CONFIG", "config.toml")
    application = build(path)
    application.run_polling(allowed_updates=[Update.MESSAGE, Update.CALLBACK_QUERY], drop_pending_updates=True)


if __name__ == "__main__":
    main()
