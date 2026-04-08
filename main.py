"""
main.py — Launches dashboard bot, buyer bot, and crypto worker together
"""

import asyncio
import os
import db
import crypto_worker
from dashboard_bot import build_dashboard_app
from buyer_bot import build_buyer_app
from telegram import Bot


async def main():
    print("🚀 Starting Uzeron PayBot...")

    # Init DB tables on first run
    db.create_tables()

    # Create bot instances
    dashboard_bot = Bot(token=os.getenv("DASHBOARD_BOT_TOKEN"))
    buyer_bot     = Bot(token=os.getenv("BUYER_BOT_TOKEN"))

    # Register bots in crypto worker so it can trigger delivery
    seller_id = int(os.getenv("SELLER_ID"))
    crypto_worker.buyer_bots[seller_id]     = buyer_bot
    crypto_worker.dashboard_bots[seller_id] = dashboard_bot

    # Build apps (inject cross-bot references)
    dashboard_app = build_dashboard_app(buyer_bot)
    buyer_app     = build_buyer_app(dashboard_bot)

    # Initialize all apps
    await dashboard_app.initialize()
    await buyer_app.initialize()
    await dashboard_app.start()
    await buyer_app.start()

    # Start polling + crypto worker concurrently
    await asyncio.gather(
        dashboard_app.updater.start_polling(drop_pending_updates=True),
        buyer_app.updater.start_polling(drop_pending_updates=True),
        crypto_worker.run_crypto_worker()
    )


if __name__ == "__main__":
    asyncio.run(main())
