"""Payment and refund service: full lifecycle, sandbox gateway, idempotency, over-refund cap, audit logs."""
import json
import secrets
from typing import Optional

import config
from db import get_connection, get_setting, log_audit, utc_now_iso


def _gen_tx_ref(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(6).upper()}"


def initiate_payment_service(
    order_id: int,
    thread_id: Optional[str] = None,
    method: str = "SANDBOX_CARD",
    idempotency_key: Optional[str] = None,
    simulate_outcome: str = "SUCCESS",  # SUCCESS | FAIL | TIMEOUT (sandbox only)
    actor: str = "customer",
    actor_role: str = "CUSTOMER",
) -> tuple[bool, dict, str]:
    """Process a clearly-labeled SANDBOX payment with idempotency and failure/timeout protection."""
    if not config.SANDBOX_PAYMENTS:
        return False, {}, "Live payment gateway is not configured. Please pay cash or card at the restaurant."

    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if not order:
            conn.rollback()
            return False, {}, f"Order #{order_id} not found."
        if thread_id and order["customer_thread_id"] != thread_id and actor_role not in ("MANAGER", "ADMIN", "STAFF"):
            conn.rollback()
            return False, {}, f"Order #{order_id} does not belong to your session."
        if order["status"] in ("CANCELLED", "REJECTED"):
            conn.rollback()
            return False, {}, f"Cannot pay for a {order['status']} order."

        # Idempotency check
        if idempotency_key:
            existing = conn.execute("SELECT * FROM payments WHERE idempotency_key = ?", (idempotency_key,)).fetchone()
            if existing:
                conn.rollback()
                d = dict(existing)
                return existing["status"] == "PAID", d, f"Idempotent replay: payment {d['transaction_ref']} is {d['status']}."

        if order["payment_status"] == "PAID":
            conn.rollback()
            return False, {}, f"Order #{order_id} is already PAID."

        amount = round(float(order["final_total"] or order["subtotal"]), 2)
        if amount <= 0:
            conn.rollback()
            return False, {}, "Order amount must be greater than zero."

        now = utc_now_iso()
        tx_ref = _gen_tx_ref("SBX_PAY")
        outcome = (simulate_outcome or "SUCCESS").strip().upper()

        if outcome == "SUCCESS":
            pay_status = "PAID"
            order_pay_status = "PAID"
            failure = ""
            msg = f"[SANDBOX] Payment {tx_ref} of ₹{amount:g} verified (NOT real money)."
        elif outcome == "TIMEOUT":
            pay_status = "PAYMENT_PENDING"
            order_pay_status = "PAYMENT_PENDING"
            failure = "Sandbox gateway timeout; awaiting reconciliation."
            msg = f"[SANDBOX] Payment {tx_ref} timed out (status: PAYMENT_PENDING). Do not retry without reconciliation."
        else:
            pay_status = "PAYMENT_FAILED"
            order_pay_status = "PAYMENT_FAILED"
            failure = "Sandbox gateway declined transaction."
            msg = f"[SANDBOX] Payment {tx_ref} failed: {failure}"

        cur = conn.execute(
            """
            INSERT INTO payments
            (order_id, thread_id, amount, currency, method, provider, transaction_ref, idempotency_key,
             status, is_sandbox, failure_reason, metadata_json, created_at, updated_at)
            VALUES (?, ?, ?, 'INR', ?, 'SANDBOX', ?, ?, ?, 1, ?, ?, ?, ?)
            """,
            (order_id, order["customer_thread_id"], amount, method, tx_ref, idempotency_key, pay_status, failure, json.dumps({"simulate_outcome": outcome}), now, now),
        )
        payment_id = cur.lastrowid
        conn.execute(
            "UPDATE orders SET payment_status = ?, updated_at = ? WHERE order_id = ?",
            (order_pay_status, now, order_id),
        )
        log_audit(actor, f"PAYMENT_{pay_status}", "payment", payment_id, {"order_id": order_id, "amount": amount, "tx_ref": tx_ref, "is_sandbox": True, "reason": failure}, actor_role, conn=conn)
        conn.commit()
        row = get_payments_for_order(order_id)[0]
        return pay_status == "PAID", row, msg
    except Exception as e:
        conn.rollback()
        return False, {}, f"Payment error: {e}"
    finally:
        conn.close()


def _successful_refunded_total(conn, order_id: int) -> float:
    row = conn.execute(
        "SELECT COALESCE(SUM(amount), 0) FROM refunds WHERE order_id = ? AND status = 'REFUNDED'",
        (order_id,),
    ).fetchone()
    return round(float(row[0] or 0.0), 2)


def _captured_paid_total(conn, order_id: int) -> tuple[float, Optional[int]]:
    rows = conn.execute(
        "SELECT payment_id, amount FROM payments WHERE order_id = ? AND status = 'PAID' ORDER BY payment_id DESC",
        (order_id,),
    ).fetchall()
    total = round(sum(float(r["amount"]) for r in rows), 2)
    latest_id = rows[0]["payment_id"] if rows else None
    return total, latest_id


def request_refund_service(
    order_id: int,
    amount: float,
    reason: str,
    thread_id: Optional[str] = None,
    complaint_id: Optional[int] = None,
    idempotency_key: Optional[str] = None,
    requested_by: str = "customer",
    actor_role: str = "CUSTOMER",
) -> tuple[bool, dict, str]:
    """Create a REFUND_PENDING record + mandatory Manager Approval. Never auto-refunds."""
    amount = round(float(amount), 2)
    if amount <= 0:
        return False, {}, "Refund amount must be greater than zero."

    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if not order:
            conn.rollback()
            return False, {}, f"Order #{order_id} not found."
        if thread_id and order["customer_thread_id"] != thread_id and actor_role not in ("MANAGER", "ADMIN"):
            conn.rollback()
            return False, {}, f"Order #{order_id} does not belong to your session."

        if idempotency_key:
            existing = conn.execute("SELECT * FROM refunds WHERE idempotency_key = ?", (idempotency_key,)).fetchone()
            if existing:
                conn.rollback()
                return True, dict(existing), f"Duplicate refund request prevented; returning existing refund #{existing['refund_id']}."

        captured, payment_id = _captured_paid_total(conn, order_id)
        if captured <= 0:
            conn.rollback()
            return False, {}, f"Order #{order_id} has no verified PAID transaction to refund."

        already_refunded = _successful_refunded_total(conn, order_id)
        remaining_refundable = round(captured - already_refunded, 2)
        if amount > remaining_refundable:
            conn.rollback()
            return False, {}, f"Refund amount ₹{amount:g} exceeds remaining refundable balance ₹{remaining_refundable:g} (paid: ₹{captured:g}, refunded: ₹{already_refunded:g})."

        # Prevent duplicate pending identical refund request
        pending_dup = conn.execute(
            "SELECT refund_id FROM refunds WHERE order_id = ? AND status = 'REFUND_PENDING' AND ABS(amount - ?) < 0.01",
            (order_id, amount),
        ).fetchone()
        if pending_dup:
            conn.rollback()
            return False, {}, f"A refund request (#{pending_dup['refund_id']}) for ₹{amount:g} on Order #{order_id} is already pending manager approval."

        now = utc_now_iso()
        cur = conn.execute(
            """
            INSERT INTO refunds
            (payment_id, order_id, complaint_id, thread_id, amount, reason, status, idempotency_key, is_sandbox, requested_by, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, 'REFUND_PENDING', ?, 1, ?, ?, ?)
            """,
            (payment_id, order_id, complaint_id, order["customer_thread_id"], amount, reason, idempotency_key, requested_by, now, now),
        )
        refund_id = cur.lastrowid

        large_thresh = float(get_setting("large_refund_threshold", 300.0))
        risk = "CRITICAL" if complaint_id else ("HIGH" if amount >= large_thresh else "MEDIUM")
        conn.execute(
            """
            INSERT INTO manager_approvals
            (action_type, entity_type, entity_id, thread_id, order_amount, risk_level, ai_recommendation, reason, payload_json, status, requested_by, created_at)
            VALUES ('REFUND_APPROVAL', 'refund', ?, ?, ?, ?, ?, ?, ?, 'PENDING', ?, ?)
            """,
            (
                refund_id,
                order["customer_thread_id"],
                amount,
                risk,
                f"Verify order #{order_id} payment (₹{captured:g}) and approve ₹{amount:g} refund only if policy applies.",
                reason,
                json.dumps({"refund_id": refund_id, "order_id": order_id, "amount": amount, "complaint_id": complaint_id, "remaining_refundable": remaining_refundable}),
                requested_by,
                now,
            ),
        )
        log_audit(requested_by, "REFUND_REQUESTED", "refund", refund_id, {"order_id": order_id, "amount": amount, "reason": reason}, actor_role, conn=conn)
        conn.commit()
        return True, {"refund_id": refund_id, "order_id": order_id, "amount": amount, "status": "REFUND_PENDING"}, f"Refund request #{refund_id} for ₹{amount:g} submitted for manager approval."
    except Exception as e:
        conn.rollback()
        return False, {}, f"Database error requesting refund: {e}"
    finally:
        conn.close()


def decide_refund_service(
    refund_id: int,
    decision: str,
    manager_username: str,
    remarks: str = "",
    simulate_outcome: str = "SUCCESS",  # SUCCESS | FAIL
) -> tuple[bool, str]:
    """Manager approves or rejects a pending refund. Enforces strict over-refund & duplicate guards."""
    dec = (decision or "").strip().lower()
    if dec not in ("approve", "reject"):
        return False, "Decision must be 'approve' or 'reject'."

    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        ref = conn.execute("SELECT * FROM refunds WHERE refund_id = ?", (refund_id,)).fetchone()
        if not ref:
            conn.rollback()
            return False, "Refund not found."
        if ref["status"] == "REFUNDED":
            conn.rollback()
            return False, "Refund has already been processed (duplicate blocked)."
        if ref["status"] != "REFUND_PENDING":
            conn.rollback()
            return False, f"Refund is in status {ref['status']} and cannot be decided."

        now = utc_now_iso()
        if dec == "reject":
            conn.execute(
                "UPDATE refunds SET status = 'REFUND_FAILED', approved_by = ?, failure_reason = ?, updated_at = ? WHERE refund_id = ?",
                (manager_username, remarks or "Rejected by manager", now, refund_id),
            )
            conn.execute(
                "UPDATE manager_approvals SET status = 'REJECTED', decided_by = ?, remarks = ?, decided_at = ? WHERE entity_type = 'refund' AND entity_id = ? AND status = 'PENDING'",
                (manager_username, remarks or "Rejected", now, refund_id),
            )
            log_audit(manager_username, "REFUND_REJECTED", "refund", refund_id, {"remarks": remarks}, "MANAGER", conn=conn)
            conn.commit()
            return True, f"Refund #{refund_id} rejected."

        # Approve: verify cap again inside the write transaction!
        captured, _ = _captured_paid_total(conn, ref["order_id"])
        already_refunded = _successful_refunded_total(conn, ref["order_id"])
        if float(ref["amount"]) > round(captured - already_refunded, 2):
            conn.rollback()
            return False, f"Over-refund blocked: remaining refundable balance is ₹{round(captured - already_refunded, 2):g}."

        if (simulate_outcome or "SUCCESS").upper() == "FAIL":
            conn.execute(
                "UPDATE refunds SET status = 'REFUND_FAILED', approved_by = ?, failure_reason = 'Sandbox refund gateway error', updated_at = ? WHERE refund_id = ?",
                (manager_username, now, refund_id),
            )
            log_audit(manager_username, "REFUND_FAILED", "refund", refund_id, {"reason": "Sandbox refund gateway error"}, "MANAGER", conn=conn)
            conn.commit()
            return False, f"[SANDBOX] Refund #{refund_id} failed at gateway."

        tx_ref = _gen_tx_ref("SBX_REF")
        conn.execute(
            "UPDATE refunds SET status = 'REFUNDED', transaction_ref = ?, approved_by = ?, updated_at = ? WHERE refund_id = ?",
            (tx_ref, manager_username, now, refund_id),
        )
        new_refunded_total = round(already_refunded + float(ref["amount"]), 2)
        new_pay_status = "REFUNDED" if new_refunded_total >= captured else "PARTIALLY_REFUNDED"
        conn.execute(
            "UPDATE orders SET payment_status = ?, updated_at = ? WHERE order_id = ?",
            (new_pay_status, now, ref["order_id"]),
        )
        conn.execute(
            "UPDATE payments SET status = ?, updated_at = ? WHERE payment_id = ?",
            (new_pay_status, now, ref["payment_id"]),
        )
        conn.execute(
            "UPDATE manager_approvals SET status = 'APPROVED', decided_by = ?, remarks = ?, decided_at = ? WHERE entity_type = 'refund' AND entity_id = ? AND status = 'PENDING'",
            (manager_username, remarks or "Approved", now, refund_id),
        )
        log_audit(manager_username, "REFUND_PROCESSED", "refund", refund_id, {"order_id": ref["order_id"], "amount": ref["amount"], "tx_ref": tx_ref, "is_sandbox": True, "order_payment_status": new_pay_status}, "MANAGER", conn=conn)
        conn.commit()
        return True, f"[SANDBOX] Refund #{refund_id} of ₹{ref['amount']:g} completed ({tx_ref}). Order payment status: {new_pay_status}."
    except Exception as e:
        conn.rollback()
        return False, f"Database error processing refund: {e}"
    finally:
        conn.close()


def reconcile_payment_service(payment_id: int, final_status: str, manager_username: str) -> tuple[bool, str]:
    target = (final_status or "").strip().upper()
    if target not in ("PAID", "PAYMENT_FAILED"):
        return False, "Final status must be PAID or PAYMENT_FAILED."
    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        pay = conn.execute("SELECT * FROM payments WHERE payment_id = ?", (payment_id,)).fetchone()
        if not pay:
            conn.rollback()
            return False, "Payment not found."
        if pay["status"] != "PAYMENT_PENDING":
            conn.rollback()
            return False, f"Only PAYMENT_PENDING transactions can be reconciled (current: {pay['status']})."
        now = utc_now_iso()
        conn.execute("UPDATE payments SET status = ?, updated_at = ? WHERE payment_id = ?", (target, now, payment_id))
        conn.execute("UPDATE orders SET payment_status = ?, updated_at = ? WHERE order_id = ?", (target, now, pay["order_id"]))
        log_audit(manager_username, "PAYMENT_RECONCILED", "payment", payment_id, {"final_status": target}, "MANAGER", conn=conn)
        conn.commit()
        return True, f"Payment #{payment_id} reconciled to {target}."
    finally:
        conn.close()


def get_payments_for_order(order_id: int) -> list[dict]:
    conn = get_connection()
    try:
        rows = conn.execute("SELECT * FROM payments WHERE order_id = ? ORDER BY payment_id DESC", (order_id,)).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_all_payments_db(limit: int = 100) -> list[dict]:
    conn = get_connection()
    try:
        rows = conn.execute("SELECT * FROM payments ORDER BY payment_id DESC LIMIT ?", (min(max(limit, 1), 500),)).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_all_refunds_db(limit: int = 100) -> list[dict]:
    conn = get_connection()
    try:
        rows = conn.execute("SELECT * FROM refunds ORDER BY refund_id DESC LIMIT ?", (min(max(limit, 1), 500),)).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()
