"""Order management service: full 12-state lifecycle, price snapshots, KDS, tables, atomic concurrency protection."""
import json
from typing import Optional

from db import (
    _aggregate_item_quantities,
    ensure_customer_and_session,
    get_connection,
    get_order_by_id,
    get_setting,
    log_audit,
    utc_now_iso,
)
from services.inventory import (
    consume_reservations_for_order,
    expire_stale_reservations,
    record_inventory_tx,
    release_reservations_for_order,
    reserve_stock_atomic,
)

# Full enterprise order state machine + backward-compatible APPROVED / DELIVERED aliases
ALL_ORDER_STATUSES = {
    "DRAFT",
    "PENDING_CONFIRMATION",
    "PENDING_APPROVAL",
    "CONFIRMED",
    "ACCEPTED",
    "PREPARING",
    "READY",
    "SERVED",
    "COMPLETED",
    "CANCEL_REQUESTED",
    "CANCELLED",
    "REJECTED",
    # Backward-compatible status alias used by legacy tests
    "APPROVED",
    "DELIVERED",
}

ALLOWED_ORDER_TRANSITIONS = {
    "DRAFT": {"PENDING_CONFIRMATION", "PENDING_APPROVAL", "CANCELLED"},
    "PENDING_CONFIRMATION": {"PENDING_APPROVAL", "CONFIRMED", "CANCELLED"},
    "PENDING_APPROVAL": {"APPROVED", "CONFIRMED", "REJECTED", "CANCELLED", "CANCEL_REQUESTED"},
    "APPROVED": {"ACCEPTED", "PREPARING", "READY", "SERVED", "DELIVERED", "CANCEL_REQUESTED", "CANCELLED", "PENDING_APPROVAL"},
    "CONFIRMED": {"ACCEPTED", "PREPARING", "CANCEL_REQUESTED", "CANCELLED", "PENDING_APPROVAL"},
    "ACCEPTED": {"PREPARING", "CANCEL_REQUESTED", "CANCELLED"},
    "PREPARING": {"READY", "CANCEL_REQUESTED"},
    "READY": {"SERVED", "DELIVERED", "COMPLETED", "CANCEL_REQUESTED"},
    "SERVED": {"COMPLETED"},
    "DELIVERED": {"COMPLETED"},
    "CANCEL_REQUESTED": {"CANCELLED", "PREPARING", "ACCEPTED", "APPROVED", "CONFIRMED", "READY"},
    "COMPLETED": set(),
    "CANCELLED": set(),
    "REJECTED": {"PENDING_APPROVAL"},
}

PRE_PREP_STATUSES = {"DRAFT", "PENDING_CONFIRMATION", "PENDING_APPROVAL", "REJECTED"}
POST_PREP_STATUSES = {"PREPARING", "READY", "SERVED", "DELIVERED", "COMPLETED"}
ORDER_TYPES = {"DINE_IN", "TAKEAWAY", "DELIVERY"}


def _compute_order_financials(conn, aggregated_items: list[dict], discount_amount: float = 0.0):
    """Build price/cost snapshot rows and compute subtotal, tax, discount, final_total."""
    tax_rate = float(get_setting("tax_rate_percent", 5.0))
    subtotal = 0.0
    snapshot_rows = []
    for item in aggregated_items:
        menu_row = conn.execute(
            "SELECT item_id, name, price, cost_price, available_qty, is_active, is_quarantined, reorder_level FROM menu WHERE LOWER(name) = LOWER(?)",
            (item["name"],),
        ).fetchone()
        if not menu_row or not menu_row["is_active"]:
            return None, None, f"Item '{item['name']}' is not on the active menu."
        if menu_row["is_quarantined"]:
            return None, None, f"Item '{menu_row['name']}' is temporarily stopped for food safety inspection."
        qty = int(item["qty"])
        price = float(menu_row["price"])
        cost = float(menu_row["cost_price"])
        line = round(price * qty, 2)
        subtotal += line
        snapshot_rows.append(
            {
                "item_id": menu_row["item_id"],
                "name": menu_row["name"],
                "qty": qty,
                "unit_price": price,
                "unit_cost": cost,
                "line_total": line,
                "available_qty": menu_row["available_qty"],
                "reorder_level": menu_row["reorder_level"],
            }
        )
    subtotal = round(subtotal, 2)
    disc = round(max(0.0, min(float(discount_amount or 0.0), subtotal)), 2)
    taxable = max(0.0, subtotal - disc)
    tax_amount = round(taxable * tax_rate / 100.0, 2)
    final_total = round(taxable + tax_amount, 2)
    return snapshot_rows, {
        "subtotal": subtotal,
        "discount_amount": disc,
        "tax_amount": tax_amount,
        "final_total": final_total,
    }, None


def _insert_order_items_snapshot(conn, order_id: int, snapshot_rows: list[dict]) -> None:
    conn.execute("DELETE FROM order_items WHERE order_id = ?", (order_id,))
    for sr in snapshot_rows:
        conn.execute(
            """
            INSERT INTO order_items (order_id, item_id, item_name, qty, unit_price, unit_cost, line_total)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (order_id, sr["item_id"], sr["name"], sr["qty"], sr["unit_price"], sr["unit_cost"], sr["line_total"]),
        )


def _create_approval_record(conn, order_id: int, thread_id: str, final_total: float, risk_level: str, reason: str, recommendation: str, payload: dict) -> int:
    # Avoid duplicate PENDING approval for the exact same order
    existing = conn.execute(
        "SELECT approval_id FROM manager_approvals WHERE entity_type = 'order' AND entity_id = ? AND action_type = 'ORDER_APPROVAL' AND status = 'PENDING'",
        (order_id,),
    ).fetchone()
    if existing:
        conn.execute(
            "UPDATE manager_approvals SET order_amount = ?, risk_level = ?, reason = ?, ai_recommendation = ?, payload_json = ? WHERE approval_id = ?",
            (final_total, risk_level, reason, recommendation, json.dumps(payload), existing["approval_id"]),
        )
        return existing["approval_id"]

    cur = conn.execute(
        """
        INSERT INTO manager_approvals
        (action_type, entity_type, entity_id, thread_id, order_amount, risk_level, ai_recommendation, reason, payload_json, status, requested_by, created_at)
        VALUES ('ORDER_APPROVAL', 'order', ?, ?, ?, ?, ?, ?, ?, 'PENDING', 'ai_agent', ?)
        """,
        (order_id, thread_id, final_total, risk_level, recommendation, reason, json.dumps(payload), utc_now_iso()),
    )
    return cur.lastrowid


def _assess_order_risk(snapshot_rows: list[dict], final_total: float) -> tuple[str, str, str]:
    hv = float(get_setting("high_value_order_threshold", 1500.0))
    reasons = []
    risk = "LOW"
    if final_total >= hv:
        risk = "HIGH"
        reasons.append(f"High-value order (₹{final_total:g} >= ₹{hv:g})")
    for sr in snapshot_rows:
        remaining_after = sr["available_qty"] - sr["qty"]
        if remaining_after <= sr["reorder_level"]:
            if risk == "LOW":
                risk = "MEDIUM"
            reasons.append(f"Low stock after order for {sr['name']} ({remaining_after} left)")
    reason_text = "; ".join(reasons) if reasons else "Standard order awaiting manager confirmation"
    recommendation = (
        "VERIFY stock & customer identity before approving."
        if risk in ("HIGH", "MEDIUM")
        else "Inventory sufficient. Safe to approve."
    )
    return risk, reason_text, recommendation


def create_order_service(
    thread_id: str,
    items_list: list[dict],
    order_type: str = "TAKEAWAY",
    table_number: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    initial_status: str = "PENDING_APPROVAL",
    reserve_stock: bool = False,
    actor: str = "customer",
    actor_role: str = "CUSTOMER",
) -> tuple[bool, dict, str]:
    """Create a validated order atomically with snapshots, tax, optional table assignment, and idempotency."""
    otype = (order_type or "TAKEAWAY").strip().upper()
    if otype not in ORDER_TYPES:
        return False, {}, f"Invalid order type '{order_type}'. Use DINE_IN, TAKEAWAY, or DELIVERY."

    aggregated, err = _aggregate_item_quantities(items_list)
    if err:
        return False, {}, err

    if otype == "DINE_IN" and table_number is not None:
        table_number = table_number.strip().upper()

    cust_ctx = ensure_customer_and_session(thread_id)
    customer_id = cust_ctx["customer"]["customer_id"]

    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        expire_stale_reservations(conn)

        # Idempotency check (prevents duplicate order submission)
        if idempotency_key:
            dup = conn.execute("SELECT * FROM orders WHERE idempotency_key = ?", (idempotency_key,)).fetchone()
            if dup:
                conn.rollback()
                return True, get_order_by_id(dup["order_id"]), "Duplicate submission prevented; returning existing order."

        snapshot_rows, fin, fin_err = _compute_order_financials(conn, aggregated)
        if fin_err:
            conn.rollback()
            return False, {}, fin_err

        # Verify stock feasibility even when reserve_stock=False
        for sr in snapshot_rows:
            if sr["available_qty"] < sr["qty"]:
                conn.rollback()
                return False, {}, f"Insufficient stock for '{sr['name']}'. Required: {sr['qty']}, Available: {sr['available_qty']}."

        # Dine-in table check/assignment
        if otype == "DINE_IN" and table_number:
            trow = conn.execute("SELECT * FROM tables WHERE UPPER(table_number) = UPPER(?)", (table_number,)).fetchone()
            if not trow:
                conn.rollback()
                return False, {}, f"Table '{table_number}' does not exist."
            if trow["status"] == "OCCUPIED" and trow["current_order_id"]:
                existing_ord = conn.execute("SELECT customer_thread_id FROM orders WHERE order_id = ?", (trow["current_order_id"],)).fetchone()
                if existing_ord and existing_ord["customer_thread_id"] != thread_id:
                    conn.rollback()
                    return False, {}, f"Table {trow['table_number']} is currently occupied by another party."
            table_number = trow["table_number"]

        canonical_items = [{"name": sr["name"], "qty": sr["qty"]} for sr in snapshot_rows]
        now = utc_now_iso()
        cur = conn.execute(
            """
            INSERT INTO orders
            (customer_thread_id, customer_id, items, status, order_type, table_number,
             subtotal, tax_amount, discount_amount, final_total, payment_status, idempotency_key,
             created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'UNPAID', ?, ?, ?)
            """,
            (
                thread_id,
                customer_id,
                json.dumps(canonical_items),
                initial_status,
                otype,
                table_number,
                fin["subtotal"],
                fin["tax_amount"],
                fin["discount_amount"],
                fin["final_total"],
                idempotency_key,
                now,
                now,
            ),
        )
        order_id = cur.lastrowid
        _insert_order_items_snapshot(conn, order_id, snapshot_rows)

        if reserve_stock:
            r_ok, r_msg = reserve_stock_atomic(conn, order_id, canonical_items, actor=actor)
            if not r_ok:
                conn.rollback()
                return False, {}, r_msg

        if otype == "DINE_IN" and table_number:
            conn.execute(
                "UPDATE tables SET status = 'OCCUPIED', current_order_id = ?, updated_at = ? WHERE table_number = ?",
                (order_id, now, table_number),
            )
            conn.execute(
                "UPDATE sessions SET assigned_table = ?, last_order_id = ?, updated_at = ? WHERE thread_id = ?",
                (table_number, order_id, now, thread_id),
            )
        else:
            conn.execute(
                "UPDATE sessions SET last_order_id = ?, updated_at = ? WHERE thread_id = ?",
                (order_id, now, thread_id),
            )

        risk, reason, rec = _assess_order_risk(snapshot_rows, fin["final_total"])
        if initial_status == "PENDING_APPROVAL":
            _create_approval_record(
                conn, order_id, thread_id, fin["final_total"], risk, reason, rec,
                {"items": canonical_items, "order_type": otype, "table_number": table_number, "subtotal": fin["subtotal"], "tax_amount": fin["tax_amount"], "final_total": fin["final_total"]},
            )

        log_audit(
            actor,
            "ORDER_CREATED",
            "order",
            order_id,
            {"thread_id": thread_id, "order_type": otype, "table_number": table_number, "items": canonical_items, "final_total": fin["final_total"], "reserved": reserve_stock},
            actor_role,
            conn=conn,
        )
        conn.commit()
        return True, get_order_by_id(order_id), "Order created."
    except Exception as e:
        conn.rollback()
        return False, {}, f"Database error creating order: {e}"
    finally:
        conn.close()


def approve_order_service(order_id: int, note: str = "", actor: str = "manager", actor_role: str = "MANAGER") -> tuple[bool, str]:
    """Approve a PENDING_APPROVAL order, atomically deduct stock (or consume reservation), and log decision."""
    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        expire_stale_reservations(conn)

        row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if not row:
            conn.rollback()
            return False, "Order not found."
        old_status = row["status"]
        if old_status == "APPROVED":
            conn.rollback()
            return True, "Order is already approved."
        if old_status != "PENDING_APPROVAL":
            conn.rollback()
            return False, f"Cannot approve an order that is {old_status}. Only PENDING_APPROVAL orders can be approved."

        items = json.loads(row["items"])
        aggregated, v_err = _aggregate_item_quantities(items)
        if v_err:
            conn.rollback()
            return False, v_err

        # If stock was already reserved during creation, consume reservations instead of double-deducting
        consumed = consume_reservations_for_order(conn, order_id, actor=actor)
        now = utc_now_iso()
        if not consumed:
            for item in aggregated:
                mrow = conn.execute(
                    "SELECT item_id, name, available_qty, is_active, is_quarantined FROM menu WHERE LOWER(name) = LOWER(?)",
                    (item["name"],),
                ).fetchone()
                if not mrow or not mrow["is_active"]:
                    conn.rollback()
                    return False, f"Item '{item['name']}' is not on the menu or is inactive."
                if mrow["is_quarantined"]:
                    conn.rollback()
                    return False, f"Item '{mrow['name']}' is quarantined for food safety check and cannot be approved."
                cur = conn.execute(
                    "UPDATE menu SET available_qty = available_qty - ?, updated_at = ? WHERE item_id = ? AND available_qty >= ?",
                    (item["qty"], now, mrow["item_id"], item["qty"]),
                )
                if cur.rowcount == 0:
                    conn.rollback()
                    return False, f"Insufficient stock for '{mrow['name']}'. Required: {item['qty']}, Available: {mrow['available_qty']}."
                new_bal = conn.execute("SELECT available_qty FROM menu WHERE item_id = ?", (mrow["item_id"],)).fetchone()[0]
                record_inventory_tx(
                    conn, mrow["item_id"], mrow["name"], -item["qty"], new_bal, "DEDUCT",
                    order_id=order_id, reason="Order approved", actor=actor,
                )

        conn.execute(
            "UPDATE orders SET status = 'APPROVED', manager_note = ?, updated_at = ? WHERE order_id = ?",
            (note or "", now, order_id),
        )
        conn.execute(
            "UPDATE manager_approvals SET status = 'APPROVED', decided_by = ?, remarks = ?, decided_at = ? WHERE entity_type = 'order' AND entity_id = ? AND action_type = 'ORDER_APPROVAL' AND status = 'PENDING'",
            (actor, note or "", now, order_id),
        )
        log_audit(actor, "ORDER_APPROVED", "order", order_id, {"note": note or ""}, actor_role, conn=conn)
        conn.commit()
        return True, "Order approved and stock deducted successfully."
    except Exception as e:
        conn.rollback()
        return False, f"Database error during approval: {e}"
    finally:
        conn.close()


def partial_approve_order_service(
    order_id: int,
    approved_item_names: list[str],
    note: str = "",
    actor: str = "manager",
    actor_role: str = "MANAGER",
) -> tuple[bool, str]:
    """Approve only selected items, recompute snapshots/totals, deduct only approved stock, release/skip rejected items."""
    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        expire_stale_reservations(conn)

        row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if not row:
            conn.rollback()
            return False, "Order not found."
        if row["status"] == "APPROVED":
            conn.rollback()
            return True, "Order is already approved."
        if row["status"] != "PENDING_APPROVAL":
            conn.rollback()
            return False, f"Cannot partially approve an order that is {row['status']}. Only PENDING_APPROVAL orders can be approved."

        items = json.loads(row["items"])
        normalized = {str(n).strip().lower() for n in approved_item_names}
        approved_items = [it for it in items if it["name"].strip().lower() in normalized]
        rejected_items = [it for it in items if it["name"].strip().lower() not in normalized]
        if not approved_items:
            conn.rollback()
            return False, "Cannot partially approve with 0 items. Please reject the order instead."

        aggregated, v_err = _aggregate_item_quantities(approved_items)
        if v_err:
            conn.rollback()
            return False, v_err

        # Release any existing reservations first so we cleanly deduct only approved items
        release_reservations_for_order(conn, order_id, reason="Recalculated for partial approval", actor=actor)

        snapshot_rows, fin, fin_err = _compute_order_financials(conn, aggregated)
        if fin_err:
            conn.rollback()
            return False, fin_err

        now = utc_now_iso()
        for sr in snapshot_rows:
            cur = conn.execute(
                "UPDATE menu SET available_qty = available_qty - ?, updated_at = ? WHERE item_id = ? AND available_qty >= ?",
                (sr["qty"], now, sr["item_id"], sr["qty"]),
            )
            if cur.rowcount == 0:
                conn.rollback()
                return False, f"Insufficient stock for '{sr['name']}'. Required: {sr['qty']}, Available: {sr['available_qty']}."
            new_bal = conn.execute("SELECT available_qty FROM menu WHERE item_id = ?", (sr["item_id"],)).fetchone()[0]
            record_inventory_tx(
                conn, sr["item_id"], sr["name"], -sr["qty"], new_bal, "DEDUCT",
                order_id=order_id, reason="Partial order approved", actor=actor,
            )

        rejected_str = ", ".join(f"{it['name']} (x{it['qty']})" for it in rejected_items)
        note_clean = (note or "").strip()
        if rejected_items:
            prefix = f"{note_clean} " if note_clean else ""
            full_note = f"{prefix}[Partially Approved. Rejected items: {rejected_str}]"
        else:
            full_note = note_clean

        conn.execute(
            """
            UPDATE orders
            SET items = ?, status = 'APPROVED', subtotal = ?, tax_amount = ?, discount_amount = ?, final_total = ?,
                manager_note = ?, updated_at = ?
            WHERE order_id = ?
            """,
            (json.dumps(approved_items), fin["subtotal"], fin["tax_amount"], fin["discount_amount"], fin["final_total"], full_note, now, order_id),
        )
        _insert_order_items_snapshot(conn, order_id, snapshot_rows)
        conn.execute(
            "UPDATE manager_approvals SET status = 'APPROVED', decided_by = ?, remarks = ?, decided_at = ? WHERE entity_type = 'order' AND entity_id = ? AND action_type = 'ORDER_APPROVAL' AND status = 'PENDING'",
            (actor, full_note, now, order_id),
        )
        log_audit(actor, "ORDER_PARTIALLY_APPROVED", "order", order_id, {"approved": approved_items, "rejected": rejected_items, "note": full_note}, actor_role, conn=conn)
        conn.commit()
        return True, f"Order partially approved. Deducted stock only for approved items. Rejected: {rejected_str or 'None'}."
    except Exception as e:
        conn.rollback()
        return False, f"Database error during partial approval: {e}"
    finally:
        conn.close()


def reject_order_service(order_id: int, note: str = "", actor: str = "manager", actor_role: str = "MANAGER") -> tuple[bool, str]:
    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT status, table_number FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if not row:
            conn.rollback()
            return False, "Order not found."
        if row["status"] == "REJECTED":
            conn.rollback()
            return True, "Order is already rejected."
        if row["status"] != "PENDING_APPROVAL":
            conn.rollback()
            return False, f"Cannot reject an order that is {row['status']}. Only PENDING_APPROVAL orders can be rejected."

        release_reservations_for_order(conn, order_id, reason="Order rejected", actor=actor)
        now = utc_now_iso()
        conn.execute(
            "UPDATE orders SET status = 'REJECTED', manager_note = ?, updated_at = ? WHERE order_id = ?",
            (note or "", now, order_id),
        )
        if row["table_number"]:
            conn.execute(
                "UPDATE tables SET status = 'AVAILABLE', current_order_id = NULL, updated_at = ? WHERE current_order_id = ?",
                (now, order_id),
            )
        conn.execute(
            "UPDATE manager_approvals SET status = 'REJECTED', decided_by = ?, remarks = ?, decided_at = ? WHERE entity_type = 'order' AND entity_id = ? AND action_type = 'ORDER_APPROVAL' AND status = 'PENDING'",
            (actor, note or "", now, order_id),
        )
        log_audit(actor, "ORDER_REJECTED", "order", order_id, {"note": note or ""}, actor_role, conn=conn)
        conn.commit()
        return True, "Order rejected successfully."
    except Exception as e:
        conn.rollback()
        return False, f"Database error during rejection: {e}"
    finally:
        conn.close()


def modify_order_service(order_id: int, new_items_list: list[dict], actor: str = "customer", actor_role: str = "CUSTOMER") -> tuple[bool, str]:
    aggregated, v_err = _aggregate_item_quantities(new_items_list)
    if v_err:
        return False, v_err

    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        expire_stale_reservations(conn)

        row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if not row:
            conn.rollback()
            return False, "Order not found."
        old_status = row["status"]
        if old_status in POST_PREP_STATUSES or old_status == "CANCELLED":
            conn.rollback()
            return False, f"Cannot modify an order that is already {old_status}."

        old_items = json.loads(row["items"])
        now = utc_now_iso()

        # Restore previously deducted stock (or active reservation) before checking new items
        released = release_reservations_for_order(conn, order_id, reason="Order modified", actor=actor)
        if old_status in ("APPROVED", "CONFIRMED", "ACCEPTED") and released == 0:
            for item in old_items:
                conn.execute(
                    "UPDATE menu SET available_qty = available_qty + ?, updated_at = ? WHERE LOWER(name) = LOWER(?)",
                    (item["qty"], now, item["name"]),
                )
                mrow = conn.execute("SELECT item_id, name, available_qty FROM menu WHERE LOWER(name) = LOWER(?)", (item["name"],)).fetchone()
                if mrow:
                    record_inventory_tx(
                        conn, mrow["item_id"], mrow["name"], item["qty"], mrow["available_qty"],
                        "RESTORE", order_id=order_id, reason="Order modified before preparation", actor=actor,
                    )

        snapshot_rows, fin, fin_err = _compute_order_financials(conn, aggregated)
        if fin_err:
            conn.rollback()
            return False, fin_err

        for sr in snapshot_rows:
            if sr["available_qty"] < sr["qty"]:
                conn.rollback()
                return False, f"Insufficient stock for '{sr['name']}'. Required: {sr['qty']}, Available: {sr['available_qty']}."

        canonical = [{"name": sr["name"], "qty": sr["qty"]} for sr in snapshot_rows]
        conn.execute(
            """
            UPDATE orders
            SET items = ?, status = 'PENDING_APPROVAL', subtotal = ?, tax_amount = ?, discount_amount = ?, final_total = ?, updated_at = ?
            WHERE order_id = ?
            """,
            (json.dumps(canonical), fin["subtotal"], fin["tax_amount"], fin["discount_amount"], fin["final_total"], now, order_id),
        )
        _insert_order_items_snapshot(conn, order_id, snapshot_rows)

        risk, reason, rec = _assess_order_risk(snapshot_rows, fin["final_total"])
        _create_approval_record(
            conn, order_id, row["customer_thread_id"], fin["final_total"], risk,
            f"Modified order: {reason}", rec,
            {"items": canonical, "previous_items": old_items, "final_total": fin["final_total"]},
        )
        log_audit(actor, "ORDER_MODIFIED", "order", order_id, {"old_items": old_items, "new_items": canonical, "final_total": fin["final_total"]}, actor_role, conn=conn)
        conn.commit()
        return True, "Order modified successfully and reset to PENDING_APPROVAL."
    except Exception as e:
        conn.rollback()
        return False, f"Database error during modification: {e}"
    finally:
        conn.close()


def cancel_order_service(
    order_id: int,
    actor: str = "system",
    actor_role: str = "SYSTEM",
    reason: str = "",
    force_manager: bool = False,
) -> tuple[bool, str]:
    """
    Cancel an order safely:
    - Pre-prep / APPROVED / CONFIRMED / ACCEPTED: releases reservation or restores stock.
    - PREPARING / READY: NEVER blindly restores stock! If non-manager requests, transitions to
      CANCEL_REQUESTED and creates a manager approval. If manager approves, marks CANCELLED and records WASTE.
    - SERVED / DELIVERED / COMPLETED: blocked.
    """
    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if not row:
            conn.rollback()
            return False, "Order not found."

        old_status = row["status"]
        if old_status in ("DELIVERED", "SERVED", "COMPLETED"):
            conn.rollback()
            return False, f"Cannot cancel an order that is already {old_status}."
        if old_status == "CANCELLED":
            conn.rollback()
            return True, "Order is already cancelled."

        now = utc_now_iso()
        is_post_prep = old_status in ("PREPARING", "READY")

        # Post-prep cancellation requires manager authorization
        if is_post_prep and not force_manager and actor_role not in ("MANAGER", "ADMIN"):
            conn.execute(
                "UPDATE orders SET status = 'CANCEL_REQUESTED', manager_note = ?, updated_at = ? WHERE order_id = ?",
                (reason or "Customer requested cancellation after preparation started.", now, order_id),
            )
            conn.execute(
                """
                INSERT INTO manager_approvals
                (action_type, entity_type, entity_id, thread_id, order_amount, risk_level, ai_recommendation, reason, payload_json, status, requested_by, created_at)
                VALUES ('POST_PREP_CANCEL', 'order', ?, ?, ?, 'HIGH', 'Kitchen already started cooking. Do NOT restore stock; record waste if approved.', ?, ?, 'PENDING', ?, ?)
                """,
                (order_id, row["customer_thread_id"], row["final_total"], reason or "Post-prep cancellation request", json.dumps({"previous_status": old_status, "reason": reason}), actor, now),
            )
            log_audit(actor, "CANCEL_REQUESTED", "order", order_id, {"previous_status": old_status, "reason": reason}, actor_role, conn=conn)
            conn.commit()
            return True, f"Order #{order_id} is already {old_status}. Cancellation request escalated to manager for approval (status: CANCEL_REQUESTED)."

        # Inventory handling:
        items = json.loads(row["items"])
        released = release_reservations_for_order(conn, order_id, reason=reason or "Order cancelled", actor=actor)
        if old_status in ("PREPARING", "READY", "CANCEL_REQUESTED"):
            # Do NOT restore cooked/prepared food to sellable inventory -> log as WASTE
            for item in items:
                mrow = conn.execute("SELECT item_id, name, available_qty FROM menu WHERE LOWER(name) = LOWER(?)", (item["name"],)).fetchone()
                if mrow:
                    record_inventory_tx(
                        conn, mrow["item_id"], mrow["name"], 0, mrow["available_qty"],
                        "WASTE", order_id=order_id, reason=f"Post-prep cancellation waste ({reason or 'no reason'})", actor=actor,
                    )
        elif old_status in ("APPROVED", "CONFIRMED", "ACCEPTED") and released == 0:
            for item in items:
                conn.execute(
                    "UPDATE menu SET available_qty = available_qty + ?, updated_at = ? WHERE LOWER(name) = LOWER(?)",
                    (item["qty"], now, item["name"]),
                )
                mrow = conn.execute("SELECT item_id, name, available_qty FROM menu WHERE LOWER(name) = LOWER(?)", (item["name"],)).fetchone()
                if mrow:
                    record_inventory_tx(
                        conn, mrow["item_id"], mrow["name"], item["qty"], mrow["available_qty"],
                        "RESTORE", order_id=order_id, reason=reason or "Pre-prep cancellation", actor=actor,
                    )

        conn.execute(
            "UPDATE orders SET status = 'CANCELLED', manager_note = COALESCE(NULLIF(?, ''), manager_note), updated_at = ? WHERE order_id = ?",
            (reason, now, order_id),
        )
        if row["table_number"]:
            conn.execute(
                "UPDATE tables SET status = 'AVAILABLE', current_order_id = NULL, updated_at = ? WHERE current_order_id = ?",
                (now, order_id),
            )
        conn.execute(
            "UPDATE manager_approvals SET status = 'APPROVED', decided_by = ?, remarks = ?, decided_at = ? WHERE entity_type = 'order' AND entity_id = ? AND action_type IN ('POST_PREP_CANCEL', 'ORDER_APPROVAL') AND status = 'PENDING'",
            (actor, reason or "Cancelled", now, order_id),
        )
        log_audit(actor, "ORDER_CANCELLED", "order", order_id, {"previous_status": old_status, "reason": reason, "post_prep_waste": old_status in ("PREPARING", "READY", "CANCEL_REQUESTED")}, actor_role, conn=conn)
        conn.commit()
        return True, "Order cancelled successfully."
    except Exception as e:
        conn.rollback()
        return False, f"Database error during cancellation: {e}"
    finally:
        conn.close()


def transition_order_status_service(
    order_id: int,
    new_status: str,
    actor: str = "kitchen",
    actor_role: str = "KITCHEN",
    note: str = "",
) -> tuple[bool, str]:
    """Enforce strict finite-state-machine transitions and update timestamps + table release."""
    target = (new_status or "").strip().upper()
    if target not in ALL_ORDER_STATUSES:
        return False, f"Invalid status '{new_status}'."

    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if not row:
            conn.rollback()
            return False, "Order not found."
        current = row["status"]
        allowed = ALLOWED_ORDER_TRANSITIONS.get(current, set())
        if target not in allowed:
            conn.rollback()
            return False, f"Invalid status transition: {current} -> {target}."

        now = utc_now_iso()
        ts_col = {
            "ACCEPTED": "accepted_at",
            "PREPARING": "preparing_at",
            "READY": "ready_at",
            "SERVED": "served_at",
            "DELIVERED": "served_at",
            "COMPLETED": "completed_at",
        }.get(target)

        if ts_col:
            conn.execute(
                f"UPDATE orders SET status = ?, {ts_col} = ?, manager_note = COALESCE(NULLIF(?, ''), manager_note), updated_at = ? WHERE order_id = ?",
                (target, now, note, now, order_id),
            )
        else:
            conn.execute(
                "UPDATE orders SET status = ?, manager_note = COALESCE(NULLIF(?, ''), manager_note), updated_at = ? WHERE order_id = ?",
                (target, note, now, order_id),
            )

        # Auto-release table when order is completed/cancelled
        if target in ("COMPLETED", "CANCELLED") and row["table_number"]:
            conn.execute(
                "UPDATE tables SET status = 'AVAILABLE', current_order_id = NULL, updated_at = ? WHERE current_order_id = ?",
                (now, order_id),
            )

        log_audit(actor, f"ORDER_STATUS_{target}", "order", order_id, {"from": current, "to": target, "note": note}, actor_role, conn=conn)
        conn.commit()
        return True, f"Order #{order_id} moved from {current} to {target}."
    except Exception as e:
        conn.rollback()
        return False, f"Database error updating status: {e}"
    finally:
        conn.close()


def report_order_delay_service(order_id: int, delay_minutes: int, reason: str, actor: str, actor_role: str) -> tuple[bool, str]:
    if not isinstance(delay_minutes, int) or delay_minutes < 0 or delay_minutes > 240:
        return False, "Delay minutes must be between 0 and 240."
    conn = get_connection()
    try:
        row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if not row:
            return False, "Order not found."
        conn.execute(
            "UPDATE orders SET delay_minutes = ?, delay_reason = ?, updated_at = ? WHERE order_id = ?",
            (delay_minutes, reason, utc_now_iso(), order_id),
        )
        log_audit(actor, "ORDER_DELAY_REPORTED", "order", order_id, {"delay_minutes": delay_minutes, "reason": reason}, actor_role, conn=conn)
        conn.commit()
        return True, f"Reported estimated delay of {delay_minutes} min for Order #{order_id} ({reason})."
    finally:
        conn.close()


def apply_manual_discount_service(order_id: int, discount_amount: float, reason: str, actor: str, actor_role: str) -> tuple[bool, str]:
    """Authorized manager/admin discount respecting per-order % AND daily manager ₹ cap."""
    if discount_amount < 0:
        return False, "Discount cannot be negative."
    role_upper = (actor_role or "MANAGER").upper()
    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        row = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if not row:
            conn.rollback()
            return False, "Order not found."
        subtotal = float(row["subtotal"])
        max_pct = float(get_setting("max_manager_discount_percent", 25.0))
        max_allowed = round(subtotal * max_pct / 100.0, 2)
        if discount_amount > max_allowed:
            conn.rollback()
            return False, f"Discount ₹{discount_amount:g} exceeds manager limit of {max_pct:g}% (max ₹{max_allowed:g})."

        # Daily manager discount cap (prevents giving free food all day!)
        if role_upper != "ADMIN":
            from datetime import datetime, timezone
            today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
            used_today = float(
                conn.execute(
                    "SELECT COALESCE(SUM(discount_amount), 0) FROM orders WHERE updated_at LIKE ?",
                    (f"{today_prefix}%",),
                ).fetchone()[0]
            )
            daily_cap = float(get_setting("max_manager_daily_discount_total", 500.0))
            if used_today + discount_amount > daily_cap:
                conn.rollback()
                log_audit(actor, "DISCOUNT_CAP_BLOCKED", "order", order_id, {"used_today": used_today, "requested": discount_amount, "cap": daily_cap}, role_upper)
                return False, f"Daily manager discount cap exceeded (₹{used_today:g} / ₹{daily_cap:g}). Ask ADMIN (owner)."

        tax_rate = float(get_setting("tax_rate_percent", 5.0))
        taxable = max(0.0, subtotal - discount_amount)
        new_tax = round(taxable * tax_rate / 100.0, 2)
        new_total = round(taxable + new_tax, 2)
        conn.execute(
            "UPDATE orders SET discount_amount = ?, tax_amount = ?, final_total = ?, updated_at = ? WHERE order_id = ?",
            (round(discount_amount, 2), new_tax, new_total, utc_now_iso(), order_id),
        )
        log_audit(actor, "MANUAL_DISCOUNT_APPLIED", "order", order_id, {"discount_amount": discount_amount, "reason": reason, "new_final_total": new_total}, actor_role, conn=conn)
        conn.commit()
        return True, f"Discount of ₹{discount_amount:g} applied to Order #{order_id}. New final total: ₹{new_total:g} (incl. tax)."
    finally:
        conn.close()


# ------------------ TABLE MANAGEMENT ------------------

def list_tables_db() -> list[dict]:
    conn = get_connection()
    try:
        rows = conn.execute("SELECT * FROM tables ORDER BY table_number").fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def assign_table_to_order_service(order_id: int, table_number: str, actor: str, actor_role: str) -> tuple[bool, str]:
    tnum = (table_number or "").strip().upper()
    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if not order:
            conn.rollback()
            return False, "Order not found."
        table = conn.execute("SELECT * FROM tables WHERE UPPER(table_number) = UPPER(?)", (tnum,)).fetchone()
        if not table:
            conn.rollback()
            return False, f"Table '{tnum}' does not exist."
        if table["status"] == "OCCUPIED" and table["current_order_id"] and table["current_order_id"] != order_id:
            conn.rollback()
            return False, f"Table {tnum} is already occupied by Order #{table['current_order_id']}."

        now = utc_now_iso()
        # Free old table if switching
        if order["table_number"] and order["table_number"] != table["table_number"]:
            conn.execute(
                "UPDATE tables SET status = 'AVAILABLE', current_order_id = NULL, updated_at = ? WHERE current_order_id = ?",
                (now, order_id),
            )
        conn.execute(
            "UPDATE tables SET status = 'OCCUPIED', current_order_id = ?, updated_at = ? WHERE table_number = ?",
            (order_id, now, table["table_number"]),
        )
        conn.execute(
            "UPDATE orders SET order_type = 'DINE_IN', table_number = ?, updated_at = ? WHERE order_id = ?",
            (table["table_number"], now, order_id),
        )
        conn.execute(
            "UPDATE sessions SET assigned_table = ?, updated_at = ? WHERE thread_id = ?",
            (table["table_number"], now, order["customer_thread_id"]),
        )
        log_audit(actor, "TABLE_ASSIGNED", "table", table["table_number"], {"order_id": order_id}, actor_role, conn=conn)
        conn.commit()
        return True, f"Table {table['table_number']} assigned to Order #{order_id}."
    finally:
        conn.close()


def release_table_service(table_number: str, actor: str, actor_role: str) -> tuple[bool, str]:
    tnum = (table_number or "").strip().upper()
    conn = get_connection()
    try:
        table = conn.execute("SELECT * FROM tables WHERE UPPER(table_number) = UPPER(?)", (tnum,)).fetchone()
        if not table:
            return False, f"Table '{tnum}' does not exist."
        conn.execute(
            "UPDATE tables SET status = 'AVAILABLE', current_order_id = NULL, reserved_for = '', updated_at = ? WHERE table_number = ?",
            (utc_now_iso(), table["table_number"]),
        )
        log_audit(actor, "TABLE_RELEASED", "table", table["table_number"], {}, actor_role, conn=conn)
        conn.commit()
        return True, f"Table {table['table_number']} is now AVAILABLE."
    finally:
        conn.close()


def create_reservation_service(table_number: str, customer_name: str, party_size: int, reserved_for_time: str, phone: str = "", actor: str = "staff", actor_role: str = "STAFF") -> tuple[bool, dict, str]:
    tnum = (table_number or "").strip().upper()
    conn = get_connection()
    try:
        table = conn.execute("SELECT * FROM tables WHERE UPPER(table_number) = UPPER(?)", (tnum,)).fetchone()
        if not table:
            return False, {}, f"Table '{tnum}' does not exist."
        if party_size > table["capacity"]:
            return False, {}, f"Table {tnum} seats up to {table['capacity']} guests (requested: {party_size})."
        now = utc_now_iso()
        cur = conn.execute(
            """
            INSERT INTO reservations (table_number, customer_name, customer_phone, party_size, reserved_for_time, status, created_at)
            VALUES (?, ?, ?, ?, ?, 'CONFIRMED', ?)
            """,
            (table["table_number"], customer_name, phone, party_size, reserved_for_time, now),
        )
        conn.execute(
            "UPDATE tables SET status = CASE WHEN status = 'AVAILABLE' THEN 'RESERVED' ELSE status END, reserved_for = ?, updated_at = ? WHERE table_number = ?",
            (f"{customer_name} ({reserved_for_time})", now, table["table_number"]),
        )
        res_id = cur.lastrowid
        log_audit(actor, "TABLE_RESERVED", "reservation", res_id, {"table_number": table["table_number"], "customer_name": customer_name, "party_size": party_size}, actor_role, conn=conn)
        conn.commit()
        return True, {"reservation_id": res_id, "table_number": table["table_number"]}, f"Reserved {table['table_number']} for {customer_name}."
    finally:
        conn.close()
