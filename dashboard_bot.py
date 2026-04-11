"""
dashboard_bot.py — Seller's private control panel
Only the seller (SELLER_ID env var) can use this bot.
"""

import os
import asyncio
import db
import delivery as dlv
import ai_chat
from crypto_worker import generate_unique_usdt_amount
from telegram import Update, InlineKeyboardMarkup, InlineKeyboardButton, Bot
from telegram.ext import (
    Application, CommandHandler, CallbackQueryHandler,
    MessageHandler, ConversationHandler, filters, ContextTypes
)

SELLER_ID = int(os.getenv("SELLER_ID"))
DASHBOARD_TOKEN = os.getenv("DASHBOARD_BOT_TOKEN")
BUYER_TOKEN = os.getenv("BUYER_BOT_TOKEN")

# Conversation states
(
    WAIT_BUSINESS_NAME, WAIT_UPI, WAIT_BINANCE, WAIT_TRC20,
    WAIT_AI_PERSONA, WAIT_PRODUCT_NAME, WAIT_PRODUCT_DESC,
    WAIT_DELIVERY_TYPE, WAIT_PLAN_LABEL, WAIT_PLAN_PRICE_INR,
    WAIT_PLAN_PRICE_USDT, WAIT_STOCK_BULK, WAIT_BROADCAST_MSG,
    WAIT_MANUAL_DELIVERY
) = range(14)

# Temp storage per conversation
temp = {}

# Reference to buyer bot (injected from main.py)
buyer_bot_instance: Bot = None


def auth(func):
    """Decorator — only seller can use this bot."""
    async def wrapper(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        if update.effective_user.id != SELLER_ID:
            await update.effective_message.reply_text("❌ Unauthorized.")
            return
        return await func(update, ctx)
    return wrapper


# ─── MAIN MENU ───────────────────────────────

def main_menu_kb():
    return InlineKeyboardMarkup([
        [InlineKeyboardButton("📦 Products", callback_data="menu_products"),
         InlineKeyboardButton("💳 Payments", callback_data="menu_payments")],
        [InlineKeyboardButton("🛒 Pending Orders", callback_data="menu_pending"),
         InlineKeyboardButton("📊 Stats", callback_data="menu_stats")],
        [InlineKeyboardButton("📢 Broadcast", callback_data="menu_broadcast"),
         InlineKeyboardButton("🤖 AI Settings", callback_data="menu_ai")],
        [InlineKeyboardButton("⚙️ Business Name", callback_data="menu_bizname")]
    ])

@auth
async def start(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    seller = db.get_seller(SELLER_ID)
    if not seller:
        db.upsert_seller(SELLER_ID)
    name = seller['business_name'] if seller and seller['business_name'] else "your store"
    await update.message.reply_text(
        f"👋 Welcome to your Dashboard!\n\n🏪 *{name}*\n\nWhat would you like to do?",
        parse_mode='Markdown', reply_markup=main_menu_kb()
    )


# ─── STATS ───────────────────────────────────

async def show_stats(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    stats = db.get_seller_stats(SELLER_ID)
    await query.edit_message_text(
        f"📊 *Your Stats*\n\n"
        f"Today: *{stats['today_orders']}* orders — ₹{stats['today_inr']}\n"
        f"All time: *{stats['total_orders']}* orders — ₹{stats['total_inr']}\n"
        f"Pending: *{stats['pending_orders']}* orders",
        parse_mode='Markdown',
        reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("◀️ Back", callback_data="menu_back")]])
    )


# ─── PENDING ORDERS ───────────────────────────

async def show_pending(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    orders = db.get_pending_orders(SELLER_ID)

    if not orders:
        await query.edit_message_text(
            "✅ No pending orders right now.",
            reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("◀️ Back", callback_data="menu_back")]])
        )
        return

    for order in orders:
        method_emoji = {"upi": "📱", "binance": "🔶", "usdt_auto": "💎"}.get(order['payment_method'], "💳")
        kb = []
        if order['payment_method'] in ('upi', 'binance'):
            kb.append([InlineKeyboardButton(f"✅ Confirm Payment #{order['order_id']}", callback_data=f"confirm:{order['order_id']}")])
        kb.append([InlineKeyboardButton(f"❌ Cancel #{order['order_id']}", callback_data=f"cancel:{order['order_id']}")])

        text = (
            f"🛒 *Order #{order['order_id']}*\n"
            f"Product: {order['product_name']} — {order['plan_label']}\n"
            f"Buyer: @{order['buyer_username'] or order['buyer_id']}\n"
            f"Payment: {method_emoji} {order['payment_method'].upper()} — ₹{order['amount_inr']}\n"
            f"Status: {order['status']}"
        )
        if order['proof_file_id']:
            await update.effective_chat.send_photo(order['proof_file_id'], caption=text, parse_mode='Markdown',
                                                    reply_markup=InlineKeyboardMarkup(kb))
        else:
            await update.effective_chat.send_message(text, parse_mode='Markdown', reply_markup=InlineKeyboardMarkup(kb))


async def confirm_payment_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    order_id = int(query.data.split(":")[1])
    db.confirm_order(order_id)
    await query.edit_message_reply_markup(None)
    await query.message.reply_text(f"✅ Order #{order_id} confirmed. Triggering delivery...")
    await dlv.deliver(order_id, buyer_bot_instance,
                      ctx.bot, SELLER_ID)


async def cancel_order_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    order_id = int(query.data.split(":")[1])  # works for both cancel_order:X
    import psycopg2; from psycopg2.extras import RealDictCursor
    conn = psycopg2.connect(os.getenv("DATABASE_URL"), cursor_factory=RealDictCursor)
    cur = conn.cursor()
    cur.execute("UPDATE pay_orders SET status='cancelled' WHERE order_id=%s", (order_id,))
    conn.commit(); cur.close(); conn.close()
    await query.edit_message_reply_markup(None)
    await query.message.reply_text(f"❌ Order #{order_id} cancelled.")


async def mark_delivered_cb(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    order_id = int(query.data.split(":")[1])
    db.deliver_order(order_id)
    await query.edit_message_reply_markup(None)
    await query.message.reply_text(f"✅ Order #{order_id} marked as delivered.")


# ─── PAYMENT SETUP ───────────────────────────

async def menu_payments(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    query = update.callback_query
    await query.answer()
    seller = db.get_seller(SELLER_ID)
    await query.edit_message_text(
        f"💳 *Payment Settings*\n\n"
        f"UPI ID: `{seller['upi_id'] or 'Not set'}`\n"
        f"Binance ID: `{seller['binance_id'] or 'Not set'}`\n"
        f"TRC20 Wallet: `{seller['trc20_wallet'] or 'Not set'}`",
        parse_mode='Markdown',
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("Set UPI", callback_data="set_upi"),
             InlineKeyboardButton("Set Binance", callback_data="set_binance")],
            [InlineKeyboardButton("Set TRC20 Wallet", callback_data="set_trc20")],
            [InlineKeyboardButton("◀️ Back", callback_data="menu_back")]
        ])
    )

async def set_upi_cb(update, ctx):
    await update.callback_query.answer()
    await update.callback_query.edit_message_text("Send your UPI ID (e.g. name@upi):")
    return WAIT_UPI

async def recv_upi(update, ctx):
    db.update_seller_field(SELLER_ID, 'upi_id', update.message.text.strip())
    await update.message.reply_text("✅ UPI ID saved!", reply_markup=main_menu_kb())
    return ConversationHandler.END

async def set_binance_cb(update, ctx):
    await update.callback_query.answer()
    await update.callback_query.edit_message_text("Send your Binance Pay ID:")
    return WAIT_BINANCE

async def recv_binance(update, ctx):
    db.update_seller_field(SELLER_ID, 'binance_id', update.message.text.strip())
    await update.message.reply_text("✅ Binance ID saved!", reply_markup=main_menu_kb())
    return ConversationHandler.END

async def set_trc20_cb(update, ctx):
    await update.callback_query.answer()
    await update.callback_query.edit_message_text("Send your USDT TRC20 wallet address:")
    return WAIT_TRC20

async def recv_trc20(update, ctx):
    db.update_seller_field(SELLER_ID, 'trc20_wallet', update.message.text.strip())
    await update.message.reply_text("✅ TRC20 wallet saved!", reply_markup=main_menu_kb())
    return ConversationHandler.END


# ─── BUSINESS NAME ────────────────────────────

async def menu_bizname(update, ctx):
    await update.callback_query.answer()
    await update.callback_query.edit_message_text("Send your business name:")
    return WAIT_BUSINESS_NAME

async def recv_bizname(update, ctx):
    db.update_seller_field(SELLER_ID, 'business_name', update.message.text.strip())
    await update.message.reply_text("✅ Business name saved!", reply_markup=main_menu_kb())
    return ConversationHandler.END


# ─── AI SETTINGS ─────────────────────────────

async def menu_ai(update, ctx):
    query = update.callback_query
    await query.answer()
    seller = db.get_seller(SELLER_ID)
    status = "🟢 ON" if seller['ai_enabled'] else "🔴 OFF"
    await query.edit_message_text(
        f"🤖 *AI Chat Settings*\n\nStatus: {status}\n\nPersona:\n_{seller['ai_persona'] or 'Default'}_",
        parse_mode='Markdown',
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("Toggle AI ON/OFF", callback_data="toggle_ai")],
            [InlineKeyboardButton("Edit AI Persona", callback_data="edit_persona")],
            [InlineKeyboardButton("◀️ Back", callback_data="menu_back")]
        ])
    )

async def toggle_ai(update, ctx):
    await update.callback_query.answer()
    seller = db.get_seller(SELLER_ID)
    db.update_seller_field(SELLER_ID, 'ai_enabled', not seller['ai_enabled'])
    await menu_ai(update, ctx)

async def edit_persona_cb(update, ctx):
    await update.callback_query.answer()
    await update.callback_query.edit_message_text(
        "Send your AI persona prompt.\nExample:\n_You are Raj, a friendly sales assistant for TechDeals. Be enthusiastic and help buyers find the best deals._",
        parse_mode='Markdown'
    )
    return WAIT_AI_PERSONA

async def recv_persona(update, ctx):
    db.update_seller_field(SELLER_ID, 'ai_persona', update.message.text.strip())
    await update.message.reply_text("✅ AI persona updated!", reply_markup=main_menu_kb())
    return ConversationHandler.END


# ─── PRODUCTS ────────────────────────────────

async def menu_products(update, ctx):
    query = update.callback_query
    await query.answer()
    products = db.get_products(SELLER_ID)
    kb = []
    for p in products:
        kb.append([InlineKeyboardButton(f"📦 {p['name']}", callback_data=f"product:{p['product_id']}")])
    kb.append([InlineKeyboardButton("➕ Add Product", callback_data="add_product")])
    kb.append([InlineKeyboardButton("◀️ Back", callback_data="menu_back")])
    await query.edit_message_text("📦 *Your Products*", parse_mode='Markdown',
                                   reply_markup=InlineKeyboardMarkup(kb))

async def view_product(update, ctx):
    query = update.callback_query
    await query.answer()
    product_id = int(query.data.split(":")[1])
    product = db.get_product(product_id)
    plans = db.get_plans(product_id)

    plan_text = ""
    for pl in plans:
        stock = db.get_stock_count(pl['plan_id']) if product['delivery_type'] == 'credentials' else "N/A"
        stock_str = f" | Stock: {stock}" if product['delivery_type'] == 'credentials' else ""
        plan_text += f"• {pl['label']}: ₹{pl['price_inr']} / ${pl['price_usdt']}{stock_str}\n"

    kb = [
        [InlineKeyboardButton("➕ Add Plan", callback_data=f"add_plan:{product_id}")],
    ]
    if product['delivery_type'] == 'credentials':
        kb.append([InlineKeyboardButton("📥 Add Stock", callback_data=f"add_stock:{product_id}")])
    kb.append([InlineKeyboardButton("🗑 Delete Product", callback_data=f"del_product:{product_id}")])
    kb.append([InlineKeyboardButton("◀️ Back", callback_data="menu_products")])

    await query.edit_message_text(
        f"📦 *{product['name']}*\n"
        f"Type: {product['delivery_type']}\n"
        f"Description: {product['description'] or 'None'}\n\n"
        f"*Plans:*\n{plan_text or 'No plans yet'}",
        parse_mode='Markdown', reply_markup=InlineKeyboardMarkup(kb)
    )

async def del_product_cb(update, ctx):
    query = update.callback_query
    await query.answer()
    product_id = int(query.data.split(":")[1])
    db.delete_product(product_id)
    await query.edit_message_text("🗑 Product deleted.", reply_markup=InlineKeyboardMarkup([[InlineKeyboardButton("◀️ Back", callback_data="menu_products")]]))

# Add product flow
async def add_product_start(update, ctx):
    await update.callback_query.answer()
    await update.callback_query.edit_message_text("Send the product name (e.g. Netflix):")
    return WAIT_PRODUCT_NAME

async def recv_product_name(update, ctx):
    temp[SELLER_ID] = {'name': update.message.text.strip()}
    await update.message.reply_text("Send a short description (or skip with /skip):")
    return WAIT_PRODUCT_DESC

async def recv_product_desc(update, ctx):
    temp[SELLER_ID]['desc'] = update.message.text.strip() if update.message.text != '/skip' else ''
    await update.message.reply_text(
        "What type of delivery?",
        reply_markup=InlineKeyboardMarkup([
            [InlineKeyboardButton("🔑 Credentials (email+pass)", callback_data="dtype_credentials")],
            [InlineKeyboardButton("📩 Invite (buyer gives email)", callback_data="dtype_invite")],
            [InlineKeyboardButton("📦 Manual (you send it)", callback_data="dtype_manual")]
        ])
    )
    return WAIT_DELIVERY_TYPE

async def recv_delivery_type(update, ctx):
    await update.callback_query.answer()
    dtype = update.callback_query.data.split("_")[1]
    t = temp[SELLER_ID]
    pid = db.add_product(SELLER_ID, t['name'], t['desc'], dtype)
    temp[SELLER_ID]['product_id'] = pid
    await update.callback_query.edit_message_text(
        f"✅ Product *{t['name']}* created!\n\nNow add your first plan.\nSend the plan label (e.g. '1 Month'):",
        parse_mode='Markdown'
    )
    return WAIT_PLAN_LABEL

async def recv_plan_label(update, ctx):
    temp[SELLER_ID]['plan_label'] = update.message.text.strip()
    await update.message.reply_text("Send the price in INR (₹):")
    return WAIT_PLAN_PRICE_INR

async def recv_plan_price_inr(update, ctx):
    try:
        temp[SELLER_ID]['plan_inr'] = int(update.message.text.strip())
        await update.message.reply_text("Send the price in USDT (e.g. 1.20):")
        return WAIT_PLAN_PRICE_USDT
    except ValueError:
        await update.message.reply_text("❌ Enter a valid number.")
        return WAIT_PLAN_PRICE_INR

async def recv_plan_price_usdt(update, ctx):
    try:
        t = temp[SELLER_ID]
        usdt = float(update.message.text.strip())
        db.add_plan(t['product_id'], t['plan_label'], t['plan_inr'], usdt)
        await update.message.reply_text(
            f"✅ Plan *{t['plan_label']}* added!\n\nAdd another plan?",
            parse_mode='Markdown',
            reply_markup=InlineKeyboardMarkup([
                [InlineKeyboardButton("➕ Add Another Plan", callback_data=f"add_plan:{t['product_id']}")],
                [InlineKeyboardButton("✅ Done", callback_data="menu_products")]
            ])
        )
        return ConversationHandler.END
    except ValueError:
        await update.message.reply_text("❌ Enter a valid number.")
        return WAIT_PLAN_PRICE_USDT

# Add plan to existing product
async def add_plan_start(update, ctx):
    await update.callback_query.answer()
    product_id = int(update.callback_query.data.split(":")[1])
    temp[SELLER_ID] = {'product_id': product_id}
    await update.callback_query.edit_message_text("Send the plan label (e.g. '3 Months'):")
    return WAIT_PLAN_LABEL

# Add stock
async def add_stock_start(update, ctx):
    await update.callback_query.answer()
    product_id = int(update.callback_query.data.split(":")[1])
    plans = db.get_plans(product_id)
    if not plans:
        await update.callback_query.edit_message_text("No plans found. Add a plan first.")
        return ConversationHandler.END
    kb = [[InlineKeyboardButton(f"{pl['label']}", callback_data=f"stockplan:{pl['plan_id']}")] for pl in plans]
    await update.callback_query.edit_message_text("Select plan to add stock for:", reply_markup=InlineKeyboardMarkup(kb))
    return WAIT_STOCK_BULK

async def select_stock_plan(update, ctx):
    await update.callback_query.answer()
    plan_id = int(update.callback_query.data.split(":")[1])
    temp[SELLER_ID] = {'stock_plan_id': plan_id}
    await update.callback_query.edit_message_text(
        "Send accounts one per line in format:\n`email:password`\n\nYou can paste multiple lines at once.",
        parse_mode='Markdown'
    )
    return WAIT_STOCK_BULK

async def recv_stock_bulk(update, ctx):
    lines = update.message.text.strip().split('\n')
    plan_id = temp[SELLER_ID]['stock_plan_id']
    db.add_stock_bulk(plan_id, lines)
    count = db.get_stock_count(plan_id)
    await update.message.reply_text(
        f"✅ Stock added! Total available: *{count}* accounts.",
        parse_mode='Markdown', reply_markup=main_menu_kb()
    )
    return ConversationHandler.END


# ─── BROADCAST ───────────────────────────────

async def menu_broadcast(update, ctx):
    query = update.callback_query
    await query.answer()
    products = db.get_products(SELLER_ID)
    if not products:
        await query.edit_message_text("No products yet. Add products first.")
        return
    kb = [[InlineKeyboardButton(p['name'], callback_data=f"bcast_product:{p['product_id']}")] for p in products]
    kb.append([InlineKeyboardButton("◀️ Back", callback_data="menu_back")])
    await query.edit_message_text(
        "📢 *Broadcast*\n\nSelect product to broadcast to its buyers:",
        parse_mode='Markdown', reply_markup=InlineKeyboardMarkup(kb)
    )

async def select_broadcast_product(update, ctx):
    await update.callback_query.answer()
    product_id = int(update.callback_query.data.split(":")[1])
    temp[SELLER_ID] = {'bcast_product_id': product_id}
    buyers = db.get_buyers_of_product(SELLER_ID, product_id)
    if not buyers:
        await update.callback_query.edit_message_text("No buyers for this product yet.")
        return ConversationHandler.END
    await update.callback_query.edit_message_text(
        f"Found *{len(buyers)}* buyers.\n\nSend your broadcast message:",
        parse_mode='Markdown'
    )
    return WAIT_BROADCAST_MSG

async def recv_broadcast_msg(update, ctx):
    t = temp[SELLER_ID]
    product_id = t['bcast_product_id']
    message = update.message.text.strip()
    buyers = db.get_buyers_of_product(SELLER_ID, product_id)

    sent = 0
    for buyer_id in buyers:
        try:
            await buyer_bot_instance.send_message(buyer_id, f"📢 *Message from the seller:*\n\n{message}", parse_mode='Markdown')
            sent += 1
            await asyncio.sleep(0.05)  # ~20 msgs/sec, safe rate
        except Exception:
            pass

    db.log_broadcast(SELLER_ID, product_id, message, sent)
    await update.message.reply_text(f"✅ Broadcast sent to *{sent}* buyers.", parse_mode='Markdown', reply_markup=main_menu_kb())
    return ConversationHandler.END


# ─── LIVE RELAY (seller replies to buyer) ────

async def handle_relay_reply(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
    """If seller sends a message that isn't a command, check if it's a relay reply."""
    # Check if replying to a relay message
    if update.message.reply_to_message:
        text = update.message.reply_to_message.text or ""
        if "🗣 Buyer" in text:
            # Extract buyer_id from the message
            import re
            match = re.search(r'ID: (\d+)', text)
            if match:
                buyer_id = int(match.group(1))
                try:
                    await buyer_bot_instance.send_message(
                        buyer_id,
                        f"👤 *Seller:* {update.message.text}",
                        parse_mode='Markdown'
                    )
                except Exception:
                    pass
                return
    # Check if manual delivery reply
    if update.message.reply_to_message:
        text = update.message.reply_to_message.text or ""
        if "Manual Delivery Required" in text:
            import re
            match = re.search(r'Order #(\d+)', text)
            if match:
                order_id = int(match.group(1))
                success = await dlv.forward_manual_delivery(order_id, update.message, buyer_bot_instance)
                if success:
                    await update.message.reply_text(f"✅ Delivered to buyer. Order #{order_id} marked complete.")
                return


# ─── NAVIGATION ──────────────────────────────

async def menu_back(update, ctx):
    query = update.callback_query
    await query.answer()
    seller = db.get_seller(SELLER_ID)
    name = seller['business_name'] if seller and seller['business_name'] else "your store"
    await query.edit_message_text(
        f"🏪 *{name}* Dashboard\n\nWhat would you like to do?",
        parse_mode='Markdown', reply_markup=main_menu_kb()
    )

async def cancel_conv(update, ctx):
    await update.message.reply_text("Cancelled.", reply_markup=main_menu_kb())
    return ConversationHandler.END


# ─── BUILD APP ───────────────────────────────

def build_dashboard_app(buyer_bot: Bot) -> Application:
    global buyer_bot_instance
    buyer_bot_instance = buyer_bot

    app = Application.builder().token(DASHBOARD_TOKEN).build()

    # Main conv handler
    conv = ConversationHandler(
        entry_points=[
            CallbackQueryHandler(menu_bizname, pattern="^menu_bizname$"),
            CallbackQueryHandler(set_upi_cb, pattern="^set_upi$"),
            CallbackQueryHandler(set_binance_cb, pattern="^set_binance$"),
            CallbackQueryHandler(set_trc20_cb, pattern="^set_trc20$"),
            CallbackQueryHandler(edit_persona_cb, pattern="^edit_persona$"),
            CallbackQueryHandler(add_product_start, pattern="^add_product$"),
            CallbackQueryHandler(add_plan_start, pattern="^add_plan:"),
            CallbackQueryHandler(add_stock_start, pattern="^add_stock:"),
            CallbackQueryHandler(select_broadcast_product, pattern="^bcast_product:"),
        ],
        states={
            WAIT_BUSINESS_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, recv_bizname)],
            WAIT_UPI: [MessageHandler(filters.TEXT & ~filters.COMMAND, recv_upi)],
            WAIT_BINANCE: [MessageHandler(filters.TEXT & ~filters.COMMAND, recv_binance)],
            WAIT_TRC20: [MessageHandler(filters.TEXT & ~filters.COMMAND, recv_trc20)],
            WAIT_AI_PERSONA: [MessageHandler(filters.TEXT & ~filters.COMMAND, recv_persona)],
            WAIT_PRODUCT_NAME: [MessageHandler(filters.TEXT & ~filters.COMMAND, recv_product_name)],
            WAIT_PRODUCT_DESC: [MessageHandler(filters.TEXT & ~filters.COMMAND, recv_product_desc)],
            WAIT_DELIVERY_TYPE: [CallbackQueryHandler(recv_delivery_type, pattern="^dtype_")],
            WAIT_PLAN_LABEL: [MessageHandler(filters.TEXT & ~filters.COMMAND, recv_plan_label)],
            WAIT_PLAN_PRICE_INR: [MessageHandler(filters.TEXT & ~filters.COMMAND, recv_plan_price_inr)],
            WAIT_PLAN_PRICE_USDT: [MessageHandler(filters.TEXT & ~filters.COMMAND, recv_plan_price_usdt)],
            WAIT_STOCK_BULK: [
                CallbackQueryHandler(select_stock_plan, pattern="^stockplan:"),
                MessageHandler(filters.TEXT & ~filters.COMMAND, recv_stock_bulk)
            ],
            WAIT_BROADCAST_MSG: [MessageHandler(filters.TEXT & ~filters.COMMAND, recv_broadcast_msg)],
        },
        fallbacks=[CommandHandler("cancel", cancel_conv)],
        allow_reentry=True
    )

    app.add_handler(CommandHandler("start", start))
    app.add_handler(conv)
    app.add_handler(CallbackQueryHandler(show_stats, pattern="^menu_stats$"))
    app.add_handler(CallbackQueryHandler(show_pending, pattern="^menu_pending$"))
    app.add_handler(CallbackQueryHandler(menu_payments, pattern="^menu_payments$"))
    app.add_handler(CallbackQueryHandler(menu_products, pattern="^menu_products$"))
    app.add_handler(CallbackQueryHandler(view_product, pattern="^product:"))
    app.add_handler(CallbackQueryHandler(del_product_cb, pattern="^del_product:"))
    app.add_handler(CallbackQueryHandler(menu_broadcast, pattern="^menu_broadcast$"))
    app.add_handler(CallbackQueryHandler(menu_ai, pattern="^menu_ai$"))
    app.add_handler(CallbackQueryHandler(toggle_ai, pattern="^toggle_ai$"))
    app.add_handler(CallbackQueryHandler(confirm_payment_cb, pattern="^confirm:"))
    app.add_handler(CallbackQueryHandler(cancel_order_cb, pattern="^cancel_order:"))
    app.add_handler(CallbackQueryHandler(mark_delivered_cb, pattern="^mark_delivered:"))
    app.add_handler(CallbackQueryHandler(menu_back, pattern="^menu_back$"))
    app.add_handler(MessageHandler(filters.ALL & ~filters.COMMAND, handle_relay_reply))

    return app
