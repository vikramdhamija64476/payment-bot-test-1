import os
import psycopg2
from psycopg2.extras import RealDictCursor
from datetime import datetime
from cryptography.fernet import Fernet

DATABASE_URL = os.getenv("DATABASE_URL")
ENCRYPTION_KEY = os.getenv("ENCRYPTION_KEY")  # generate once with Fernet.generate_key()

fernet = Fernet(ENCRYPTION_KEY.encode()) if ENCRYPTION_KEY else None

def get_conn():
    return psycopg2.connect(DATABASE_URL, cursor_factory=RealDictCursor)

def encrypt(text: str) -> str:
    return fernet.encrypt(text.encode()).decode()

def decrypt(text: str) -> str:
    return fernet.decrypt(text.encode()).decode()

# ─────────────────────────────────────────────
# SETUP — run once on first deploy
# ─────────────────────────────────────────────

def create_tables():
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("""
        -- SELLERS
        CREATE TABLE IF NOT EXISTS pay_sellers (
            seller_id       BIGINT PRIMARY KEY,
            business_name   TEXT,
            upi_id          TEXT,
            binance_id      TEXT,
            trc20_wallet    TEXT,
            ai_persona      TEXT DEFAULT 'You are a helpful sales assistant.',
            ai_enabled      BOOLEAN DEFAULT TRUE,
            created_at      TIMESTAMP DEFAULT NOW()
        );

        -- PRODUCTS
        CREATE TABLE IF NOT EXISTS pay_products (
            product_id      SERIAL PRIMARY KEY,
            seller_id       BIGINT REFERENCES pay_sellers(seller_id),
            name            TEXT NOT NULL,
            description     TEXT,
            delivery_type   TEXT NOT NULL,  -- 'credentials' | 'invite' | 'manual'
            is_active       BOOLEAN DEFAULT TRUE,
            created_at      TIMESTAMP DEFAULT NOW()
        );

        -- PLANS (each product can have multiple)
        CREATE TABLE IF NOT EXISTS pay_plans (
            plan_id         SERIAL PRIMARY KEY,
            product_id      INT REFERENCES pay_products(product_id),
            label           TEXT NOT NULL,   -- e.g. "1 Month"
            price_inr       INT,             -- in rupees
            price_usdt      NUMERIC(10,4),   -- in USDT
            is_active       BOOLEAN DEFAULT TRUE
        );

        -- STOCK (for credentials type)
        CREATE TABLE IF NOT EXISTS pay_stock (
            stock_id        SERIAL PRIMARY KEY,
            plan_id         INT REFERENCES pay_plans(plan_id),
            credential      TEXT NOT NULL,   -- encrypted "email:password"
            is_used         BOOLEAN DEFAULT FALSE,
            used_by_order   INT,
            added_at        TIMESTAMP DEFAULT NOW()
        );

        -- BUYERS
        CREATE TABLE IF NOT EXISTS pay_buyers (
            buyer_id        BIGINT PRIMARY KEY,
            username        TEXT,
            first_seen      TIMESTAMP DEFAULT NOW()
        );

        -- ORDERS
        CREATE TABLE IF NOT EXISTS pay_orders (
            order_id        SERIAL PRIMARY KEY,
            seller_id       BIGINT REFERENCES pay_sellers(seller_id),
            buyer_id        BIGINT REFERENCES pay_buyers(buyer_id),
            plan_id         INT REFERENCES pay_plans(plan_id),
            payment_method  TEXT,            -- 'upi' | 'binance' | 'usdt_auto'
            amount_inr      INT,
            amount_usdt     NUMERIC(10,4),
            usdt_expected   NUMERIC(10,4),   -- exact unique amount for TronGrid matching
            status          TEXT DEFAULT 'pending',  -- 'pending'|'confirmed'|'delivered'|'cancelled'
            buyer_email     TEXT,            -- for invite type
            proof_file_id   TEXT,            -- screenshot file_id
            created_at      TIMESTAMP DEFAULT NOW(),
            confirmed_at    TIMESTAMP,
            delivered_at    TIMESTAMP
        );

        -- BROADCASTS LOG
        CREATE TABLE IF NOT EXISTS pay_broadcasts (
            broadcast_id    SERIAL PRIMARY KEY,
            seller_id       BIGINT,
            product_id      INT,
            message         TEXT,
            sent_count      INT DEFAULT 0,
            sent_at         TIMESTAMP DEFAULT NOW()
        );
    """)
    conn.commit()
    cur.close()
    conn.close()
    print("✅ Tables created.")


# ─────────────────────────────────────────────
# SELLER
# ─────────────────────────────────────────────

def upsert_seller(seller_id: int, business_name: str = None):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO pay_sellers (seller_id, business_name, ai_enabled)
        VALUES (%s, %s, TRUE)
        ON CONFLICT (seller_id) DO UPDATE SET business_name = COALESCE(%s, pay_sellers.business_name)
    """, (seller_id, business_name, business_name))
    conn.commit(); cur.close(); conn.close()

def get_seller(seller_id: int):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT * FROM pay_sellers WHERE seller_id = %s", (seller_id,))
    row = cur.fetchone(); cur.close(); conn.close()
    return row

def update_seller_field(seller_id: int, field: str, value):
    allowed = {'business_name','upi_id','binance_id','trc20_wallet','ai_persona','ai_enabled'}
    if field not in allowed:
        raise ValueError("Invalid field")
    conn = get_conn()
    cur = conn.cursor()
    cur.execute(f"UPDATE pay_sellers SET {field} = %s WHERE seller_id = %s", (value, seller_id))
    conn.commit(); cur.close(); conn.close()


# ─────────────────────────────────────────────
# PRODUCTS & PLANS
# ─────────────────────────────────────────────

def add_product(seller_id: int, name: str, description: str, delivery_type: str) -> int:
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO pay_products (seller_id, name, description, delivery_type)
        VALUES (%s, %s, %s, %s) RETURNING product_id
    """, (seller_id, name, description, delivery_type))
    pid = cur.fetchone()['product_id']
    conn.commit(); cur.close(); conn.close()
    return pid

def get_products(seller_id: int):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT * FROM pay_products WHERE seller_id = %s AND is_active = TRUE ORDER BY created_at", (seller_id,))
    rows = cur.fetchall(); cur.close(); conn.close()
    return rows

def get_product(product_id: int):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT * FROM pay_products WHERE product_id = %s", (product_id,))
    row = cur.fetchone(); cur.close(); conn.close()
    return row

def delete_product(product_id: int):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("UPDATE pay_products SET is_active = FALSE WHERE product_id = %s", (product_id,))
    conn.commit(); cur.close(); conn.close()

def add_plan(product_id: int, label: str, price_inr: int, price_usdt: float) -> int:
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO pay_plans (product_id, label, price_inr, price_usdt)
        VALUES (%s, %s, %s, %s) RETURNING plan_id
    """, (product_id, label, price_inr, price_usdt))
    pid = cur.fetchone()['plan_id']
    conn.commit(); cur.close(); conn.close()
    return pid

def get_plans(product_id: int):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT * FROM pay_plans WHERE product_id = %s AND is_active = TRUE ORDER BY price_inr", (product_id,))
    rows = cur.fetchall(); cur.close(); conn.close()
    return rows

def get_plan(plan_id: int):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT * FROM pay_plans WHERE plan_id = %s", (plan_id,))
    row = cur.fetchone(); cur.close(); conn.close()
    return row

def delete_plan(plan_id: int):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("UPDATE pay_plans SET is_active = FALSE WHERE plan_id = %s", (plan_id,))
    conn.commit(); cur.close(); conn.close()


# ─────────────────────────────────────────────
# STOCK
# ─────────────────────────────────────────────

def add_stock_item(plan_id: int, credential: str):
    """credential = 'email:password' — stored encrypted"""
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO pay_stock (plan_id, credential) VALUES (%s, %s)
    """, (plan_id, encrypt(credential)))
    conn.commit(); cur.close(); conn.close()

def add_stock_bulk(plan_id: int, lines: list):
    """lines = ['email1:pass1', 'email2:pass2', ...]"""
    conn = get_conn()
    cur = conn.cursor()
    for line in lines:
        line = line.strip()
        if line:
            cur.execute("INSERT INTO pay_stock (plan_id, credential) VALUES (%s, %s)",
                        (plan_id, encrypt(line)))
    conn.commit(); cur.close(); conn.close()

def get_stock_count(plan_id: int) -> int:
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT COUNT(*) as c FROM pay_stock WHERE plan_id = %s AND is_used = FALSE", (plan_id,))
    c = cur.fetchone()['c']; cur.close(); conn.close()
    return c

def claim_stock(plan_id: int, order_id: int) -> str | None:
    """Atomically claims one credential. Returns decrypted string or None if out of stock."""
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("""
        UPDATE pay_stock SET is_used = TRUE, used_by_order = %s
        WHERE stock_id = (
            SELECT stock_id FROM pay_stock
            WHERE plan_id = %s AND is_used = FALSE
            ORDER BY stock_id LIMIT 1
            FOR UPDATE SKIP LOCKED
        ) RETURNING credential
    """, (order_id, plan_id))
    row = cur.fetchone()
    conn.commit(); cur.close(); conn.close()
    if row:
        return decrypt(row['credential'])
    return None


# ─────────────────────────────────────────────
# BUYERS
# ─────────────────────────────────────────────

def upsert_buyer(buyer_id: int, username: str = None) -> bool:
    """Returns True if this is a new buyer, False if already existed."""
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT buyer_id FROM pay_buyers WHERE buyer_id = %s", (buyer_id,))
    exists = cur.fetchone()
    cur.execute("""
        INSERT INTO pay_buyers (buyer_id, username)
        VALUES (%s, %s)
        ON CONFLICT (buyer_id) DO UPDATE SET username = COALESCE(%s, pay_buyers.username)
    """, (buyer_id, username, username))
    conn.commit(); cur.close(); conn.close()
    return not exists  # True = new buyer

def set_usdt_expected(order_id: int, amount: float):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("UPDATE pay_orders SET usdt_expected = %s WHERE order_id = %s", (amount, order_id))
    conn.commit(); cur.close(); conn.close()

def get_product_id_from_plan(plan_id: int) -> int:
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT product_id FROM pay_plans WHERE plan_id = %s", (plan_id,))
    row = cur.fetchone(); cur.close(); conn.close()
    return row['product_id'] if row else 0


# ─────────────────────────────────────────────
# ORDERS
# ─────────────────────────────────────────────

def create_order(seller_id, buyer_id, plan_id, payment_method,
                 amount_inr, amount_usdt, usdt_expected=None) -> int:
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO pay_orders
            (seller_id, buyer_id, plan_id, payment_method, amount_inr, amount_usdt, usdt_expected)
        VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING order_id
    """, (seller_id, buyer_id, plan_id, payment_method,
          amount_inr, amount_usdt, usdt_expected))
    oid = cur.fetchone()['order_id']
    conn.commit(); cur.close(); conn.close()
    return oid

def get_order(order_id: int):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("SELECT * FROM pay_orders WHERE order_id = %s", (order_id,))
    row = cur.fetchone(); cur.close(); conn.close()
    return row

def confirm_order(order_id: int):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("""
        UPDATE pay_orders SET status = 'confirmed', confirmed_at = NOW()
        WHERE order_id = %s
    """, (order_id,))
    conn.commit(); cur.close(); conn.close()

def deliver_order(order_id: int):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("""
        UPDATE pay_orders SET status = 'delivered', delivered_at = NOW()
        WHERE order_id = %s
    """, (order_id,))
    conn.commit(); cur.close(); conn.close()

def set_order_proof(order_id: int, file_id: str):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("UPDATE pay_orders SET proof_file_id = %s WHERE order_id = %s", (file_id, order_id))
    conn.commit(); cur.close(); conn.close()

def set_order_buyer_email(order_id: int, email: str):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("UPDATE pay_orders SET buyer_email = %s WHERE order_id = %s", (email, order_id))
    conn.commit(); cur.close(); conn.close()

def get_pending_orders(seller_id: int):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("""
        SELECT o.*, pl.label as plan_label, pr.name as product_name, b.username as buyer_username
        FROM pay_orders o
        JOIN pay_plans pl ON o.plan_id = pl.plan_id
        JOIN pay_products pr ON pl.product_id = pr.product_id
        JOIN pay_buyers b ON o.buyer_id = b.buyer_id
        WHERE o.seller_id = %s AND o.status = 'pending'
        ORDER BY o.created_at DESC
    """, (seller_id,))
    rows = cur.fetchall(); cur.close(); conn.close()
    return rows

def get_all_pending_usdt_orders():
    """For crypto_worker to poll"""
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("""
        SELECT o.*, s.trc20_wallet
        FROM pay_orders o
        JOIN pay_sellers s ON o.seller_id = s.seller_id
        WHERE o.payment_method = 'usdt_auto' AND o.status = 'pending'
        AND o.usdt_expected IS NOT NULL
    """)
    rows = cur.fetchall(); cur.close(); conn.close()
    return rows

def get_seller_stats(seller_id: int):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("""
        SELECT
            COUNT(*) FILTER (WHERE status = 'delivered') as total_orders,
            COUNT(*) FILTER (WHERE status = 'pending') as pending_orders,
            COALESCE(SUM(amount_inr) FILTER (WHERE status = 'delivered'), 0) as total_inr,
            COUNT(*) FILTER (WHERE status = 'delivered' AND DATE(delivered_at) = CURRENT_DATE) as today_orders,
            COALESCE(SUM(amount_inr) FILTER (WHERE status = 'delivered' AND DATE(delivered_at) = CURRENT_DATE), 0) as today_inr
        FROM pay_orders WHERE seller_id = %s
    """, (seller_id,))
    row = cur.fetchone(); cur.close(); conn.close()
    return row


# ─────────────────────────────────────────────
# BROADCAST
# ─────────────────────────────────────────────

def get_buyers_of_product(seller_id: int, product_id: int) -> list:
    """Get all unique buyer_ids who bought any plan of this product"""
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("""
        SELECT DISTINCT o.buyer_id FROM pay_orders o
        JOIN pay_plans pl ON o.plan_id = pl.plan_id
        WHERE pl.product_id = %s AND o.seller_id = %s AND o.status = 'delivered'
    """, (product_id, seller_id))
    rows = cur.fetchall(); cur.close(); conn.close()
    return [r['buyer_id'] for r in rows]

def log_broadcast(seller_id: int, product_id: int, message: str, sent_count: int):
    conn = get_conn()
    cur = conn.cursor()
    cur.execute("""
        INSERT INTO pay_broadcasts (seller_id, product_id, message, sent_count)
        VALUES (%s, %s, %s, %s)
    """, (seller_id, product_id, message, sent_count))
    conn.commit(); cur.close(); conn.close()
