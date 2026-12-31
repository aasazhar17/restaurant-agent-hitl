"""Food safety & customer complaint management service."""
import json
import re
from typing import Optional

from db import get_connection, get_order_by_id, log_audit, utc_now_iso
from services.inventory import record_inventory_tx
from services.payments import request_refund_service

FOOD_SAFETY_KEYWORDS = {
    "HAIR": ["hair", "baal"],
    "FOREIGN_OBJECT": ["insect", "bug", "cockroach", "plastic", "glass", "metal", "stone", "wire", "nail", "fly", "makkhi", "keeda", "foreign object"],
    "UNDERCOOKED": ["undercooked", "raw", "kacha", "kachcha", "uncooked", "blood"],
    "SPOILED": ["spoiled", "rotten", "expired", "stale", "bad smell", "smells bad", "sour", "mold", "mould", "kharab", "baasi", "food poisoning", "vomit", "sick"],
}

SERVICE_COMPLAINT_KEYWORDS = {
    "WRONG_ITEM": ["wrong item", "wrong food", "wrong order", "galat item", "galat order"],
    "MISSING_ITEM": ["missing", "not received", "missing item", "nahi mila", "missing food"],
    "QUALITY": ["cold food", "burnt", "salty", "tasteless", "damaged"],
}


def classify_complaint(text: str) -> tuple[str, str, bool]:
    """Return (category, severity, is_food_safety)."""
    lowered = (text or "").lower()
    for cat, kws in FOOD_SAFETY_KEYWORDS.items():
        if any(re.search(rf"\b{re.escape(k)}\b", lowered) for k in kws):
            return cat, "CRITICAL", True
    for cat, kws in SERVICE_COMPLAINT_KEYWORDS.items():
        if any(k in lowered for k in kws):
            return cat, "HIGH" if cat in ("WRONG_ITEM", "MISSING_ITEM") else "MEDIUM", False
    return "GENERAL", "MEDIUM", False


def create_complaint_service(
    thread_id: str,
    description: str,
    order_id: Optional[int] = None,
    affected_item: str = "",
    affected_qty: int = 0,
    requested_resolution: str = "",
    category: Optional[str] = None,
    quarantine_batch: bool = False,
    actor: str = "customer_ai",
    actor_role: str = "SYSTEM",
) -> tuple[bool, dict, str]:
    """
    Create a complaint ticket (and food_safety_incident if critical).
    Computes exact affected_amount from order item price snapshot (e.g., 1 of 2 Veg Burgers = ₹149, NOT ₹298).
    Never auto-refunds or auto-closes a complaint.
    """
    auto_cat, severity, is_safety = classify_complaint(description)
    final_cat = (category or auto_cat).upper()
    if final_cat in FOOD_SAFETY_KEYWORDS:
        is_safety = True
        severity = "CRITICAL"

    order = get_order_by_id(order_id) if order_id else None
    if order and order.get("customer_thread_id") != thread_id and actor_role not in ("MANAGER", "ADMIN"):
        return False, {}, f"Order #{order_id} does not belong to your session."

    affected_amount = 0.0
    resolved_item_name = affected_item.strip()
    resolved_qty = int(affected_qty or 0)
    matched_item_id = None

    if order:
        # Match affected item against the order's snapshot items
        for oi in order.get("order_items") or []:
            if resolved_item_name and (
                resolved_item_name.lower() in oi["item_name"].lower()
                or oi["item_name"].lower() in resolved_item_name.lower()
            ):
                resolved_item_name = oi["item_name"]
                matched_item_id = oi.get("item_id")
                if resolved_qty <= 0:
                    resolved_qty = 1  # Safe default: escalate single affected unit until verified
                resolved_qty = min(resolved_qty, int(oi["qty"]))
                affected_amount = round(float(oi["unit_price"]) * resolved_qty, 2)
                break
        if affected_amount == 0.0 and not resolved_item_name and order.get("order_items"):
            # If user rejects entire meal explicitly without specifying one item
            if any(p in description.lower() for p in ("entire order", "whole meal", "full order", "all items", "reject everything")):
                resolved_item_name = "ENTIRE_ORDER"
                resolved_qty = sum(int(oi["qty"]) for oi in order["order_items"])
                affected_amount = round(float(order["final_total"] or order["subtotal"]), 2)

    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        now = utc_now_iso()
        cust_row = conn.execute("SELECT customer_id FROM sessions WHERE thread_id = ?", (thread_id,)).fetchone()
        customer_id = cust_row[0] if cust_row else (order.get("customer_id") if order else None)

        cur = conn.execute(
            """
            INSERT INTO complaints
            (order_id, customer_id, thread_id, category, severity, affected_item, affected_qty,
             affected_amount, description, requested_resolution, status, assigned_staff, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'ESCALATED', 'manager', ?, ?)
            """,
            (
                order_id, customer_id, thread_id, final_cat, severity, resolved_item_name,
                resolved_qty, affected_amount, description, requested_resolution, now, now,
            ),
        )
        complaint_id = cur.lastrowid

        incident_id = None
        if is_safety:
            inc_cur = conn.execute(
                """
                INSERT INTO food_safety_incidents
                (complaint_id, order_id, item_id, item_name, affected_qty, incident_type, severity,
                 batch_quarantined, status, reported_by, action_taken, staff_notified, created_at, updated_at)
                VALUES (?, ?, ?, ?, ?, ?, 'CRITICAL', ?, 'OPEN', ?, ?, 'Manager & Head Chef notified', ?, ?)
                """,
                (
                    complaint_id,
                    order_id,
                    matched_item_id,
                    resolved_item_name or "Unspecified Item",
                    max(1, resolved_qty),
                    final_cat,
                    1 if quarantine_batch else 0,
                    actor,
                    "Batch quarantined pending inspection" if quarantine_batch else "Escalated for immediate kitchen & manager review",
                    now,
                    now,
                ),
            )
            incident_id = inc_cur.lastrowid

            # Quarantine batch immediately if requested for critical food safety
            if quarantine_batch and matched_item_id:
                mrow = conn.execute("SELECT available_qty, name FROM menu WHERE item_id = ?", (matched_item_id,)).fetchone()
                if mrow:
                    conn.execute("UPDATE menu SET is_quarantined = 1, updated_at = ? WHERE item_id = ?", (now, matched_item_id))
                    record_inventory_tx(
                        conn, matched_item_id, mrow["name"], 0, mrow["available_qty"],
                        "QUARANTINE", order_id=order_id,
                        reason=f"Food safety incident #{incident_id} ({final_cat})", actor=actor,
                    )

        # Always escalate to manager approval queue — NEVER auto-resolve or auto-refund
        rec = (
            f"PRIORITY FOOD SAFETY: Inspect affected batch, contact customer immediately. "
            f"Affected item value: ₹{affected_amount:g}. Offer replacement or approved refund per policy."
            if is_safety
            else f"Review complaint (#{complaint_id}) for {resolved_item_name or 'order'}. Affected value: ₹{affected_amount:g}."
        )
        conn.execute(
            """
            INSERT INTO manager_approvals
            (action_type, entity_type, entity_id, thread_id, order_amount, risk_level, ai_recommendation, reason, payload_json, status, requested_by, created_at)
            VALUES ('COMPLAINT_RESOLUTION', 'complaint', ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?)
            """,
            (
                complaint_id,
                thread_id,
                affected_amount,
                severity,
                rec,
                description,
                json.dumps({
                    "complaint_id": complaint_id,
                    "incident_id": incident_id,
                    "order_id": order_id,
                    "category": final_cat,
                    "affected_item": resolved_item_name,
                    "affected_qty": resolved_qty,
                    "affected_amount": affected_amount,
                    "requested_resolution": requested_resolution,
                }),
                actor,
                now,
            ),
        )
        log_audit(
            actor,
            "FOOD_SAFETY_INCIDENT_CREATED" if is_safety else "COMPLAINT_CREATED",
            "complaint",
            complaint_id,
            {"order_id": order_id, "category": final_cat, "severity": severity, "affected_item": resolved_item_name, "affected_qty": resolved_qty, "affected_amount": affected_amount, "incident_id": incident_id},
            actor_role,
            conn=conn,
        )
        conn.commit()

        result = {
            "complaint_id": complaint_id,
            "incident_id": incident_id,
            "order_id": order_id,
            "category": final_cat,
            "severity": severity,
            "is_food_safety": is_safety,
            "affected_item": resolved_item_name,
            "affected_qty": resolved_qty,
            "affected_amount": affected_amount,
            "batch_quarantined": bool(quarantine_batch and matched_item_id),
            "status": "ESCALATED",
        }
        return True, result, f"Complaint ticket #{complaint_id} created and escalated to manager."
    except Exception as e:
        conn.rollback()
        return False, {}, f"Database error creating complaint: {e}"
    finally:
        conn.close()


def resolve_complaint_service(
    complaint_id: int,
    decision: str,  # PARTIAL_REFUND | FULL_REFUND | REPLACEMENT | APOLOGY | REJECT
    manager_username: str,
    resolution_note: str = "",
    refund_amount: Optional[float] = None,
) -> tuple[bool, str]:
    """Authorized manager resolves a complaint ticket. Creates a refund request (never bypasses refund guardrails)."""
    dec = (decision or "").strip().upper()
    valid = {"PARTIAL_REFUND", "FULL_REFUND", "REPLACEMENT", "APOLOGY", "REJECT"}
    if dec not in valid:
        return False, f"Invalid complaint decision. Choose from: {', '.join(sorted(valid))}."

    conn = get_connection()
    try:
        comp = conn.execute("SELECT * FROM complaints WHERE complaint_id = ?", (complaint_id,)).fetchone()
        if not comp:
            return False, "Complaint not found."
        if comp["status"] == "RESOLVED":
            return False, "Complaint is already resolved."

        now = utc_now_iso()
        extra_msg = ""
        if dec in ("PARTIAL_REFUND", "FULL_REFUND") and comp["order_id"]:
            order = get_order_by_id(comp["order_id"])
            if dec == "PARTIAL_REFUND":
                amt = float(refund_amount if refund_amount is not None else comp["affected_amount"])
            else:
                amt = float(refund_amount if refund_amount is not None else (order["final_total"] if order else comp["affected_amount"]))
            if amt > 0:
                ok_r, _, r_msg = request_refund_service(
                    order_id=comp["order_id"],
                    amount=amt,
                    reason=f"Complaint #{complaint_id} ({comp['category']}): {resolution_note or dec}",
                    complaint_id=complaint_id,
                    requested_by=manager_username,
                    actor_role="MANAGER",
                )
                extra_msg = f" Refund step: {r_msg}"

        new_status = "CLOSED_REJECTED" if dec == "REJECT" else "RESOLVED"
        conn.execute(
            """
            UPDATE complaints
            SET status = ?, manager_decision = ?, resolution_note = ?, resolved_by = ?, updated_at = ?
            WHERE complaint_id = ?
            """,
            (new_status, dec, resolution_note, manager_username, now, complaint_id),
        )
        conn.execute(
            "UPDATE food_safety_incidents SET status = ?, action_taken = ?, updated_at = ? WHERE complaint_id = ?",
            ("RESOLVED" if new_status == "RESOLVED" else "REVIEWED", f"{dec}: {resolution_note}", now, complaint_id),
        )
        conn.execute(
            "UPDATE manager_approvals SET status = ?, decided_by = ?, remarks = ?, decided_at = ? WHERE entity_type = 'complaint' AND entity_id = ? AND status = 'PENDING'",
            ("REJECTED" if dec == "REJECT" else "APPROVED", manager_username, resolution_note or dec, now, complaint_id),
        )
        log_audit(manager_username, "COMPLAINT_RESOLVED", "complaint", complaint_id, {"decision": dec, "note": resolution_note, "refund_amount": refund_amount}, "MANAGER", conn=conn)
        conn.commit()
        return True, f"Complaint #{complaint_id} updated to {new_status} ({dec}).{extra_msg}"
    finally:
        conn.close()


def get_all_complaints_db(limit: int = 100) -> list[dict]:
    conn = get_connection()
    try:
        rows = conn.execute("SELECT * FROM complaints ORDER BY complaint_id DESC LIMIT ?", (min(max(limit, 1), 500),)).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_complaints_by_thread_db(thread_id: str) -> list[dict]:
    conn = get_connection()
    try:
        rows = conn.execute("SELECT * FROM complaints WHERE thread_id = ? ORDER BY complaint_id DESC", (thread_id,)).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_all_food_safety_incidents_db(limit: int = 100) -> list[dict]:
    conn = get_connection()
    try:
        rows = conn.execute("SELECT * FROM food_safety_incidents ORDER BY incident_id DESC LIMIT ?", (min(max(limit, 1), 500),)).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()
