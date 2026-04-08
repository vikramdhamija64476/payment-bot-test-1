"""
ai_chat.py — Groq-powered AI sales assistant for buyer bot
"""

import os
import aiohttp
import db

GROQ_API_KEY = os.getenv("GROQ_API_KEY")
GROQ_URL = "https://api.groq.com/openai/v1/chat/completions"
MODEL = "llama3-8b-8192"  # free, fast

# In-memory conversation history per buyer
# { buyer_id: [{"role": "user"/"assistant", "content": "..."}] }
conversations: dict = {}
MAX_HISTORY = 10  # keep last 10 messages to avoid token overflow


def build_system_prompt(seller: dict, products: list, plans_map: dict) -> str:
    """Build the AI persona from seller's settings and product list."""
    business = seller.get('business_name') or 'this store'
    persona = seller.get('ai_persona') or 'You are a helpful and friendly sales assistant.'

    product_lines = []
    for p in products:
        plans = plans_map.get(p['product_id'], [])
        plan_text = ", ".join([f"{pl['label']} ₹{pl['price_inr']}" for pl in plans])
        product_lines.append(f"- {p['name']}: {plan_text}")

    product_list = "\n".join(product_lines) if product_lines else "No products listed yet."

    return f"""{persona}

You are the AI assistant for *{business}*.

Our products:
{product_list}

Your job:
- Answer buyer questions about our products clearly
- Highlight the value and convince buyers to purchase
- Keep responses short, friendly, and to the point (under 100 words)
- If asked about delivery, say it's instant after payment
- If buyer wants to talk to the human seller, tell them to press the "Talk to Seller" button
- Never make up prices or products not listed above
- Do NOT discuss anything unrelated to our products or purchases"""


async def get_ai_reply(buyer_id: int, user_message: str, seller_id: int) -> str:
    """Get AI reply for a buyer message."""
    seller = db.get_seller(seller_id)
    if not seller or not seller.get('ai_enabled'):
        return None

    products = db.get_products(seller_id)
    plans_map = {p['product_id']: db.get_plans(p['product_id']) for p in products}

    system_prompt = build_system_prompt(seller, products, plans_map)

    # Maintain conversation history
    if buyer_id not in conversations:
        conversations[buyer_id] = []

    conversations[buyer_id].append({"role": "user", "content": user_message})

    # Trim history
    if len(conversations[buyer_id]) > MAX_HISTORY:
        conversations[buyer_id] = conversations[buyer_id][-MAX_HISTORY:]

    messages = [{"role": "system", "content": system_prompt}] + conversations[buyer_id]

    try:
        async with aiohttp.ClientSession() as session:
            async with session.post(
                GROQ_URL,
                headers={
                    "Authorization": f"Bearer {GROQ_API_KEY}",
                    "Content-Type": "application/json"
                },
                json={
                    "model": MODEL,
                    "messages": messages,
                    "max_tokens": 200,
                    "temperature": 0.7
                },
                timeout=aiohttp.ClientTimeout(total=15)
            ) as resp:
                if resp.status != 200:
                    return "Sorry, I'm having trouble responding right now. Press *Talk to Seller* to speak with a human."
                data = await resp.json()
                reply = data['choices'][0]['message']['content'].strip()

                # Save assistant reply to history
                conversations[buyer_id].append({"role": "assistant", "content": reply})
                return reply

    except Exception as e:
        print(f"Groq error: {e}")
        return "Sorry, I'm having trouble responding right now. Press *Talk to Seller* to speak with a human."


def clear_history(buyer_id: int):
    """Clear conversation history for a buyer (e.g. after purchase)."""
    conversations.pop(buyer_id, None)


# Live relay state — when buyer presses "Talk to Seller"
# { buyer_id: seller_id }  — active live relay sessions
live_relay: dict = {}

def start_relay(buyer_id: int, seller_id: int):
    live_relay[buyer_id] = seller_id

def end_relay(buyer_id: int):
    live_relay.pop(buyer_id, None)

def is_in_relay(buyer_id: int) -> bool:
    return buyer_id in live_relay

def get_relay_seller(buyer_id: int) -> int | None:
    return live_relay.get(buyer_id)
