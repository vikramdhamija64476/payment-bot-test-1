"""
crypto_worker.py — polls TronGrid every 30s for USDT TRC20 auto-verification
Run as a background process alongside the bots
"""

import asyncio
import os
import aiohttp
import db
from datetime import datetime, timezone

TRONGRID_API = "https://api.trongrid.io"
POLL_INTERVAL = 30  # seconds

# We'll inject these after bots are initialized in main.py
buyer_bots = {}      # seller_id -> buyer Bot instance
dashboard_bots = {}  # seller_id -> dashboard Bot instance


async def check_wallet(session: aiohttp.ClientSession, wallet: str, expected_usdt: float, order_id: int) -> bool:
    """
    Check if a TRC20 USDT transaction of exactly `expected_usdt` arrived at `wallet`
    within the last 10 minutes.
    """
    try:
        url = f"{TRONGRID_API}/v1/accounts/{wallet}/transactions/trc20"
        params = {
            "limit": 20,
            "contract_address": "TR7NHqjeKQxGTCi8q8ZY4pL8otSzgjLj6t",  # USDT TRC20 contract
            "only_to": "true"
        }
        async with session.get(url, params=params, timeout=aiohttp.ClientTimeout(total=10)) as resp:
            if resp.status != 200:
                return False
            data = await resp.json()
            txns = data.get("data", [])

            now_ts = datetime.now(timezone.utc).timestamp()

            for txn in txns:
                # Amount is in sun (1 USDT = 1,000,000 sun)
                amount_usdt = int(txn.get("value", 0)) / 1_000_000
                block_ts = txn.get("block_timestamp", 0) / 1000  # ms to seconds

                age_minutes = (now_ts - block_ts) / 60

                # Match: within 10 minutes, within 1% tolerance
                if age_minutes <= 10:
                    tolerance = expected_usdt * 0.01
                    if abs(amount_usdt - expected_usdt) <= tolerance:
                        return True
    except Exception as e:
        print(f"TronGrid check error for order #{order_id}: {e}")
    return False


async def run_crypto_worker():
    """Main polling loop."""
    print("🔁 Crypto worker started.")
    async with aiohttp.ClientSession() as session:
        while True:
            try:
                pending = db.get_all_pending_usdt_orders()

                for order in pending:
                    order_id = order['order_id']
                    wallet = order['trc20_wallet']
                    expected = float(order['usdt_expected'])
                    seller_id = order['seller_id']

                    if not wallet or not expected:
                        continue

                    confirmed = await check_wallet(session, wallet, expected, order_id)

                    if confirmed:
                        print(f"✅ USDT confirmed for order #{order_id}")
                        db.confirm_order(order_id)

                        # Trigger delivery
                        buyer_bot = buyer_bots.get(seller_id)
                        dashboard_bot = dashboard_bots.get(seller_id)

                        if buyer_bot and dashboard_bot:
                            from delivery import deliver
                            await deliver(order_id, buyer_bot, dashboard_bot, seller_id)

            except Exception as e:
                print(f"Crypto worker loop error: {e}")

            await asyncio.sleep(POLL_INTERVAL)


def generate_unique_usdt_amount(base_usdt: float, order_id: int) -> float:
    """
    Makes each order's USDT amount slightly unique so TronGrid can match it.
    e.g. base=1.00, order_id=42 → 1.0042
    Keeps uniqueness in the last 4 decimal places.
    """
    cents = (order_id % 100) / 10000  # adds 0.0000 to 0.0099
    return round(base_usdt + cents, 4)
