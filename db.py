"""Database layer for AAS Restaurant: SQLite schema, idempotent migrations, seed data, audit logs, and core helpers."""
import difflib
import json
import os
import re
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Optional

import config
from security import hash_password

# Kept as module attribute for backward compatibility
BASE_DIR = Path(__file__).resolve().parent
DB_PATH = config.DB_PATH


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def get_connection(db_path: Optional[str] = None) -> sqlite3.Connection:
    """Return a SQLite connection configured for WAL mode, foreign keys, and row dicts."""
    path = db_path or DB_PATH
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = sqlite3.connect(path, timeout=30, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    try:
        conn.execute("PRAGMA journal_mode = WAL")
    except sqlite3.OperationalError:
        pass
    return conn


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    rows = conn.execute(f"PRAGMA table_info({table_name})").fetchall()
    return {r[1] for r in rows}


def _add_column_if_missing(conn: sqlite3.Connection, table: str, column: str, definition: str) -> None:
    if column not in _table_columns(conn, table):
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")


def init_db(db_path: Optional[str] = None) -> None:
    """Initialize database schema, run idempotent migrations, and seed default records."""
    path = db_path or DB_PATH
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    conn = get_connection(path)
    try:
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                name TEXT NOT NULL,
                applied_at TEXT NOT NULL
            )
            """
        )

        # ---- Core Menu & Orders (backward-compatible columns preserved) ----
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS menu (
                item_id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL,
                price REAL NOT NULL,
                available_qty INTEGER NOT NULL DEFAULT 0,
                is_active INTEGER NOT NULL DEFAULT 1,
                description TEXT DEFAULT '',
                cost_price REAL NOT NULL DEFAULT 0,
                reorder_level INTEGER NOT NULL DEFAULT 5,
                prep_time_min INTEGER NOT NULL DEFAULT 15,
                category TEXT NOT NULL DEFAULT 'Main',
                ingredients_json TEXT NOT NULL DEFAULT '[]',
                is_quarantined INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP
            )
            """
        )
        # Upgrade legacy menu table columns if migrating from v1 DB
        for col, defn in [
            ("description", "TEXT DEFAULT ''"),
            ("cost_price", "REAL NOT NULL DEFAULT 0"),
            ("reorder_level", "INTEGER NOT NULL DEFAULT 5"),
            ("prep_time_min", "INTEGER NOT NULL DEFAULT 15"),
            ("category", "TEXT NOT NULL DEFAULT 'Main'"),
            ("ingredients_json", "TEXT NOT NULL DEFAULT '[]'"),
            ("is_quarantined", "INTEGER NOT NULL DEFAULT 0"),
            ("updated_at", "TEXT DEFAULT ''"),
        ]:
            _add_column_if_missing(conn, "menu", col, defn)

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS orders (
                order_id INTEGER PRIMARY KEY AUTOINCREMENT,
                customer_thread_id TEXT NOT NULL,
                items TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'DRAFT',
                manager_note TEXT DEFAULT '',
                created_at TEXT DEFAULT CURRENT_TIMESTAMP,
                updated_at TEXT DEFAULT CURRENT_TIMESTAMP,
                customer_id INTEGER,
                order_type TEXT NOT NULL DEFAULT 'TAKEAWAY',
                table_number TEXT,
                subtotal REAL NOT NULL DEFAULT 0,
                tax_amount REAL NOT NULL DEFAULT 0,
                discount_amount REAL NOT NULL DEFAULT 0,
                final_total REAL NOT NULL DEFAULT 0,
                payment_status TEXT NOT NULL DEFAULT 'UNPAID',
                idempotency_key TEXT,
                delay_minutes INTEGER NOT NULL DEFAULT 0,
                delay_reason TEXT DEFAULT '',
                accepted_at TEXT,
                preparing_at TEXT,
                ready_at TEXT,
                served_at TEXT,
                completed_at TEXT
            )
            """
        )
        for col, defn in [
            ("customer_id", "INTEGER"),
            ("order_type", "TEXT NOT NULL DEFAULT 'TAKEAWAY'"),
            ("table_number", "TEXT"),
            ("subtotal", "REAL NOT NULL DEFAULT 0"),
            ("tax_amount", "REAL NOT NULL DEFAULT 0"),
            ("discount_amount", "REAL NOT NULL DEFAULT 0"),
            ("final_total", "REAL NOT NULL DEFAULT 0"),
            ("payment_status", "TEXT NOT NULL DEFAULT 'UNPAID'"),
            ("idempotency_key", "TEXT"),
            ("delay_minutes", "INTEGER NOT NULL DEFAULT 0"),
            ("delay_reason", "TEXT DEFAULT ''"),
            ("accepted_at", "TEXT"),
            ("preparing_at", "TEXT"),
            ("ready_at", "TEXT"),
            ("served_at", "TEXT"),
            ("completed_at", "TEXT"),
        ]:
            _add_column_if_missing(conn, "orders", col, defn)

        # ---- Customers, Sessions & Conversations ----
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS customers (
                customer_id INTEGER PRIMARY KEY AUTOINCREMENT,
                external_ref TEXT UNIQUE NOT NULL,
                name TEXT DEFAULT 'Guest',
                phone TEXT DEFAULT '',
                email TEXT DEFAULT '',
                notes TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS sessions (
                thread_id TEXT PRIMARY KEY,
                customer_id INTEGER NOT NULL,
                assigned_table TEXT,
                last_order_id INTEGER,
                last_intent TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (customer_id) REFERENCES customers(customer_id)
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS conversations (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                thread_id TEXT NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL,
                intent TEXT,
                metadata_json TEXT DEFAULT '{}',
                created_at TEXT NOT NULL
            )
            """
        )

        # ---- Normalized Order Items (Price & Cost Snapshots) ----
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS order_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL,
                item_id INTEGER,
                item_name TEXT NOT NULL,
                qty INTEGER NOT NULL CHECK (qty > 0),
                unit_price REAL NOT NULL DEFAULT 0,
                unit_cost REAL NOT NULL DEFAULT 0,
                line_total REAL NOT NULL DEFAULT 0,
                is_quarantined INTEGER NOT NULL DEFAULT 0,
                FOREIGN KEY (order_id) REFERENCES orders(order_id) ON DELETE CASCADE
            )
            """
        )

        # ---- Ingredients, Inventory Transactions & Reservations ----
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS ingredients (
                ingredient_id INTEGER PRIMARY KEY AUTOINCREMENT,
                name TEXT UNIQUE NOT NULL,
                unit TEXT NOT NULL DEFAULT 'units',
                qty_on_hand REAL NOT NULL DEFAULT 0,
                reorder_level REAL NOT NULL DEFAULT 10,
                is_available INTEGER NOT NULL DEFAULT 1,
                unavailable_reason TEXT DEFAULT '',
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS inventory_transactions (
                tx_id INTEGER PRIMARY KEY AUTOINCREMENT,
                item_id INTEGER,
                item_name TEXT NOT NULL,
                change_qty INTEGER NOT NULL,
                balance_after INTEGER NOT NULL,
                tx_type TEXT NOT NULL,
                order_id INTEGER,
                reason TEXT DEFAULT '',
                actor TEXT NOT NULL DEFAULT 'system',
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS stock_reservations (
                reservation_id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL,
                item_id INTEGER NOT NULL,
                item_name TEXT NOT NULL,
                qty INTEGER NOT NULL CHECK (qty > 0),
                status TEXT NOT NULL DEFAULT 'ACTIVE',
                expires_at TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (order_id) REFERENCES orders(order_id) ON DELETE CASCADE
            )
            """
        )

        # ---- Tables & Reservations ----
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tables (
                table_id INTEGER PRIMARY KEY AUTOINCREMENT,
                table_number TEXT UNIQUE NOT NULL,
                capacity INTEGER NOT NULL CHECK (capacity > 0),
                status TEXT NOT NULL DEFAULT 'AVAILABLE',
                current_order_id INTEGER,
                reserved_for TEXT DEFAULT '',
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS reservations (
                reservation_id INTEGER PRIMARY KEY AUTOINCREMENT,
                table_number TEXT NOT NULL,
                customer_name TEXT NOT NULL,
                customer_phone TEXT DEFAULT '',
                party_size INTEGER NOT NULL CHECK (party_size > 0),
                reserved_for_time TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'CONFIRMED',
                created_at TEXT NOT NULL
            )
            """
        )

        # ---- Payments & Refunds ----
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS payments (
                payment_id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER NOT NULL,
                thread_id TEXT NOT NULL,
                amount REAL NOT NULL CHECK (amount >= 0),
                currency TEXT NOT NULL DEFAULT 'INR',
                method TEXT NOT NULL DEFAULT 'SANDBOX_CARD',
                provider TEXT NOT NULL DEFAULT 'SANDBOX',
                transaction_ref TEXT UNIQUE NOT NULL,
                idempotency_key TEXT UNIQUE,
                status TEXT NOT NULL DEFAULT 'PAYMENT_PENDING',
                is_sandbox INTEGER NOT NULL DEFAULT 1,
                failure_reason TEXT DEFAULT '',
                metadata_json TEXT DEFAULT '{}',
                upi_uri TEXT DEFAULT '',
                utr_ref TEXT DEFAULT '',
                gateway_order_id TEXT DEFAULT '',
                gateway_payment_id TEXT DEFAULT '',
                expires_at TEXT DEFAULT '',
                verified_by TEXT DEFAULT '',
                verified_at TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (order_id) REFERENCES orders(order_id)
            )
            """
        )
        for col, defn in [
            ("upi_uri", "TEXT DEFAULT ''"),
            ("utr_ref", "TEXT DEFAULT ''"),
            ("gateway_order_id", "TEXT DEFAULT ''"),
            ("gateway_payment_id", "TEXT DEFAULT ''"),
            ("expires_at", "TEXT DEFAULT ''"),
            ("verified_by", "TEXT DEFAULT ''"),
            ("verified_at", "TEXT DEFAULT ''"),
        ]:
            _add_column_if_missing(conn, "payments", col, defn)

        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS payment_webhooks (
                webhook_id INTEGER PRIMARY KEY AUTOINCREMENT,
                provider TEXT NOT NULL,
                event_id TEXT UNIQUE NOT NULL,
                event_type TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                signature_valid INTEGER NOT NULL DEFAULT 0,
                processed_status TEXT NOT NULL DEFAULT 'RECEIVED',
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS refunds (
                refund_id INTEGER PRIMARY KEY AUTOINCREMENT,
                payment_id INTEGER,
                order_id INTEGER NOT NULL,
                complaint_id INTEGER,
                thread_id TEXT NOT NULL,
                amount REAL NOT NULL CHECK (amount > 0),
                reason TEXT NOT NULL,
                status TEXT NOT NULL DEFAULT 'REFUND_PENDING',
                transaction_ref TEXT UNIQUE,
                idempotency_key TEXT UNIQUE,
                is_sandbox INTEGER NOT NULL DEFAULT 1,
                requested_by TEXT NOT NULL DEFAULT 'customer',
                approved_by TEXT,
                failure_reason TEXT DEFAULT '',
                gateway_refund_id TEXT DEFAULT '',
                gateway_status TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                FOREIGN KEY (order_id) REFERENCES orders(order_id)
            )
            """
        )
        for col, defn in [
            ("gateway_refund_id", "TEXT DEFAULT ''"),
            ("gateway_status", "TEXT DEFAULT ''"),
        ]:
            _add_column_if_missing(conn, "refunds", col, defn)

        # ---- Complaints & Food Safety Incidents ----
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS complaints (
                complaint_id INTEGER PRIMARY KEY AUTOINCREMENT,
                order_id INTEGER,
                customer_id INTEGER,
                thread_id TEXT NOT NULL,
                category TEXT NOT NULL,
                severity TEXT NOT NULL DEFAULT 'MEDIUM',
                affected_item TEXT DEFAULT '',
                affected_qty INTEGER NOT NULL DEFAULT 0,
                affected_amount REAL NOT NULL DEFAULT 0,
                description TEXT NOT NULL,
                requested_resolution TEXT DEFAULT '',
                status TEXT NOT NULL DEFAULT 'OPEN',
                assigned_staff TEXT DEFAULT '',
                evidence_note TEXT DEFAULT '',
                manager_decision TEXT DEFAULT '',
                resolution_note TEXT DEFAULT '',
                resolved_by TEXT,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS food_safety_incidents (
                incident_id INTEGER PRIMARY KEY AUTOINCREMENT,
                complaint_id INTEGER,
                order_id INTEGER,
                item_id INTEGER,
                item_name TEXT NOT NULL,
                affected_qty INTEGER NOT NULL DEFAULT 1,
                incident_type TEXT NOT NULL,
                severity TEXT NOT NULL DEFAULT 'CRITICAL',
                batch_quarantined INTEGER NOT NULL DEFAULT 0,
                status TEXT NOT NULL DEFAULT 'OPEN',
                reported_by TEXT NOT NULL DEFAULT 'customer_ai',
                action_taken TEXT DEFAULT '',
                staff_notified TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )

        # ---- Employees, Auth Sessions & Roles ----
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS employees (
                employee_id INTEGER PRIMARY KEY AUTOINCREMENT,
                username TEXT UNIQUE NOT NULL,
                full_name TEXT NOT NULL,
                role TEXT NOT NULL,
                password_hash TEXT NOT NULL,
                is_active INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS staff_sessions (
                session_id INTEGER PRIMARY KEY AUTOINCREMENT,
                employee_id INTEGER NOT NULL,
                token_hash TEXT UNIQUE NOT NULL,
                expires_at TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY (employee_id) REFERENCES employees(employee_id) ON DELETE CASCADE
            )
            """
        )

        # ---- Generic Manager Approval Queue ----
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS manager_approvals (
                approval_id INTEGER PRIMARY KEY AUTOINCREMENT,
                action_type TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                entity_id INTEGER NOT NULL,
                thread_id TEXT DEFAULT '',
                order_amount REAL NOT NULL DEFAULT 0,
                risk_level TEXT NOT NULL DEFAULT 'MEDIUM',
                ai_recommendation TEXT DEFAULT '',
                reason TEXT DEFAULT '',
                payload_json TEXT NOT NULL DEFAULT '{}',
                status TEXT NOT NULL DEFAULT 'PENDING',
                requested_by TEXT NOT NULL DEFAULT 'ai_agent',
                decided_by TEXT,
                remarks TEXT DEFAULT '',
                created_at TEXT NOT NULL,
                decided_at TEXT
            )
            """
        )

        # ---- Audit Logs & System Settings ----
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS audit_logs (
                log_id INTEGER PRIMARY KEY AUTOINCREMENT,
                actor TEXT NOT NULL,
                actor_role TEXT NOT NULL DEFAULT 'SYSTEM',
                action TEXT NOT NULL,
                entity_type TEXT NOT NULL,
                entity_id TEXT DEFAULT '',
                details_json TEXT NOT NULL DEFAULT '{}',
                created_at TEXT NOT NULL
            )
            """
        )
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS system_settings (
                key TEXT PRIMARY KEY,
                value TEXT NOT NULL,
                updated_at TEXT NOT NULL
            )
            """
        )

        # ---- Indexes ----
        conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_thread ON orders(customer_thread_id, created_at DESC)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_orders_status ON orders(status)")
        conn.execute("CREATE UNIQUE INDEX IF NOT EXISTS idx_orders_idem ON orders(idempotency_key) WHERE idempotency_key IS NOT NULL")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_order_items_order ON order_items(order_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_inv_tx_item ON inventory_transactions(item_id, created_at DESC)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_res_order ON stock_reservations(order_id, status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_payments_order ON payments(order_id, status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_refunds_order ON refunds(order_id, status)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_complaints_thread ON complaints(thread_id, created_at DESC)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_approvals_status ON manager_approvals(status, created_at DESC)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_audit_created ON audit_logs(created_at DESC)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_conv_thread ON conversations(thread_id, id)")

        # ---- Seed Data (Idempotent) ----
        now = utc_now_iso()
        sample_items = [
            (
                "Margherita Pizza", 299, 10, 1,
                "Classic cheese pizza with fresh tomato sauce and basil.",
                110, 4, 18, "Pizza", ["Pizza Dough", "Mozzarella Cheese", "Tomato Sauce", "Basil"],
            ),
            (
                "Pepperoni Pizza", 399, 8, 1,
                "Crispy crust topped with pepperoni slices and mozzarella.",
                155, 4, 20, "Pizza", ["Pizza Dough", "Mozzarella Cheese", "Pepperoni", "Tomato Sauce"],
            ),
            (
                "Veg Burger", 149, 15, 1,
                "Crispy vegetable patty with lettuce, tomato, and house mayo.",
                58, 5, 12, "Burger", ["Burger Bun", "Veg Patty", "Lettuce", "Tomato", "Mayo"],
            ),
            (
                "Chicken Burger", 199, 12, 1,
                "Juicy spiced chicken patty with cheese and crisp lettuce.",
                82, 5, 15, "Burger", ["Burger Bun", "Chicken Patty", "Cheese Slice", "Lettuce"],
            ),
            (
                "French Fries", 99, 20, 1,
                "Golden salted potato fries served crisp and hot.",
                32, 6, 8, "Sides", ["Potatoes", "Cooking Oil", "Salt"],
            ),
            (
                "Coca-Cola", 60, 30, 1,
                "Chilled 300ml sparkling Coca-Cola.",
                24, 8, 2, "Beverage", ["Coca-Cola Bottle"],
            ),
            (
                "Mango Shake", 120, 5, 1,
                "Thick Alphonso mango milkshake.",
                48, 3, 6, "Beverage", ["Mango Pulp", "Milk", "Sugar"],
            ),
        ]
        for name, price, qty, active, desc, cost, reorder, prep_min, cat, ings in sample_items:
            conn.execute(
                """
                INSERT OR IGNORE INTO menu
                (name, price, available_qty, is_active, description, cost_price, reorder_level, prep_time_min, category, ingredients_json, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (name, price, qty, active, desc, cost, reorder, prep_min, cat, json.dumps(ings), now),
            )
            # Backfill metadata for legacy rows migrated from v1
            conn.execute(
                """
                UPDATE menu
                SET description = CASE WHEN COALESCE(description, '') = '' THEN ? ELSE description END,
                    cost_price = CASE WHEN cost_price = 0 THEN ? ELSE cost_price END,
                    reorder_level = CASE WHEN reorder_level = 0 THEN ? ELSE reorder_level END,
                    prep_time_min = CASE WHEN prep_time_min = 0 THEN ? ELSE prep_time_min END,
                    category = CASE WHEN COALESCE(category, 'Main') = 'Main' THEN ? ELSE category END,
                    ingredients_json = CASE WHEN COALESCE(ingredients_json, '[]') = '[]' THEN ? ELSE ingredients_json END,
                    updated_at = CASE WHEN COALESCE(updated_at, '') = '' THEN ? ELSE updated_at END
                WHERE name = ?
                """,
                (desc, cost, reorder, prep_min, cat, json.dumps(ings), now, name),
            )

        sample_ingredients = [
            ("Pizza Dough", "bases", 25, 6),
            ("Mozzarella Cheese", "kg", 8, 2),
            ("Tomato Sauce", "liters", 6, 2),
            ("Basil", "bunches", 10, 2),
            ("Pepperoni", "packs", 10, 3),
            ("Burger Bun", "pcs", 40, 10),
            ("Veg Patty", "pcs", 25, 6),
            ("Chicken Patty", "pcs", 20, 6),
            ("Cheese Slice", "pcs", 30, 8),
            ("Lettuce", "heads", 10, 3),
            ("Tomato", "kg", 8, 2),
            ("Mayo", "bottles", 6, 2),
            ("Potatoes", "kg", 18, 5),
            ("Cooking Oil", "liters", 12, 3),
            ("Salt", "packs", 5, 1),
            ("Coca-Cola Bottle", "bottles", 30, 8),
            ("Mango Pulp", "liters", 5, 2),
            ("Milk", "liters", 12, 3),
            ("Sugar", "kg", 8, 2),
        ]
        for ing_name, unit, qty_on_hand, reorder in sample_ingredients:
            conn.execute(
                """
                INSERT OR IGNORE INTO ingredients (name, unit, qty_on_hand, reorder_level, is_available, updated_at)
                VALUES (?, ?, ?, ?, 1, ?)
                """,
                (ing_name, unit, qty_on_hand, reorder, now),
            )

        sample_tables = [
            ("T1", 2),
            ("T2", 2),
            ("T3", 4),
            ("T4", 4),
            ("T5", 4),
            ("T6", 6),
            ("T7", 6),
            ("T8", 8),
        ]
        for tnum, cap in sample_tables:
            conn.execute(
                """
                INSERT OR IGNORE INTO tables (table_number, capacity, status, updated_at)
                VALUES (?, ?, 'AVAILABLE', ?)
                """,
                (tnum, cap, now),
            )

        for key, val in config.DEFAULT_SETTINGS.items():
            conn.execute(
                "INSERT OR IGNORE INTO system_settings (key, value, updated_at) VALUES (?, ?, ?)",
                (key, json.dumps(val), now),
            )

        # Bootstrap staff accounts only when employees table is empty
        emp_count = conn.execute("SELECT COUNT(*) FROM employees").fetchone()[0]
        if emp_count == 0:
            bootstrap_users = [
                (config.BOOTSTRAP_ADMIN_USER, "System Administrator", "ADMIN", config.BOOTSTRAP_ADMIN_PASS),
                (config.BOOTSTRAP_MANAGER_USER, "Restaurant Manager", "MANAGER", config.BOOTSTRAP_MANAGER_PASS),
                (config.BOOTSTRAP_KITCHEN_USER, "Head Chef", "KITCHEN", config.BOOTSTRAP_KITCHEN_PASS),
                (config.BOOTSTRAP_STAFF_USER, "Floor Staff", "STAFF", config.BOOTSTRAP_STAFF_PASS),
            ]
            for uname, fname, role, pwd in bootstrap_users:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO employees (username, full_name, role, password_hash, is_active, created_at, updated_at)
                    VALUES (?, ?, ?, ?, 1, ?, ?)
                    """,
                    (uname, fname, role, hash_password(pwd), now, now),
                )

        # Record migrations v2 & v3
        conn.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, name, applied_at) VALUES (2, 'enterprise_v2_schema', ?)",
            (now,),
        )
        conn.execute(
            "INSERT OR IGNORE INTO schema_migrations (version, name, applied_at) VALUES (3, 'upi_cash_razorpay_payments_v3', ?)",
            (now,),
        )

        # Backfill normalized order_items & totals for any legacy orders missing them
        legacy_orders = conn.execute(
            "SELECT * FROM orders WHERE final_total = 0"
        ).fetchall()
        if legacy_orders:
            price_rows = conn.execute("SELECT item_id, name, price, cost_price FROM menu").fetchall()
            meta_map = {r["name"].lower(): dict(r) for r in price_rows}
            tax_rate = float(config.DEFAULT_SETTINGS["tax_rate_percent"])
            for lo in legacy_orders:
                try:
                    items = json.loads(lo["items"])
                except Exception:
                    continue
                existing_oi = conn.execute(
                    "SELECT COUNT(*) FROM order_items WHERE order_id = ?", (lo["order_id"],)
                ).fetchone()[0]
                subtotal = 0.0
                for it in items:
                    meta = meta_map.get(str(it.get("name", "")).lower())
                    price = float(meta["price"]) if meta else 0.0
                    cost = float(meta["cost_price"]) if meta else 0.0
                    qty = int(it.get("qty", 1))
                    line = round(price * qty, 2)
                    subtotal += line
                    if existing_oi == 0:
                        conn.execute(
                            """
                            INSERT INTO order_items (order_id, item_id, item_name, qty, unit_price, unit_cost, line_total)
                            VALUES (?, ?, ?, ?, ?, ?, ?)
                            """,
                            (lo["order_id"], meta["item_id"] if meta else None, it.get("name", ""), qty, price, cost, line),
                        )
                tax = round(subtotal * tax_rate / 100.0, 2)
                conn.execute(
                    "UPDATE orders SET subtotal = ?, tax_amount = ?, final_total = ? WHERE order_id = ?",
                    (round(subtotal, 2), tax, round(subtotal + tax, 2), lo["order_id"]),
                )

        conn.commit()
    finally:
        conn.close()


def reset_db_db(preserve_staff: bool = False) -> None:
    """Drop all domain tables and re-initialize database to clean seed state."""
    conn = get_connection()
    try:
        conn.execute("PRAGMA foreign_keys = OFF")
        tables_to_drop = [
            "staff_sessions",
            "manager_approvals",
            "audit_logs",
            "food_safety_incidents",
            "complaints",
            "refunds",
            "payment_webhooks",
            "payments",
            "reservations",
            "tables",
            "stock_reservations",
            "inventory_transactions",
            "ingredients",
            "order_items",
            "conversations",
            "sessions",
            "customers",
            "orders",
            "menu",
            "system_settings",
            "schema_migrations",
        ]
        if not preserve_staff:
            tables_to_drop.append("employees")
        for tbl in tables_to_drop:
            conn.execute(f"DROP TABLE IF EXISTS {tbl}")
        conn.execute("PRAGMA foreign_keys = ON")
        conn.commit()
    finally:
        conn.close()
    init_db()


# ------------------ AUDIT & SETTINGS ------------------

def log_audit(
    actor: str,
    action: str,
    entity_type: str,
    entity_id: Any = "",
    details: Optional[dict] = None,
    actor_role: str = "SYSTEM",
    conn: Optional[sqlite3.Connection] = None,
) -> None:
    """Append an immutable audit log entry."""
    own_conn = conn is None
    if own_conn:
        conn = get_connection()
    try:
        conn.execute(
            """
            INSERT INTO audit_logs (actor, actor_role, action, entity_type, entity_id, details_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (
                str(actor),
                str(actor_role),
                str(action),
                str(entity_type),
                str(entity_id),
                json.dumps(details or {}, default=str),
                utc_now_iso(),
            ),
        )
        if own_conn:
            conn.commit()
    finally:
        if own_conn:
            conn.close()


def get_audit_logs_db(limit: int = 100) -> list[dict]:
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT * FROM audit_logs ORDER BY log_id DESC LIMIT ?", (min(max(limit, 1), 500),)
        ).fetchall()
        result = []
        for r in rows:
            d = dict(r)
            try:
                d["details"] = json.loads(d.get("details_json") or "{}")
            except Exception:
                d["details"] = {}
            result.append(d)
        return result
    finally:
        conn.close()


def get_setting(key: str, default: Any = None) -> Any:
    conn = get_connection()
    try:
        row = conn.execute("SELECT value FROM system_settings WHERE key = ?", (key,)).fetchone()
        if not row:
            return config.DEFAULT_SETTINGS.get(key, default)
        return json.loads(row[0])
    except Exception:
        return config.DEFAULT_SETTINGS.get(key, default)
    finally:
        conn.close()


def set_setting(key: str, value: Any, actor: str = "admin", actor_role: str = "ADMIN") -> None:
    conn = get_connection()
    try:
        conn.execute(
            """
            INSERT INTO system_settings (key, value, updated_at) VALUES (?, ?, ?)
            ON CONFLICT(key) DO UPDATE SET value = excluded.value, updated_at = excluded.updated_at
            """,
            (key, json.dumps(value), utc_now_iso()),
        )
        log_audit(actor, "SETTING_UPDATED", "system_settings", key, {"value": value}, actor_role, conn=conn)
        conn.commit()
    finally:
        conn.close()


def get_all_settings() -> dict:
    conn = get_connection()
    try:
        rows = conn.execute("SELECT key, value FROM system_settings").fetchall()
        data = dict(config.DEFAULT_SETTINGS)
        for r in rows:
            try:
                data[r["key"]] = json.loads(r["value"])
            except Exception:
                data[r["key"]] = r["value"]
        return data
    finally:
        conn.close()


# ------------------ CUSTOMERS, SESSIONS & CONVERSATIONS ------------------

def ensure_customer_and_session(thread_id: str, name: Optional[str] = None, phone: Optional[str] = None) -> dict:
    """Create or fetch persistent customer + session record mapped to thread_id."""
    now = utc_now_iso()
    conn = get_connection()
    try:
        sess = conn.execute("SELECT * FROM sessions WHERE thread_id = ?", (thread_id,)).fetchone()
        if sess:
            cust = conn.execute("SELECT * FROM customers WHERE customer_id = ?", (sess["customer_id"],)).fetchone()
            if (name and name != cust["name"]) or (phone and phone != cust["phone"]):
                conn.execute(
                    "UPDATE customers SET name = COALESCE(?, name), phone = COALESCE(?, phone), updated_at = ? WHERE customer_id = ?",
                    (name, phone, now, cust["customer_id"]),
                )
                conn.commit()
                cust = conn.execute("SELECT * FROM customers WHERE customer_id = ?", (sess["customer_id"],)).fetchone()
            return {"customer": dict(cust), "session": dict(sess)}

        cust = conn.execute("SELECT * FROM customers WHERE external_ref = ?", (thread_id,)).fetchone()
        if not cust:
            cur = conn.execute(
                """
                INSERT INTO customers (external_ref, name, phone, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?)
                """,
                (thread_id, name or f"Customer ({thread_id})", phone or "", now, now),
            )
            cust_id = cur.lastrowid
        else:
            cust_id = cust["customer_id"]

        conn.execute(
            """
            INSERT OR IGNORE INTO sessions (thread_id, customer_id, created_at, updated_at)
            VALUES (?, ?, ?, ?)
            """,
            (thread_id, cust_id, now, now),
        )
        conn.commit()
        cust = conn.execute("SELECT * FROM customers WHERE customer_id = ?", (cust_id,)).fetchone()
        sess = conn.execute("SELECT * FROM sessions WHERE thread_id = ?", (thread_id,)).fetchone()
        return {"customer": dict(cust), "session": dict(sess)}
    finally:
        conn.close()


def log_conversation_message(
    thread_id: str,
    role: str,
    content: str,
    intent: Optional[str] = None,
    metadata: Optional[dict] = None,
) -> None:
    conn = get_connection()
    try:
        conn.execute(
            """
            INSERT INTO conversations (thread_id, role, content, intent, metadata_json, created_at)
            VALUES (?, ?, ?, ?, ?, ?)
            """,
            (thread_id, role, content, intent or "", json.dumps(metadata or {}), utc_now_iso()),
        )
        conn.commit()
    finally:
        conn.close()


# ------------------ MENU SELECTION & FUZZY MATCHING ------------------

ALIASES = {
    "coke": "Coca-Cola",
    "cola": "Coca-Cola",
    "cocacola": "Coca-Cola",
    "coca cola": "Coca-Cola",
    "thanda": "Coca-Cola",
    "cold drink": "Coca-Cola",
    "burger": "Veg Burger",
    "veggie burger": "Veg Burger",
    "aloo burger": "Veg Burger",
    "veg burgr": "Veg Burger",
    "chiken burger": "Chicken Burger",
    "chicken burgr": "Chicken Burger",
    "fries": "French Fries",
    "french fry": "French Fries",
    "finger chips": "French Fries",
    "shake": "Mango Shake",
    "mango": "Mango Shake",
    "pizza": "Margherita Pizza",
    "margrita": "Margherita Pizza",
    "margarita": "Margherita Pizza",
    "margareta": "Margherita Pizza",
    "margherita": "Margherita Pizza",
    "peperoni": "Pepperoni Pizza",
    "pepproni": "Pepperoni Pizza",
    "pepperoni": "Pepperoni Pizza",
}


def _normalize(text: str) -> str:
    if not text:
        return ""
    text = text.lower().strip()
    text = re.sub(r"[^a-z0-9]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def _get_menu_items(include_inactive: bool = False) -> list[dict]:
    conn = get_connection()
    try:
        if include_inactive:
            rows = conn.execute("SELECT * FROM menu ORDER BY item_id").fetchall()
        else:
            rows = conn.execute("SELECT * FROM menu WHERE is_active = 1 ORDER BY item_id").fetchall()
        items = []
        for row in rows:
            d = dict(row)
            try:
                d["ingredients"] = json.loads(d.get("ingredients_json") or "[]")
            except Exception:
                d["ingredients"] = []
            items.append(d)
        return items
    finally:
        conn.close()


def get_menu_items_db(include_inactive: bool = False) -> list[dict]:
    """Public helper returning active (or all) menu items with metadata."""
    return _get_menu_items(include_inactive=include_inactive)


def fuzzy_match_menu(query: str, min_ratio: float = 0.62) -> list[dict]:
    """Return matching menu items sorted by relevance (exact, alias, token overlap, SequenceMatcher fuzzy ratio)."""
    norm_q = _normalize(query)
    if not norm_q:
        return []

    items = _get_menu_items(include_inactive=False)
    if not items:
        return []

    # 1. Exact alias or exact name
    alias_target = ALIASES.get(norm_q)
    if alias_target:
        for item in items:
            if item["name"].lower() == alias_target.lower():
                return [item]

    for item in items:
        if _normalize(item["name"]) == norm_q:
            return [item]

    # 2. Combined token + fuzzy ratio scoring
    q_tokens = set(norm_q.split())
    scored = []
    for item in items:
        cand = _normalize(item["name"])
        c_tokens = set(cand.split())
        overlap = len(q_tokens & c_tokens)

        ratio = difflib.SequenceMatcher(None, norm_q, cand).ratio()
        # Best per-token fuzzy match (handles "margrita" inside "margherita pizza")
        best_token_ratio = 0.0
        for qt in q_tokens:
            if len(qt) < 3:
                continue
            for ct in c_tokens:
                tr = difflib.SequenceMatcher(None, qt, ct).ratio()
                if tr > best_token_ratio:
                    best_token_ratio = tr

        score = 0.0
        if overlap > 0:
            score += overlap * 2.0
        if norm_q in cand or cand in norm_q:
            score += 3.0
        if ratio >= min_ratio:
            score += ratio * 3.0
        if best_token_ratio >= 0.72:
            score += best_token_ratio * 2.5

        if score > 0:
            scored.append((score, item))

    scored.sort(key=lambda x: x[0], reverse=True)
    return [item for _, item in scored]


def get_item_by_name(name: str) -> Optional[dict]:
    """Fetch best matching active menu item using alias + fuzzy matching."""
    if not name:
        return None
    matches = fuzzy_match_menu(name)
    return matches[0] if matches else None


def get_item_by_id(item_id: int) -> Optional[dict]:
    conn = get_connection()
    try:
        row = conn.execute("SELECT * FROM menu WHERE item_id = ?", (item_id,)).fetchone()
        if not row:
            return None
        d = dict(row)
        try:
            d["ingredients"] = json.loads(d.get("ingredients_json") or "[]")
        except Exception:
            d["ingredients"] = []
        return d
    finally:
        conn.close()


# ------------------ ORDER FETCH HELPERS (WITH SERVER TOTALS) ------------------

def _hydrate_order(conn: sqlite3.Connection, row: sqlite3.Row) -> dict:
    order = dict(row)
    try:
        order["items"] = json.loads(order["items"])
    except Exception:
        order["items"] = []

    # Attach normalized snapshot items if present
    oi_rows = conn.execute("SELECT * FROM order_items WHERE order_id = ? ORDER BY id", (order["order_id"],)).fetchall()
    order["order_items"] = [dict(r) for r in oi_rows]

    # Compute reliable server-side total (prefer snapshot if recorded)
    if order["order_items"]:
        subtotal = round(sum(float(r["line_total"]) for r in order["order_items"]), 2)
    else:
        price_rows = conn.execute("SELECT name, price FROM menu").fetchall()
        pmap = {r[0].lower(): float(r[1]) for r in price_rows}
        subtotal = round(sum(pmap.get(it["name"].lower(), 0.0) * int(it["qty"]) for it in order["items"]), 2)

    if order.get("subtotal", 0) == 0 and subtotal > 0:
        order["subtotal"] = subtotal
    if order.get("final_total", 0) == 0 and subtotal > 0:
        tax = round(float(order.get("tax_amount") or 0), 2)
        disc = round(float(order.get("discount_amount") or 0), 2)
        order["final_total"] = round(subtotal + tax - disc, 2)

    # Backward-compatible total_price alias (subtotal matches legacy tests; final_total includes tax - discount)
    order["total_price"] = round(subtotal, 2)
    return order


def get_order_by_id(order_id: int) -> Optional[dict]:
    conn = get_connection()
    try:
        row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        return _hydrate_order(conn, row) if row else None
    finally:
        conn.close()


def get_orders_by_thread_db(thread_id: str) -> list[dict]:
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT * FROM orders WHERE customer_thread_id = ? ORDER BY created_at DESC, order_id DESC",
            (thread_id,),
        ).fetchall()
        return [_hydrate_order(conn, r) for r in rows]
    finally:
        conn.close()


def get_all_orders_db() -> list[dict]:
    conn = get_connection()
    try:
        rows = conn.execute("SELECT * FROM orders ORDER BY created_at DESC, order_id DESC").fetchall()
        return [_hydrate_order(conn, r) for r in rows]
    finally:
        conn.close()


# ------------------ LEGACY-COMPATIBLE TRANSACTIONAL ORDER HELPERS ------------------

def _aggregate_item_quantities(items):
    """Validate positive integer quantities and sum duplicates by lowercase item name."""
    if not isinstance(items, list) or not items:
        return None, "Order must contain at least one item."
    aggregated = {}
    for item in items:
        if not isinstance(item, dict) or "name" not in item or "qty" not in item:
            return None, "Each item must have 'name' and 'qty'."
        name = str(item["name"]).strip()
        qty = item["qty"]
        if not name:
            return None, "Item name cannot be empty."
        if isinstance(qty, bool) or not isinstance(qty, int) or qty <= 0:
            return None, f"Invalid quantity for '{name}': must be a positive whole number."
        key = name.lower()
        if key in aggregated:
            aggregated[key]["qty"] += qty
        else:
            aggregated[key] = {"name": name, "qty": qty}
    return list(aggregated.values()), None


def create_order_db(
    thread_id: str,
    items_list: list[dict],
    order_type: str = "TAKEAWAY",
    table_number: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    status: str = "PENDING_APPROVAL",
) -> int:
    """Create an order with normalized order_items snapshots and computed tax/totals."""
    from services.orders import create_order_service

    ok, result, err = create_order_service(
        thread_id=thread_id,
        items_list=items_list,
        order_type=order_type,
        table_number=table_number,
        idempotency_key=idempotency_key,
        initial_status=status,
        reserve_stock=False,
    )
    if not ok:
        raise ValueError(err)
    return int(result["order_id"])


def deduct_stock(item_name: str, qty: int) -> bool:
    conn = get_connection()
    try:
        cur = conn.execute(
            "UPDATE menu SET available_qty = available_qty - ?, updated_at = ? WHERE LOWER(name) = LOWER(?) AND available_qty >= ?",
            (qty, utc_now_iso(), item_name, qty),
        )
        conn.commit()
        return cur.rowcount > 0
    finally:
        conn.close()


def restore_stock(item_name: str, qty: int) -> bool:
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE menu SET available_qty = available_qty + ?, updated_at = ? WHERE LOWER(name) = LOWER(?)",
            (qty, utc_now_iso(), item_name),
        )
        conn.commit()
        return True
    finally:
        conn.close()


def approve_order_and_deduct_stock_db(order_id: int, note: str = "", actor: str = "manager", actor_role: str = "MANAGER"):
    from services.orders import approve_order_service

    return approve_order_service(order_id, note=note, actor=actor, actor_role=actor_role)


def modify_order_in_db(order_id: int, new_items_list: list[dict], actor: str = "customer", actor_role: str = "CUSTOMER"):
    from services.orders import modify_order_service

    return modify_order_service(order_id, new_items_list, actor=actor, actor_role=actor_role)


def deliver_order_db(order_id: int, actor: str = "staff", actor_role: str = "STAFF") -> bool:
    from services.orders import transition_order_status_service

    ok, _ = transition_order_status_service(order_id, "DELIVERED", actor=actor, actor_role=actor_role)
    return ok


def reject_order_db(order_id: int, note: str = "", actor: str = "manager", actor_role: str = "MANAGER"):
    from services.orders import reject_order_service

    return reject_order_service(order_id, note=note, actor=actor, actor_role=actor_role)


def update_order_status_db(order_id: int, new_status: str, note: str = "") -> None:
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE orders SET status = ?, manager_note = ?, updated_at = ? WHERE order_id = ?",
            (new_status, note, utc_now_iso(), order_id),
        )
        conn.commit()
    finally:
        conn.close()


def update_order_items_db(order_id: int, new_items_list: list[dict]) -> None:
    conn = get_connection()
    try:
        conn.execute(
            "UPDATE orders SET items = ?, status = 'PENDING_APPROVAL', updated_at = ? WHERE order_id = ?",
            (json.dumps(new_items_list), utc_now_iso(), order_id),
        )
        conn.commit()
    finally:
        conn.close()


def cancel_order_db(order_id: int, actor: str = "system", actor_role: str = "SYSTEM", reason: str = ""):
    from services.orders import cancel_order_service

    return cancel_order_service(order_id, actor=actor, actor_role=actor_role, reason=reason)


def partial_approve_order_db(
    order_id: int,
    approved_item_names: list[str],
    note: str = "",
    actor: str = "manager",
    actor_role: str = "MANAGER",
):
    from services.orders import partial_approve_order_service

    return partial_approve_order_service(order_id, approved_item_names, note=note, actor=actor, actor_role=actor_role)


if __name__ == "__main__":
    init_db()
    print("Database initialized and migrated successfully!")
