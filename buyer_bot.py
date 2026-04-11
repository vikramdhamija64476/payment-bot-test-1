"""
buyer_bot.py — Fixed version
- No ConversationHandler (was causing double-click bug)
- All state managed via temp dict
- New buyer notification to seller on /start
- Proper error logging
"""

import os
import db
import ai_chat
import delivery as dlv
from crypto_worker import generate_unique_usdt_amount
from telegram import Update, InlineKeyboardMarkup, InlineKeyboardButton, Bot
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    MessageHandler, filters, ContextTypes
)

SELLER_ID = int(os.getenv("SELLER_ID"))
BUYER_TOKEN = os.getenv("BUYER_BOT_TOKEN")

# State keys stored in temp[buyer_id]:
# 'waiting' : 'screenshot' | 'binance_txn' | 'email'
# 'order_id', 'plan_id'

temp = {}
dashboard_bot_instance: Bot = None


def main_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("🛍 Browse Products", callback_data="browse")],
        [InlineKeyboardButton("👤 Talk to Seller", callback_data="talk_seller")]
    ])


# ─── START ───────────────────────────────────

async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    buyer_id = update.effective_user.id
    username = update.effective_user.username

    is_new = db.upsert_buyer(buyer_id, username)
    temp.pop(buyer_id, None)  # clear any stuck state

    seller = db.get_seller(SELLER_ID)
    name = seller['business_name'] if seller and seller['business_name'] else "our store"

    if is_new:
        try:
            await dashboard_bot_instance.send_message(
                SELLER_ID,
                f"🆕 *New Customer Started Your Bot!*\n\n"
                f"@{username or 'no username'} (ID: `{buyer_id}`)",
                parse_mode='Markdown'
            )
        except Exception as e:
            print(f"[WARN] New buyer notify failed: {e}")

    await update.message.reply_text(
        f"👋 Welcome to *{name}*!\n\nBrowse products or chat with me for help.",
        parse_mode='Markdown',
        reply_markup=main_kb()
    )


# ─── BROWSE ──────────────────────────────────

async def browse(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    products = db.get_products(SELLER_ID)

    if not products:
        await query.edit_message_text("No products available right now. Check back soon!", reply_markup=main_kb())
        return

    seller = db.get_seller(SELLER_ID)
    name = seller['business_name'] if seller and seller['business_name'] else "our store"
    kb = [[InlineKeyboardButton(f"📦 {p['name']}", callback_data=f"view_product:{p['product_id']}")] for p in products]
    kb.append([InlineKeyboardButton("👤 Talk to Seller", callback_data="talk_seller")])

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
        await query.edit_message_text("No plans yet. Check back soon!",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("◀️ Back", callback_data="browse")]]))
        return

    kb = []
    for pl in plans:
        if product['delivery_type'] == 'credentials':
            stock = db.get_stock_count(pl['plan_id'])
            if stock == 0:
                kb.append([InlineKeyboardButton(f"❌ {pl['label']} — ₹{pl['price_inr']} (Out of Stock)", callback_data="out_of_stock")])
                continue
        kb.append([InlineKeyboardButton(f"✅ {pl['label']} — ₹{pl['price_inr']} / ${pl['price_usdt']}", callback_data=f"buy_plan:{pl['plan_id']}")])
    kb.append([InlineKeyboardButton("◀️ Back", callback_data="browse")])

    delivery_info = {
        'credentials': '⚡ Instant delivery after payment',
        'invite': "📩 You'll provide your email, seller sends invite",
        'manual': '📦 Seller delivers manually after payment'
    }.get(product['delivery_type'], '')

    await query.edit_message_text(
        f"📦 *{product['name']}*\n_{product['description'] or ''}_\n\n{delivery_info}\n\nSelect a plan:",
        parse_mode='Markdown', reply_markup=InlineKeyboardMarkup(kb)
    )


async def out_of_stock_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    await update.callback_query.answer("❌ Out of stock right now", show_alert=True)


# ─── BUY PLAN ────────────────────────────────

async def buy_plan(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    plan_id = int(query.data.split(":")[1])
    buyer_id = update.effective_user.id
    plan = db.get_plan(plan_id)
    seller = db.get_seller(SELLER_ID)

    temp[buyer_id] = {'plan_id': plan_id}

    kb = []
    if seller.get('upi_id'):
        kb.append([InlineKeyboardButton("📱 Pay via UPI", callback_data=f"pay_upi:{plan_id}")])
    if seller.get('binance_id'):
        kb.append([InlineKeyboardButton("🔶 Pay via Binance Pay", callback_data=f"pay_binance:{plan_id}")])
    if seller.get('trc20_wallet'):
        kb.append([InlineKeyboardButton("💎 Pay via USDT (Auto)", callback_data=f"pay_usdt:{plan_id}")])
    kb.append([InlineKeyboardButton("◀️ Back", callback_data=f"view_product:{db.get_product_id_from_plan(plan_id)}")])

    if len(kb) == 1:
        await query.edit_message_text("Payment not set up yet. Talk to seller.", reply_markup=main_kb())
        return

    await query.edit_message_text(
        f"💳 *Choose Payment Method*\n\nPlan: *{plan['label']}*\nPrice: ₹{plan['price_inr']} / ${plan['price_usdt']} USDT",
        parse_mode='Markdown', reply_markup=InlineKeyboardMarkup(kb)
    )


# ─── PAYMENT ─────────────────────────────────

async def pay_upi(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    buyer_id = update.effective_user.id
    plan_id = int(query.data.split(":")[1])
    plan = db.get_plan(plan_id)
    seller = db.get_seller(SELLER_ID)

    order_id = db.create_order(SELLER_ID, buyer_id, plan_id, 'upi', plan['price_inr'], plan['price_usdt'])
    temp[buyer_id] = {'order_id': order_id, 'plan_id': plan_id, 'waiting': 'screenshot'}

    await query.edit_message_text(
        f"📱 *UPI Payment*\n\n"
        f"Amount: *₹{plan['price_inr']}*\n"
        f"UPI ID: `{seller['upi_id']}`\n\n"
        f"1️⃣ Open GPay / PhonePe / Paytm\n"
        f"2️⃣ Pay ₹{plan['price_inr']} to the UPI ID above\n"
        f"3️⃣ Take a screenshot & send it here ⬇️\n\n"
        f"Order ID: `#{order_id}`",
        parse_mode='Markdown'
    )


async def pay_binance(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    buyer_id = update.effective_user.id
    plan_id = int(query.data.split(":")[1])
    plan = db.get_plan(plan_id)
    seller = db.get_seller(SELLER_ID)

    order_id = db.create_order(SELLER_ID, buyer_id, plan_id, 'binance', plan['price_inr'], plan['price_usdt'])
    temp[buyer_id] = {'order_id': order_id, 'plan_id': plan_id, 'waiting': 'binance_txn'}

    await query.edit_message_text(
        f"🔶 *Binance Pay*\n\n"
        f"Amount: *${plan['price_usdt']} USDT*\n"
        f"Binance ID: `{seller['binance_id']}`\n\n"
        f"1️⃣ Open Binance → Pay\n"
        f"2️⃣ Send ${plan['price_usdt']} USDT to the ID above\n"
        f"3️⃣ Send the Transaction ID here ⬇️\n\n"
        f"Order ID: `#{order_id}`",
        parse_mode='Markdown'
    )


async def pay_usdt_auto(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    buyer_id = update.effective_user.id
    plan_id = int(query.data.split(":")[1])
    plan = db.get_plan(plan_id)
    seller = db.get_seller(SELLER_ID)

    order_id = db.create_order(SELLER_ID, buyer_id, plan_id, 'usdt_auto', plan['price_inr'], plan['price_usdt'])
    unique_amount = generate_unique_usdt_amount(float(plan['price_usdt']), order_id)
    db.set_usdt_expected(order_id, unique_amount)

    await query.edit_message_text(
        f"💎 *USDT TRC20 — Auto Verify*\n\n"
        f"Send *exactly* `{unique_amount}` USDT\n"
        f"To wallet:\n`{seller['trc20_wallet']}`\n\n"
        f"⚠️ Send the *exact amount* shown — it's unique to your order.\n"
        f"✅ Delivery triggers automatically once detected (~1 min).\n\n"
        f"Order ID: `#{order_id}`",
        parse_mode='Markdown',
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("❓ Need Help?", callback_data="talk_seller")]])
    )


# ─── ALL MESSAGE HANDLING ────────────────────

async def handle_message(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    buyer_id = update.effective_user.id
    username = update.effective_user.username
    db.upsert_buyer(buyer_id, username)

    state = temp.get(buyer_id, {})
    waiting = state.get('waiting')

    # Live relay to seller
    if ai_chat.is_in_relay(buyer_id):
        text = update.message.text or ""
        try:
            await dashboard_bot_instance.send_message(
                SELLER_ID,
                f"🗣 *Buyer Message*\n@{username or 'no username'} (`{buyer_id}`)\n\n{text}",
                parse_mode='Markdown'
            )
            await update.message.reply_text("✉️ Sent to seller. Waiting for reply...")
        except Exception as e:
            print(f"[ERROR] Relay failed: {e}")
            await update.message.reply_text("❌ Couldn't reach seller right now.")
        return

    # Waiting for screenshot
    if waiting == 'screenshot':
        if not update.message.photo:
            await update.message.reply_text("📸 Please send a *photo* screenshot of your payment.", parse_mode='Markdown')
            return
        order_id = state['order_id']
        plan_id = state['plan_id']
        file_id = update.message.photo[-1].file_id
        db.set_order_proof(order_id, file_id)
        plan = db.get_plan(plan_id)
        try:
            await dashboard_bot_instance.send_photo(
                SELLER_ID, file_id,
                caption=f"📱 *New UPI Payment!*\n\nOrder: `#{order_id}`\nPlan: {plan['label']} — ₹{plan['price_inr']}\nBuyer: @{username or 'no username'} (`{buyer_id}`)\n\nConfirm if you received it:",
                parse_mode='Markdown',
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton(f"✅ Confirm & Deliver #{order_id}", callback_data=f"confirm:{order_id}")],
                    [InlineKeyboardButton(f"❌ Reject #{order_id}", callback_data=f"cancel_order:{order_id}")]
                ])
            )
            print(f"[INFO] Screenshot sent to seller, order #{order_id}")
        except Exception as e:
            print(f"[ERROR] Seller notify failed for order #{order_id}: {e}")
        temp.pop(buyer_id, None)
        await update.message.reply_text(
            f"✅ Screenshot received! Order `#{order_id}` pending seller confirmation.\nYou'll be notified here.",
            parse_mode='Markdown'
        )
        return

    # Waiting for Binance txn
    if waiting == 'binance_txn':
        order_id = state['order_id']
        plan_id = state['plan_id']
        txn_id = update.message.text.strip() if update.message.text else ""
        if not txn_id:
            await update.message.reply_text("Please send the Transaction ID as text.")
            return
        db.set_order_proof(order_id, txn_id)
        plan = db.get_plan(plan_id)
        try:
            await dashboard_bot_instance.send_message(
                SELLER_ID,
                f"🔶 *New Binance Pay!*\n\nOrder: `#{order_id}`\nPlan: {plan['label']} — ${plan['price_usdt']} USDT\nBuyer: @{username or 'no username'} (`{buyer_id}`)\nTxn ID: `{txn_id}`\n\nConfirm if received:",
                parse_mode='Markdown',
                reply_markup=InlineKeyboardMarkup([
                    [InlineKeyboardButton(f"✅ Confirm & Deliver #{order_id}", callback_data=f"confirm:{order_id}")],
                    [InlineKeyboardButton(f"❌ Reject #{order_id}", callback_data=f"cancel_order:{order_id}")]
                ])
            )
        except Exception as e:
            print(f"[ERROR] Seller notify failed for order #{order_id}: {e}")
        temp.pop(buyer_id, None)
        await update.message.reply_text(
            f"✅ Transaction ID received! Order `#{order_id}` pending seller confirmation.\nYou'll be notified here.",
            parse_mode='Markdown'
        )
        return

    # Waiting for email (invite type)
    if waiting == 'email':
        order_id = state['order_id']
        email = update.message.text.strip() if update.message.text else ""
        if '@' not in email or '.' not in email:
            await update.message.reply_text("❌ Invalid email. Please try again:")
            return
        db.set_order_buyer_email(order_id, email)
        temp.pop(buyer_id, None)
        await dlv.deliver(order_id, ctx.bot, dashboard_bot_instance, SELLER_ID)
        return

    # AI chat
    text = update.message.text or ""
    if not text:
        return

    seller = db.get_seller(SELLER_ID)
    if seller and seller.get('ai_enabled', True):
        try:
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
        except Exception as e:
            print(f"[ERROR] AI chat failed: {e}")

    await update.message.reply_text("How can I help? 😊", reply_markup=main_kb())


# ─── TALK TO SELLER ───────────────────────────

async def talk_seller(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    buyer_id = update.effective_user.id
    username = update.effective_user.username
    ai_chat.start_relay(buyer_id, SELLER_ID)
    try:
        await dashboard_bot_instance.send_message(
            SELLER_ID,
            f"🗣 *Buyer wants to talk!*\n@{username or 'no username'} (`{buyer_id}`)\n\nReply to their messages below.",
            parse_mode='Markdown'
        )
    except Exception as e:
        print(f"[WARN] Relay alert failed: {e}")
    await query.edit_message_text(
        "👤 *Connected to seller.*\n\nSend your message below.\nType /endchat to go back to AI.",
        parse_mode='Markdown'
    )


async def end_chat(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    ai_chat.end_relay(update.effective_user.id)
    await update.message.reply_text("✅ Back to AI assistant.", reply_markup=main_kb())


# ─── BUILD APP ───────────────────────────────

def build_buyer_app(dashboard_bot: Bot) -> Application:
    global dashboard_bot_instance
    dashboard_bot_instance = dashboard_bot

    app = Application.builder().token(BUYER_TOKEN).build()

    app.add_handler(CommandHandler("start", start))
    app.add_handler(CommandHandler("endchat", end_chat))
    app.add_handler(CallbackQueryHandler(browse, pattern="^browse$"))
    app.add_handler(CallbackQueryHandler(view_product, pattern="^view_product:"))
    app.add_handler(CallbackQueryHandler(buy_plan, pattern="^buy_plan:"))
    app.add_handler(CallbackQueryHandler(pay_upi, pattern="^pay_upi:"))
    app.add_handler(CallbackQueryHandler(pay_binance, pattern="^pay_binance:"))
    app.add_handler(CallbackQueryHandler(pay_usdt_auto, pattern="^pay_usdt:"))
    app.add_handler(CallbackQueryHandler(talk_seller, pattern="^talk_seller$"))
    app.add_handler(CallbackQueryHandler(out_of_stock_cb, pattern="^out_of_stock$"))
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, handle_message))

    return app
