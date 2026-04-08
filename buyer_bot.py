"""
buyer_bot.py — Public-facing bot buyers interact with
"""

import os
import db
import ai_chat
import delivery as dlv
from crypto_worker import generate_unique_usdt_amount
from telegram import Update, InlineKeyboardMarkup, InlineKeyboardButton, Bot
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    MessageHandler, ConversationHandler, filters, ContextTypes
)

SELLER_ID = int(os.getenv("SELLER_ID"))
BUYER_TOKEN = os.getenv("BUYER_BOT_TOKEN")
DASHBOARD_TOKEN = os.getenv("DASHBOARD_BOT_TOKEN")

# States
WAIT_EMAIL, WAIT_SCREENSHOT, WAIT_BINANCE_TXN = range(3)

# Temp state per buyer
temp = {}

# Dashboard bot reference (injected from main.py)
dashboard_bot_instance: Bot = None


# ─── START / BROWSE ──────────────────────────

async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    buyer_id = update.effective_user.id
    username = update.effective_user.username
    db.upsert_buyer(buyer_id, username)

    seller = db.get_seller(SELLER_ID)
    name = seller['business_name'] if seller and seller['business_name'] else "our store"

    await update.message.reply_text(
        f"👋 Welcome to *{name}*!\n\nBrowse our products below or chat with me for help.",
        parse_mode='Markdown',
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🛍 Browse Products", callback_data="browse")],
            [InlineKeyboardButton("👤 Talk to Seller", callback_data="talk_seller")]
        ])
    )


async def browse(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    products = db.get_products(SELLER_ID)

    if not products:
        await query.edit_message_text("No products available right now. Check back soon!")
        return

    kb = [[InlineKeyboardButton(f"📦 {p['name']}", callback_data=f"view_product:{p['product_id']}")] for p in products]
    kb.append([InlineKeyboardButton("👤 Talk to Seller", callback_data="talk_seller")])

    seller = db.get_seller(SELLER_ID)
    name = seller['business_name'] if seller and seller['business_name'] else "our store"

    await query.edit_message_text(
        f"🛍 *{name}* — Products\n\nSelect a product:",
        parse_mode='Markdown', reply_markup=InlineKeyboardMarkup(kb)
    )


async def view_product(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    product_id = int(query.data.split(":")[1])
    product = db.get_product(product_id)
    plans = db.get_plans(product_id)

    if not plans:
        await query.edit_message_text("This product has no plans yet. Check back soon!")
        return

    kb = []
    for pl in plans:
        # Check stock for credentials type
        if product['delivery_type'] == 'credentials':
            stock = db.get_stock_count(pl['plan_id'])
            if stock == 0:
                kb.append([InlineKeyboardButton(f"❌ {pl['label']} — ₹{pl['price_inr']} (Out of Stock)", callback_data="out_of_stock")])
                continue
        kb.append([InlineKeyboardButton(f"✅ {pl['label']} — ₹{pl['price_inr']} / ${pl['price_usdt']}", callback_data=f"buy_plan:{pl['plan_id']}")])

    kb.append([InlineKeyboardButton("◀️ Back", callback_data="browse")])

    delivery_info = {
        'credentials': '⚡ Instant delivery after payment',
        'invite': '📩 Invite sent after payment (you\'ll provide your email)',
        'manual': '📦 Seller delivers manually after payment'
    }.get(product['delivery_type'], '')

    await query.edit_message_text(
        f"📦 *{product['name']}*\n"
        f"_{product['description'] or ''}_\n\n"
        f"{delivery_info}\n\n"
        f"Select a plan:",
        parse_mode='Markdown', reply_markup=InlineKeyboardMarkup(kb)
    )


async def out_of_stock_cb(update, ctx):
    await update.callback_query.answer("❌ Out of stock", show_alert=True)


# ─── PAYMENT FLOW ────────────────────────────

async def buy_plan(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    plan_id = int(query.data.split(":")[1])
    buyer_id = update.effective_user.id
    plan = db.get_plan(plan_id)
    seller = db.get_seller(SELLER_ID)

    temp[buyer_id] = {'plan_id': plan_id, 'plan': plan}

    # Build payment options based on what seller has set up
    kb = []
    if seller.get('upi_id'):
        kb.append([InlineKeyboardButton("📱 Pay via UPI", callback_data=f"pay_upi:{plan_id}")])
    if seller.get('binance_id'):
        kb.append([InlineKeyboardButton("🔶 Pay via Binance Pay", callback_data=f"pay_binance:{plan_id}")])
    if seller.get('trc20_wallet'):
        kb.append([InlineKeyboardButton("💎 Pay via USDT (Auto)", callback_data=f"pay_usdt:{plan_id}")])
    kb.append([InlineKeyboardButton("◀️ Back", callback_data=f"view_product:{_get_product_id(plan_id)}")])

    if not kb[:-1]:
        await query.edit_message_text("Payment not configured yet. Talk to seller.")
        return

    await query.edit_message_text(
        f"💳 *Choose Payment Method*\n\n"
        f"Plan: *{plan['label']}*\n"
        f"Price: ₹{plan['price_inr']} / ${plan['price_usdt']} USDT",
        parse_mode='Markdown', reply_markup=InlineKeyboardMarkup(kb)
    )


def _get_product_id(plan_id: int) -> int:
    plan = db.get_plan(plan_id)
    import psycopg2; from psycopg2.extras import RealDictCursor
    conn = psycopg2.connect(os.getenv("DATABASE_URL"), cursor_factory=RealDictCursor)
    cur = conn.cursor()
    cur.execute("SELECT product_id FROM pay_plans WHERE plan_id=%s", (plan_id,))
    row = cur.fetchone(); cur.close(); conn.close()
    return row['product_id']


async def pay_upi(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    buyer_id = update.effective_user.id
    plan_id = int(query.data.split(":")[1])
    plan = db.get_plan(plan_id)
    seller = db.get_seller(SELLER_ID)

    order_id = db.create_order(SELLER_ID, buyer_id, plan_id, 'upi',
                                plan['price_inr'], plan['price_usdt'])
    temp[buyer_id] = {'order_id': order_id, 'plan_id': plan_id}

    await query.edit_message_text(
        f"📱 *UPI Payment*\n\n"
        f"Amount: *₹{plan['price_inr']}*\n"
        f"UPI ID: `{seller['upi_id']}`\n\n"
        f"1️⃣ Open GPay / PhonePe / Paytm\n"
        f"2️⃣ Pay ₹{plan['price_inr']} to the UPI ID above\n"
        f"3️⃣ Take a screenshot\n"
        f"4️⃣ Send the screenshot here\n\n"
        f"Order ID: `#{order_id}`",
        parse_mode='Markdown'
    )
    return WAIT_SCREENSHOT


async def pay_binance(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    buyer_id = update.effective_user.id
    plan_id = int(query.data.split(":")[1])
    plan = db.get_plan(plan_id)
    seller = db.get_seller(SELLER_ID)

    order_id = db.create_order(SELLER_ID, buyer_id, plan_id, 'binance',
                                plan['price_inr'], plan['price_usdt'])
    temp[buyer_id] = {'order_id': order_id}

    await query.edit_message_text(
        f"🔶 *Binance Pay*\n\n"
        f"Amount: *${plan['price_usdt']} USDT*\n"
        f"Binance ID: `{seller['binance_id']}`\n\n"
        f"1️⃣ Open Binance app → Pay\n"
        f"2️⃣ Send ${plan['price_usdt']} USDT to the Binance ID above\n"
        f"3️⃣ Send the Transaction ID here\n\n"
        f"Order ID: `#{order_id}`",
        parse_mode='Markdown'
    )
    return WAIT_BINANCE_TXN


async def pay_usdt_auto(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    buyer_id = update.effective_user.id
    plan_id = int(query.data.split(":")[1])
    plan = db.get_plan(plan_id)
    seller = db.get_seller(SELLER_ID)

    # Create order first to get order_id, then compute unique amount
    order_id = db.create_order(SELLER_ID, buyer_id, plan_id, 'usdt_auto',
                                plan['price_inr'], plan['price_usdt'])
    unique_amount = generate_unique_usdt_amount(float(plan['price_usdt']), order_id)

    # Save unique amount
    import psycopg2
    conn = psycopg2.connect(os.getenv("DATABASE_URL"))
    cur = conn.cursor()
    cur.execute("UPDATE pay_orders SET usdt_expected=%s WHERE order_id=%s", (unique_amount, order_id))
    conn.commit(); cur.close(); conn.close()

    await query.edit_message_text(
        f"💎 *USDT TRC20 — Auto Verify*\n\n"
        f"Send *exactly* `{unique_amount}` USDT\n"
        f"To wallet:\n`{seller['trc20_wallet']}`\n\n"
        f"⚠️ Send the *exact amount* shown above — it's unique to your order.\n"
        f"✅ Delivery is automatic once payment is detected.\n\n"
        f"Order ID: `#{order_id}`",
        parse_mode='Markdown',
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❓ Need Help?", callback_data="talk_seller")]])
    )
    return ConversationHandler.END


async def recv_screenshot(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    buyer_id = update.effective_user.id
    order_id = temp.get(buyer_id, {}).get('order_id')

    if not order_id:
        await update.message.reply_text("Something went wrong. Please start over.")
        return ConversationHandler.END

    if not update.message.photo:
        await update.message.reply_text("Please send a screenshot image.")
        return WAIT_SCREENSHOT

    file_id = update.message.photo[-1].file_id
    db.set_order_proof(order_id, file_id)

    # Forward to seller dashboard
    plan = db.get_plan(temp[buyer_id]['plan_id'])
    try:
        await dashboard_bot_instance.send_photo(
            SELLER_ID,
            file_id,
            caption=f"📱 *UPI Payment Screenshot*\nOrder #{order_id}\n"
                    f"Plan: {plan['label']} — ₹{plan['price_inr']}\n"
                    f"Buyer: @{update.effective_user.username or buyer_id}\n\n"
                    f"Confirm if payment received:",
            parse_mode='Markdown',
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(f"✅ Confirm #{order_id}", callback_data=f"confirm:{order_id}")],
                [InlineKeyboardButton(f"❌ Reject #{order_id}", callback_data=f"cancel:{order_id}")]
            ])
        )
    except Exception as e:
        print(f"Failed to notify seller: {e}")

    await update.message.reply_text(
        f"✅ Screenshot received! Order #{order_id}\n\nWaiting for seller to confirm payment. You'll be notified here.",
    )
    return ConversationHandler.END


async def recv_binance_txn(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    buyer_id = update.effective_user.id
    order_id = temp.get(buyer_id, {}).get('order_id')
    txn_id = update.message.text.strip()

    if not order_id:
        await update.message.reply_text("Something went wrong. Please start over.")
        return ConversationHandler.END

    db.set_order_proof(order_id, txn_id)

    plan_id = db.get_order(order_id)['plan_id']
    plan = db.get_plan(plan_id)

    try:
        await dashboard_bot_instance.send_message(
            SELLER_ID,
            f"🔶 *Binance Pay Transaction*\nOrder #{order_id}\n"
            f"Plan: {plan['label']} — ${plan['price_usdt']} USDT\n"
            f"Buyer: @{update.effective_user.username or buyer_id}\n"
            f"Txn ID: `{txn_id}`\n\nConfirm if received:",
            parse_mode='Markdown',
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton(f"✅ Confirm #{order_id}", callback_data=f"confirm:{order_id}")],
                [InlineKeyboardButton(f"❌ Reject #{order_id}", callback_data=f"cancel:{order_id}")]
            ])
        )
    except Exception as e:
        print(f"Failed to notify seller: {e}")

    await update.message.reply_text(
        f"✅ Transaction ID received! Order #{order_id}\n\nWaiting for seller confirmation.",
    )
    return ConversationHandler.END


# ─── EMAIL COLLECTION (for invite type) ──────

async def recv_email_for_invite(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    buyer_id = update.effective_user.id
    order_id = temp.get(buyer_id, {}).get('pending_invite_order')

    if not order_id:
        return ConversationHandler.END

    email = update.message.text.strip()
    if '@' not in email:
        await update.message.reply_text("That doesn't look like a valid email. Please try again:")
        return WAIT_EMAIL

    db.set_order_buyer_email(order_id, email)
    await dlv.deliver(order_id, ctx.bot, dashboard_bot_instance, SELLER_ID)
    temp[buyer_id].pop('pending_invite_order', None)
    return ConversationHandler.END


# ─── TALK TO SELLER / LIVE RELAY ─────────────

async def talk_seller(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    buyer_id = update.effective_user.id
    ai_chat.start_relay(buyer_id, SELLER_ID)

    try:
        await dashboard_bot_instance.send_message(
            SELLER_ID,
            f"🗣 *Buyer wants to talk!*\n"
            f"Buyer: @{update.effective_user.username or 'unknown'}\n"
            f"ID: {buyer_id}\n\n"
            f"Reply to this message to respond to them.",
            parse_mode='Markdown'
        )
    except Exception:
        pass

    await query.edit_message_text(
        "👤 You're now connected to the seller.\n\nSend your message below and they'll reply shortly.\n\nPress /endchat to go back to AI assistant."
    )


async def end_chat(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    buyer_id = update.effective_user.id
    ai_chat.end_relay(buyer_id)
    await update.message.reply_text(
        "✅ Chat ended. AI assistant is back online.",
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("🛍 Browse Products", callback_data="browse")]])
    )


# ─── MESSAGE HANDLER (AI chat + relay) ───────

async def handle_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    buyer_id = update.effective_user.id
    username = update.effective_user.username
    db.upsert_buyer(buyer_id, username)

    text = update.message.text or ""

    # If in live relay — forward to seller
    if ai_chat.is_in_relay(buyer_id):
        try:
            await dashboard_bot_instance.send_message(
                SELLER_ID,
                f"🗣 *Buyer Message*\n"
                f"Buyer: @{username or 'unknown'}\n"
                f"ID: {buyer_id}\n\n"
                f"{text}",
                parse_mode='Markdown'
            )
            await update.message.reply_text("✉️ Message sent to seller. Waiting for reply...")
        except Exception:
            await update.message.reply_text("Couldn't reach seller. Try again.")
        return

    # Check if waiting for email
    if temp.get(buyer_id, {}).get('pending_invite_order'):
        await recv_email_for_invite(update, ctx)
        return

    # AI chat
    seller = db.get_seller(SELLER_ID)
    if seller and seller.get('ai_enabled'):
        reply = await ai_chat.get_ai_reply(buyer_id, text, SELLER_ID)
        if reply:
            await update.message.reply_text(
                reply,
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton("🛍 Browse Products", callback_data="browse"),
                     InlineKeyboardButton("👤 Talk to Seller", callback_data="talk_seller")]
                ])
            )
            return

    # Fallback
    await update.message.reply_text(
        "How can I help you?",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🛍 Browse Products", callback_data="browse")],
            [InlineKeyboardButton("👤 Talk to Seller", callback_data="talk_seller")]
        ])
    )


# ─── BUILD APP ───────────────────────────────

def build_buyer_app(dashboard_bot: Bot) -> Application:
    global dashboard_bot_instance
    dashboard_bot_instance = dashboard_bot

    app = Application.builder().token(BUYER_TOKEN).build()

    payment_conv = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(pay_upi, pattern="^pay_upi:"),
            CallbackQueryHandler(pay_binance, pattern="^pay_binance:"),
        ],
        states={
            WAIT_SCREENSHOT: [MessageHandler(filters.PHOTO, recv_screenshot),
                              MessageHandler(filters.TEXT, lambda u,c: u.message.reply_text("Please send a photo screenshot."))],
            WAIT_BINANCE_TXN: [MessageHandler(filters.TEXT & ~filters.COMMAND, recv_binance_txn)],
        },
        fallbacks=[CommandHandler("cancel", lambda u,c: ConversationHandler.END)],
        allow_reentry=True
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("endchat", end_chat))
    app.add_handler(payment_conv)
    app.add_handler(CallbackQueryHandler(browse, pattern="^browse$"))
    app.add_handler(CallbackQueryHandler(view_product, pattern="^view_product:"))
    app.add_handler(CallbackQueryHandler(buy_plan, pattern="^buy_plan:"))
    app.add_handler(CallbackQueryHandler(pay_usdt_auto, pattern="^pay_usdt:"))
    app.add_handler(CallbackQueryHandler(talk_seller, pattern="^talk_seller$"))
    app.add_handler(CallbackQueryHandler(out_of_stock_cb, pattern="^out_of_stock$"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, handle_message))

    return app
