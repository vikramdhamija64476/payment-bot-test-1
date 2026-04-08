"""
delivery.py — handles all 3 delivery types after payment confirmed
"""

import db
from telegram import Bot
from telegram.error import TelegramError

async def deliver(order_id: int, buyer_bot: Bot, dashboard_bot: Bot, seller_id: int):
    order = db.get_order(order_id)
    plan  = db.get_plan(order['plan_id'])
    product = db.get_product(
        db.get_conn() and None  # just use plan_id to get product
    )
    # re-fetch properly
    import psycopg2
    from psycopg2.extras import RealDictCursor
    import os
    conn = psycopg2.connect(os.getenv("DATABASE_URL"), cursor_factory=RealDictCursor)
    cur = conn.cursor()
    cur.execute("""
        SELECT pr.* FROM pay_products pr
        JOIN pay_plans pl ON pl.product_id = pr.product_id
        WHERE pl.plan_id = %s
    """, (order['plan_id'],))
    product = cur.fetchone()
    cur.close(); conn.close()

    delivery_type = product['delivery_type']
    buyer_id = order['buyer_id']

    if delivery_type == 'credentials':
        await _deliver_credentials(order_id, plan['plan_id'], buyer_id, product, plan, buyer_bot, dashboard_bot, seller_id)

    elif delivery_type == 'invite':
        await _deliver_invite(order_id, buyer_id, product, plan, buyer_bot, dashboard_bot, seller_id, order)

    elif delivery_type == 'manual':
        await _deliver_manual(order_id, buyer_id, product, plan, buyer_bot, dashboard_bot, seller_id)


async def _deliver_credentials(order_id, plan_id, buyer_id, product, plan, buyer_bot, dashboard_bot, seller_id):
    credential = db.claim_stock(plan_id, order_id)

    if not credential:
        # Out of stock — notify seller
        try:
            await dashboard_bot.send_message(
                seller_id,
                f"⚠️ *Out of Stock!*\n\n"
                f"Product: *{product['name']}* — {plan['label']}\n"
                f"Order #{order_id} could not be delivered. Please add more stock immediately.",
                parse_mode='Markdown'
            )
            await buyer_bot.send_message(
                buyer_id,
                "⚠️ Sorry, this product is temporarily out of stock.\n"
                "The seller has been notified. You will receive your order shortly."
            )
        except TelegramError:
            pass
        return

    # Deliver to buyer
    try:
        await buyer_bot.send_message(
            buyer_id,
            f"✅ *Your Order is Ready!*\n\n"
            f"📦 *{product['name']}* — {plan['label']}\n\n"
            f"```\n{credential}\n```\n\n"
            f"⚠️ Do not share these credentials with anyone.\n"
            f"Order ID: `#{order_id}`",
            parse_mode='Markdown'
        )
        db.deliver_order(order_id)

        # Check if stock is now low (≤2 remaining) — warn seller
        remaining = db.get_stock_count(plan_id)
        if remaining <= 2:
            await dashboard_bot.send_message(
                seller_id,
                f"⚠️ *Low Stock Warning*\n\n"
                f"*{product['name']}* — {plan['label']}\n"
                f"Only *{remaining}* account(s) left. Please add more stock.",
                parse_mode='Markdown'
            )
    except TelegramError as e:
        print(f"Delivery error order #{order_id}: {e}")


async def _deliver_invite(order_id, buyer_id, product, plan, buyer_bot, dashboard_bot, seller_id, order):
    buyer_email = order.get('buyer_email')

    if not buyer_email:
        # Ask buyer for email first
        try:
            await buyer_bot.send_message(
                buyer_id,
                f"✅ *Payment Confirmed!*\n\n"
                f"📦 *{product['name']}* — {plan['label']}\n\n"
                f"Please send me your *email address* so the seller can send you the invite.",
                parse_mode='Markdown'
            )
            # buyer_bot will catch the next message as email — handled in buyer_bot.py via state
        except TelegramError:
            pass
        return

    # Email already collected — notify seller to send invite
    try:
        await dashboard_bot.send_message(
            seller_id,
            f"📩 *Invite Needed — Order #{order_id}*\n\n"
            f"Product: *{product['name']}* — {plan['label']}\n"
            f"Buyer Email: `{buyer_email}`\n\n"
            f"Please send the invite to this email, then press the button below to mark as delivered.",
            parse_mode='Markdown',
            reply_markup=_mark_delivered_button(order_id)
        )
        await buyer_bot.send_message(
            buyer_id,
            f"✅ Your email has been sent to the seller.\n"
            f"You will receive the invite shortly!\n\n"
            f"Order ID: `#{order_id}`",
            parse_mode='Markdown'
        )
    except TelegramError as e:
        print(f"Invite delivery error order #{order_id}: {e}")


async def _deliver_manual(order_id, buyer_id, product, plan, buyer_bot, dashboard_bot, seller_id):
    try:
        await dashboard_bot.send_message(
            seller_id,
            f"📦 *Manual Delivery Required — Order #{order_id}*\n\n"
            f"Product: *{product['name']}* — {plan['label']}\n"
            f"Buyer ID: `{buyer_id}`\n\n"
            f"Reply to this message with the file, link, or text to deliver.\n"
            f"I will forward it to the buyer automatically.",
            parse_mode='Markdown',
            reply_markup=_mark_delivered_button(order_id)
        )
        await buyer_bot.send_message(
            buyer_id,
            f"✅ *Payment Confirmed!*\n\n"
            f"📦 *{product['name']}* — {plan['label']}\n\n"
            f"The seller is preparing your order. You will receive it here shortly.\n"
            f"Order ID: `#{order_id}`",
            parse_mode='Markdown'
        )
    except TelegramError as e:
        print(f"Manual delivery error order #{order_id}: {e}")


def _mark_delivered_button(order_id: int):
    from telegram import InlineKeyboardMarkup, InlineKeyboardButton
    return InlineKeyboardMarkup([[
        InlineKeyboardButton(f"✅ Mark #{order_id} Delivered", callback_data=f"mark_delivered:{order_id}")
    ]])


async def forward_manual_delivery(order_id: int, message, buyer_bot: Bot):
    """Called when seller replies with content for manual delivery."""
    order = db.get_order(order_id)
    buyer_id = order['buyer_id']

    try:
        await buyer_bot.send_message(buyer_id, f"📦 *Your order is here!* Order `#{order_id}`", parse_mode='Markdown')

        if message.text:
            await buyer_bot.send_message(buyer_id, message.text)
        elif message.document:
            await buyer_bot.send_document(buyer_id, message.document.file_id)
        elif message.photo:
            await buyer_bot.send_photo(buyer_id, message.photo[-1].file_id)
        elif message.video:
            await buyer_bot.send_video(buyer_id, message.video.file_id)
        elif message.audio:
            await buyer_bot.send_audio(buyer_id, message.audio.file_id)

        db.deliver_order(order_id)
        return True
    except TelegramError as e:
        print(f"Forward delivery error: {e}")
        return False
