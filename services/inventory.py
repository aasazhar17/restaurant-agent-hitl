"""Inventory management service: atomic stock operations, reservations, expiry, waste, quarantine, and ledger."""
import json
import sqlite3
from datetime import datetime, timedelta, timezone
from typing import Optional

from db import get_connection, get_setting, log_audit, utc_now_iso


def record_inventory_tx(
    conn: sqlite3.Connection,
    item_id: Optional[int],
    item_name: str,
    change_qty: int,
    balance_after: int,
    tx_type: str,
    order_id: Optional[int] = None,
    reason: str = "",
    actor: str = "system",
) -> None:
    conn.execute(
        """
        INSERT INTO inventory_transactions
        (item_id, item_name, change_qty, balance_after, tx_type, order_id, reason, actor, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (item_id, item_name, int(change_qty), int(balance_after), tx_type, order_id, reason, actor, utc_now_iso()),
    )


def expire_stale_reservations(conn: Optional[sqlite3.Connection] = None) -> int:
    """Release expired ACTIVE stock reservations back to available_qty."""
    own_conn = conn is None
    if own_conn:
        conn = get_connection()
    try:
        if own_conn:
            conn.execute("BEGIN IMMEDIATE")
        now = utc_now_iso()
        expired = conn.execute(
            "SELECT * FROM stock_reservations WHERE status = 'ACTIVE' AND expires_at <= ?",
            (now,),
        ).fetchall()
        released_count = 0
        for res in expired:
            conn.execute(
                "UPDATE menu SET available_qty = available_qty + ?, updated_at = ? WHERE item_id = ?",
                (res["qty"], now, res["item_id"]),
            )
            bal = conn.execute("SELECT available_qty FROM menu WHERE item_id = ?", (res["item_id"],)).fetchone()
            record_inventory_tx(
                conn,
                res["item_id"],
                res["item_name"],
                res["qty"],
                bal[0] if bal else 0,
                "RESERVATION_EXPIRED",
                order_id=res["order_id"],
                reason="Stock reservation expired before confirmation",
                actor="system",
            )
            conn.execute(
                "UPDATE stock_reservations SET status = 'EXPIRED', updated_at = ? WHERE reservation_id = ?",
                (now, res["reservation_id"]),
            )
            released_count += 1
        if own_conn:
            conn.commit()
        return released_count
    except Exception:
        if own_conn:
            conn.rollback()
        raise
    finally:
        if own_conn:
            conn.close()


def reserve_stock_atomic(
    conn: sqlite3.Connection,
    order_id: int,
    items: list[dict],
    actor: str = "system",
) -> tuple[bool, str]:
    """Atomically reserve stock for an order inside an existing transaction."""
    expire_stale_reservations(conn)
    ttl_min = int(get_setting("stock_reservation_ttl_minutes", 15))
    now_dt = datetime.now(timezone.utc)
    now = now_dt.isoformat()
    expires_at = (now_dt + timedelta(minutes=max(1, ttl_min))).isoformat()

    for it in items:
        name = it["name"]
        qty = int(it["qty"])
        row = conn.execute(
            "SELECT item_id, name, available_qty, is_active, is_quarantined FROM menu WHERE LOWER(name) = LOWER(?)",
            (name,),
        ).fetchone()
        if not row or not row["is_active"]:
            return False, f"Item '{name}' is not on the active menu."
        if row["is_quarantined"]:
            return False, f"Item '{row['name']}' is temporarily quarantined due to a food safety check."

        cur = conn.execute(
            "UPDATE menu SET available_qty = available_qty - ?, updated_at = ? WHERE item_id = ? AND available_qty >= ?",
            (qty, now, row["item_id"], qty),
        )
        if cur.rowcount == 0:
            return False, f"Insufficient stock for '{row['name']}'. Required: {qty}, Available: {row['available_qty']}."

        bal = conn.execute("SELECT available_qty FROM menu WHERE item_id = ?", (row["item_id"],)).fetchone()[0]
        conn.execute(
            """
            INSERT INTO stock_reservations (order_id, item_id, item_name, qty, status, expires_at, created_at, updated_at)
            VALUES (?, ?, ?, ?, 'ACTIVE', ?, ?, ?)
            """,
            (order_id, row["item_id"], row["name"], qty, expires_at, now, now),
        )
        record_inventory_tx(
            conn, row["item_id"], row["name"], -qty, bal, "RESERVE", order_id=order_id, reason="Order reservation", actor=actor
        )
    return True, "Stock reserved."


def consume_reservations_for_order(conn: sqlite3.Connection, order_id: int, actor: str = "manager") -> bool:
    """Convert ACTIVE reservations for an order to CONSUMED (no extra deduction needed)."""
    active = conn.execute(
        "SELECT * FROM stock_reservations WHERE order_id = ? AND status = 'ACTIVE'",
        (order_id,),
    ).fetchall()
    if not active:
        return False
    now = utc_now_iso()
    for res in active:
        conn.execute(
            "UPDATE stock_reservations SET status = 'CONSUMED', updated_at = ? WHERE reservation_id = ?",
            (now, res["reservation_id"]),
        )
        bal = conn.execute("SELECT available_qty FROM menu WHERE item_id = ?", (res["item_id"],)).fetchone()
        record_inventory_tx(
            conn, res["item_id"], res["item_name"], 0, bal[0] if bal else 0, "RESERVATION_CONSUMED",
            order_id=order_id, reason="Reservation converted to approved order", actor=actor,
        )
    return True


def release_reservations_for_order(conn: sqlite3.Connection, order_id: int, reason: str, actor: str = "system") -> int:
    """Release ACTIVE reservations back to available_qty."""
    active = conn.execute(
        "SELECT * FROM stock_reservations WHERE order_id = ? AND status = 'ACTIVE'",
        (order_id,),
    ).fetchall()
    now = utc_now_iso()
    count = 0
    for res in active:
        conn.execute(
            "UPDATE menu SET available_qty = available_qty + ?, updated_at = ? WHERE item_id = ?",
            (res["qty"], now, res["item_id"]),
        )
        bal = conn.execute("SELECT available_qty FROM menu WHERE item_id = ?", (res["item_id"],)).fetchone()
        record_inventory_tx(
            conn, res["item_id"], res["item_name"], res["qty"], bal[0] if bal else 0, "RELEASE",
            order_id=order_id, reason=reason, actor=actor,
        )
        conn.execute(
            "UPDATE stock_reservations SET status = 'RELEASED', updated_at = ? WHERE reservation_id = ?",
            (now, res["reservation_id"]),
        )
        count += 1
    return count


def record_waste_service(item_id: int, qty: int, reason: str, actor: str, actor_role: str, deduct_from_stock: bool = True) -> tuple[bool, str]:
    """Track spoiled, contaminated, or damaged food waste. Large/excessive waste requires MANAGER/ADMIN approval (prevents food theft)."""
    if isinstance(qty, bool) or not isinstance(qty, int) or qty <= 0:
        return False, "Waste quantity must be a positive integer."
    role_upper = (actor_role or "").upper()
    max_per_entry = int(get_setting("max_staff_waste_qty_per_entry", 2))
    max_daily = int(get_setting("max_daily_waste_units", 5))

    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM menu WHERE item_id = ?", (item_id,)).fetchone()
        if not row:
            conn.rollback()
            return False, "Menu item not found."

        today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        daily_wasted = int(
            conn.execute(
                "SELECT COALESCE(SUM(ABS(change_qty)), 0) FROM inventory_transactions WHERE tx_type = 'WASTE' AND created_at LIKE ?",
                (f"{today_prefix}%",),
            ).fetchone()[0]
        )

        # Staff/Kitchen cannot write off large waste unilaterally — prevents eating/stealing food and blaming waste!
        if role_upper not in ("ADMIN", "MANAGER") and (qty > max_per_entry or (daily_wasted + qty) > max_daily):
            now = utc_now_iso()
            payload = {"item_id": item_id, "item_name": row["name"], "delta_qty": -qty, "reason": f"WASTE ESCALATION: {reason}"}
            cur = conn.execute(
                """
                INSERT INTO manager_approvals
                (action_type, entity_type, entity_id, risk_level, ai_recommendation, reason, payload_json, status, requested_by, created_at)
                VALUES ('STOCK_ADJUSTMENT', 'menu', ?, 'HIGH', ?, ?, ?, 'PENDING', ?, ?)
                """,
                (
                    item_id,
                    f"Verify physical waste of {qty}x {row['name']} before approving (daily waste so far: {daily_wasted}/{max_daily}).",
                    f"Excessive waste write-off ({qty}x {row['name']}): {reason}",
                    json.dumps(payload),
                    actor,
                    now,
                ),
            )
            log_audit(actor, "WASTE_ESCALATED_FOR_APPROVAL", "menu", item_id, {"qty": qty, "reason": reason, "approval_id": cur.lastrowid}, role_upper, conn=conn)
            conn.commit()
            return False, f"Waste write-off of {qty}x {row['name']} exceeds staff limit ({max_per_entry}/entry, {max_daily}/day). Escalated to manager approval (#{cur.lastrowid})."

        new_bal = row["available_qty"]
        if deduct_from_stock:
            cur = conn.execute(
                "UPDATE menu SET available_qty = available_qty - ?, updated_at = ? WHERE item_id = ? AND available_qty >= ?",
                (qty, utc_now_iso(), item_id, qty),
            )
            if cur.rowcount == 0:
                conn.rollback()
                return False, f"Insufficient stock to write off {qty} units of {row['name']} (available: {row['available_qty']})."
            new_bal = row["available_qty"] - qty
        record_inventory_tx(
            conn, item_id, row["name"], -qty if deduct_from_stock else 0, new_bal, "WASTE", reason=reason, actor=actor
        )
        log_audit(actor, "WASTE_RECORDED", "menu", item_id, {"item_name": row["name"], "qty": qty, "reason": reason, "deducted": deduct_from_stock}, role_upper, conn=conn)
        conn.commit()
        return True, f"Recorded waste of {qty} x {row['name']} ({reason})."
    except Exception as e:
        conn.rollback()
        return False, f"Database error: {e}"
    finally:
        conn.close()


def request_stock_adjustment_service(item_id: int, delta_qty: int, reason: str, requested_by: str, role: str) -> tuple[bool, dict, str]:
    """Create a pending manager approval for manual stock adjustment."""
    if not isinstance(delta_qty, int) or delta_qty == 0:
        return False, {}, "Adjustment quantity must be a non-zero integer."
    conn = get_connection()
    try:
        row = conn.execute("SELECT * FROM menu WHERE item_id = ?", (item_id,)).fetchone()
        if not row:
            return False, {}, "Menu item not found."
        if row["available_qty"] + delta_qty < 0:
            return False, {}, f"Adjustment would make stock negative ({row['available_qty']} + {delta_qty})."
        now = utc_now_iso()
        risk = "HIGH" if abs(delta_qty) >= 10 or delta_qty < 0 else "MEDIUM"
        payload = {"item_id": item_id, "item_name": row["name"], "delta_qty": delta_qty, "reason": reason}
        cur = conn.execute(
            """
            INSERT INTO manager_approvals
            (action_type, entity_type, entity_id, risk_level, ai_recommendation, reason, payload_json, status, requested_by, created_at)
            VALUES ('STOCK_ADJUSTMENT', 'menu', ?, ?, ?, ?, ?, 'PENDING', ?, ?)
            """,
            (item_id, risk, f"Adjust {row['name']} by {delta_qty:+d} after verifying physical count.", reason, json.dumps(payload), requested_by, now),
        )
        approval_id = cur.lastrowid
        log_audit(requested_by, "STOCK_ADJUSTMENT_REQUESTED", "manager_approvals", approval_id, payload, role, conn=conn)
        conn.commit()
        return True, {"approval_id": approval_id, **payload}, f"Stock adjustment queued for manager approval (#{approval_id})."
    finally:
        conn.close()


def apply_stock_adjustment_direct(conn: sqlite3.Connection, item_id: int, delta_qty: int, reason: str, actor: str) -> tuple[bool, str]:
    row = conn.execute("SELECT * FROM menu WHERE item_id = ?", (item_id,)).fetchone()
    if not row:
        return False, "Menu item not found."
    new_qty = row["available_qty"] + int(delta_qty)
    if new_qty < 0:
        return False, f"Cannot reduce stock below 0 (current: {row['available_qty']}, delta: {delta_qty})."
    conn.execute("UPDATE menu SET available_qty = ?, updated_at = ? WHERE item_id = ?", (new_qty, utc_now_iso(), item_id))
    record_inventory_tx(conn, item_id, row["name"], delta_qty, new_qty, "ADJUSTMENT", reason=reason, actor=actor)
    return True, f"Stock for {row['name']} adjusted by {delta_qty:+d} (new balance: {new_qty})."


def set_item_quarantine_service(item_id: int, quarantined: bool, reason: str, actor: str, actor_role: str) -> tuple[bool, str]:
    """Stop or resume serving an item due to food safety checks."""
    conn = get_connection()
    try:
        row = conn.execute("SELECT * FROM menu WHERE item_id = ?", (item_id,)).fetchone()
        if not row:
            return False, "Menu item not found."
        conn.execute(
            "UPDATE menu SET is_quarantined = ?, updated_at = ? WHERE item_id = ?",
            (1 if quarantined else 0, utc_now_iso(), item_id),
        )
        record_inventory_tx(
            conn, item_id, row["name"], 0, row["available_qty"],
            "QUARANTINE" if quarantined else "UNQUARANTINE", reason=reason, actor=actor,
        )
        log_audit(actor, "ITEM_QUARANTINED" if quarantined else "ITEM_UNQUARANTINED", "menu", item_id, {"item_name": row["name"], "reason": reason}, actor_role, conn=conn)
        conn.commit()
        state = "quarantined (stopped serving)" if quarantined else "released back to active service"
        return True, f"{row['name']} has been {state}."
    finally:
        conn.close()


def get_low_stock_items() -> list[dict]:
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT item_id, name, category, available_qty, reorder_level, is_quarantined FROM menu WHERE is_active = 1 AND (available_qty <= reorder_level OR is_quarantined = 1) ORDER BY available_qty ASC"
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_inventory_transactions(limit: int = 100) -> list[dict]:
    conn = get_connection()
    try:
        rows = conn.execute(
            "SELECT * FROM inventory_transactions ORDER BY tx_id DESC LIMIT ?",
            (min(max(limit, 1), 500),),
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_ingredients_db() -> list[dict]:
    conn = get_connection()
    try:
        rows = conn.execute("SELECT * FROM ingredients ORDER BY name").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def update_ingredient_availability(ingredient_id: int, is_available: bool, reason: str, actor: str, actor_role: str) -> tuple[bool, str]:
    conn = get_connection()
    try:
        row = conn.execute("SELECT * FROM ingredients WHERE ingredient_id = ?", (ingredient_id,)).fetchone()
        if not row:
            return False, "Ingredient not found."
        conn.execute(
            "UPDATE ingredients SET is_available = ?, unavailable_reason = ?, updated_at = ? WHERE ingredient_id = ?",
            (1 if is_available else 0, "" if is_available else reason, utc_now_iso(), ingredient_id),
        )
        log_audit(actor, "INGREDIENT_STATUS_CHANGED", "ingredients", ingredient_id, {"name": row["name"], "is_available": is_available, "reason": reason}, actor_role, conn=conn)
        conn.commit()
        return True, f"Ingredient '{row['name']}' marked {'available' if is_available else 'unavailable'}."
    finally:
        conn.close()
