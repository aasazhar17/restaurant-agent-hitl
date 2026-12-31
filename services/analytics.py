"""Analytics, Profit & Loss reporting, suspicious activity alerts, and generic manager approval queue."""
import json
from datetime import datetime, timezone

from db import get_connection, log_audit, utc_now_iso
from services.inventory import apply_stock_adjustment_direct, get_low_stock_items
from services.orders import approve_order_service, cancel_order_service, reject_order_service


def get_dashboard_analytics() -> dict:
    """Compute real revenue (from verified PAID payments minus REFUNDED), taxes, P&L, waste, and alerts."""
    conn = get_connection()
    try:
        today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")

        # Verified financial totals (NEVER calculated from unpaid created orders!)
        gross_paid_all = float(conn.execute("SELECT COALESCE(SUM(amount), 0) FROM payments WHERE status IN ('PAID', 'PARTIALLY_REFUNDED', 'REFUNDED')").fetchone()[0])
        gross_paid_today = float(conn.execute("SELECT COALESCE(SUM(amount), 0) FROM payments WHERE status IN ('PAID', 'PARTIALLY_REFUNDED', 'REFUNDED') AND created_at LIKE ?", (f"{today_prefix}%",)).fetchone()[0])
        refunded_all = float(conn.execute("SELECT COALESCE(SUM(amount), 0) FROM refunds WHERE status = 'REFUNDED'").fetchone()[0])
        refunded_today = float(conn.execute("SELECT COALESCE(SUM(amount), 0) FROM refunds WHERE status = 'REFUNDED' AND updated_at LIKE ?", (f"{today_prefix}%",)).fetchone()[0])

        net_revenue = round(max(0.0, gross_paid_all - refunded_all), 2)
        today_revenue = round(max(0.0, gross_paid_today - refunded_today), 2)

        paid_orders = int(conn.execute("SELECT COUNT(*) FROM orders WHERE payment_status IN ('PAID', 'PARTIALLY_REFUNDED')").fetchone()[0])
        pending_orders = int(conn.execute("SELECT COUNT(*) FROM orders WHERE status IN ('PENDING_APPROVAL', 'PENDING_CONFIRMATION', 'CANCEL_REQUESTED')").fetchone()[0])
        cancelled_orders = int(conn.execute("SELECT COUNT(*) FROM orders WHERE status = 'CANCELLED'").fetchone()[0])
        outstanding_amount = float(conn.execute("SELECT COALESCE(SUM(final_total), 0) FROM orders WHERE payment_status IN ('UNPAID', 'PAYMENT_PENDING', 'CASH_DUE_AT_COUNTER', 'PAYMENT_FAILED', 'PAYMENT_EXPIRED') AND status NOT IN ('CANCELLED', 'REJECTED')").fetchone()[0])

        # Tax & Estimated Gross Profit from PAID order_items snapshots
        tax_collected = float(conn.execute("SELECT COALESCE(SUM(tax_amount), 0) FROM orders WHERE payment_status IN ('PAID', 'PARTIALLY_REFUNDED')").fetchone()[0])
        cogs_row = conn.execute(
            """
            SELECT COALESCE(SUM(oi.unit_cost * oi.qty), 0), COALESCE(SUM(oi.line_total), 0)
            FROM order_items oi
            JOIN orders o ON o.order_id = oi.order_id
            WHERE o.payment_status IN ('PAID', 'PARTIALLY_REFUNDED')
            """
        ).fetchone()
        cogs = round(float(cogs_row[0] or 0.0), 2)
        gross_sales_excl_tax = round(float(cogs_row[1] or 0.0), 2)
        estimated_profit = round(max(0.0, gross_sales_excl_tax - refunded_all - cogs), 2)
        food_cost_pct = round((cogs / gross_sales_excl_tax) * 100.0, 1) if gross_sales_excl_tax > 0 else 0.0

        # Best selling items
        best_rows = conn.execute(
            """
            SELECT oi.item_name, SUM(oi.qty) AS total_qty, SUM(oi.line_total) AS sales
            FROM order_items oi
            JOIN orders o ON o.order_id = oi.order_id
            WHERE o.status NOT IN ('CANCELLED', 'REJECTED')
            GROUP BY oi.item_name
            ORDER BY total_qty DESC
            LIMIT 5
            """
        ).fetchall()
        best_sellers = [dict(r) for r in best_rows]

        # Food waste units
        waste_units = int(conn.execute("SELECT COALESCE(SUM(ABS(change_qty)), 0) FROM inventory_transactions WHERE tx_type = 'WASTE'").fetchone()[0])
        waste_events = int(conn.execute("SELECT COUNT(*) FROM inventory_transactions WHERE tx_type = 'WASTE'").fetchone()[0])

        # Prep time average (minutes between accepted_at/created_at and ready_at)
        prep_rows = conn.execute("SELECT accepted_at, preparing_at, ready_at FROM orders WHERE ready_at IS NOT NULL").fetchall()
        prep_durations = []
        for pr in prep_rows:
            start_str = pr["preparing_at"] or pr["accepted_at"]
            if start_str and pr["ready_at"]:
                try:
                    t0 = datetime.fromisoformat(start_str)
                    t1 = datetime.fromisoformat(pr["ready_at"])
                    diff = (t1 - t0).total_seconds() / 60.0
                    if 0 <= diff <= 300:
                        prep_durations.append(diff)
                except Exception:
                    pass
        avg_prep_min = round(sum(prep_durations) / len(prep_durations), 1) if prep_durations else 0.0

        open_complaints = int(conn.execute("SELECT COUNT(*) FROM complaints WHERE status IN ('OPEN', 'ESCALATED')").fetchone()[0])
        total_complaints = int(conn.execute("SELECT COUNT(*) FROM complaints").fetchone()[0])
        open_incidents = int(conn.execute("SELECT COUNT(*) FROM food_safety_incidents WHERE status = 'OPEN'").fetchone()[0])
        pending_approvals = int(conn.execute("SELECT COUNT(*) FROM manager_approvals WHERE status = 'PENDING'").fetchone()[0])

        # Cash drawer & SBI UPI reconciliation (owner anti-skimming control!)
        cash_collected_today = float(
            conn.execute(
                "SELECT COALESCE(SUM(amount), 0) FROM payments WHERE provider = 'CASH_COUNTER' AND status IN ('PAID', 'PARTIALLY_REFUNDED', 'REFUNDED') AND verified_at LIKE ?",
                (f"{today_prefix}%",),
            ).fetchone()[0]
        )
        cash_refunded_today = float(
            conn.execute(
                """
                SELECT COALESCE(SUM(r.amount), 0)
                FROM refunds r
                JOIN payments p ON p.payment_id = r.payment_id
                WHERE p.provider = 'CASH_COUNTER' AND r.status = 'REFUNDED' AND r.updated_at LIKE ?
                """,
                (f"{today_prefix}%",),
            ).fetchone()[0]
        )
        expected_cash_drawer = round(max(0.0, cash_collected_today - cash_refunded_today), 2)

        upi_verified_today = float(
            conn.execute(
                "SELECT COALESCE(SUM(amount), 0) FROM payments WHERE provider IN ('UPI_DIRECT', 'RAZORPAY') AND status IN ('PAID', 'PARTIALLY_REFUNDED', 'REFUNDED') AND verified_at LIKE ?",
                (f"{today_prefix}%",),
            ).fetchone()[0]
        )

        # Staff cash accountability breakdown
        cash_by_staff = [
            dict(r)
            for r in conn.execute(
                """
                SELECT verified_by AS staff, COUNT(*) AS tx_count, ROUND(SUM(amount), 2) AS cash_total
                FROM payments
                WHERE provider = 'CASH_COUNTER' AND status IN ('PAID', 'PARTIALLY_REFUNDED', 'REFUNDED') AND verified_at LIKE ?
                GROUP BY verified_by
                ORDER BY cash_total DESC
                """,
                (f"{today_prefix}%",),
            ).fetchall()
        ]

        # Suspicious activity & anti-theft alerts
        alerts = []
        unpaid_released = conn.execute(
            """
            SELECT order_id, status, final_total, payment_status
            FROM orders
            WHERE status IN ('SERVED', 'DELIVERED', 'COMPLETED')
              AND payment_status IN ('UNPAID', 'PAYMENT_PENDING', 'CASH_DUE_AT_COUNTER', 'PAYMENT_FAILED', 'PAYMENT_EXPIRED')
            """
        ).fetchall()
        for ur in unpaid_released:
            alerts.append({"severity": "CRITICAL", "message": f"UNPAID FOOD RELEASED: Order #{ur['order_id']} is {ur['status']} but payment is {ur['payment_status']} (₹{float(ur['final_total']):g})!"})

        dup_refunds = conn.execute(
            "SELECT thread_id, COUNT(*) AS cnt FROM refunds GROUP BY thread_id HAVING cnt >= 2"
        ).fetchall()
        for dr in dup_refunds:
            alerts.append({"severity": "HIGH", "message": f"Serial refunder alert: {dr['thread_id']} has {dr['cnt']} refund requests."})

        waste_today = int(conn.execute("SELECT COALESCE(SUM(ABS(change_qty)), 0) FROM inventory_transactions WHERE tx_type = 'WASTE' AND created_at LIKE ?", (f"{today_prefix}%",)).fetchone()[0])
        if waste_today >= 5:
            alerts.append({"severity": "HIGH", "message": f"High food waste today ({waste_today} units) — inspect kitchen!"})

        failed_logins = int(conn.execute("SELECT COUNT(*) FROM audit_logs WHERE action = 'LOGIN_FAILED' AND created_at LIKE ?", (f"{today_prefix}%",)).fetchone()[0])
        if failed_logins >= 3:
            alerts.append({"severity": "MEDIUM", "message": f"{failed_logins} failed staff login attempts today."})

        self_block_cnt = int(conn.execute("SELECT COUNT(*) FROM audit_logs WHERE action IN ('SELF_APPROVAL_BLOCKED', 'REFUND_CAP_BLOCKED')").fetchone()[0])
        if self_block_cnt > 0:
            alerts.append({"severity": "HIGH", "message": f"{self_block_cnt} blocked manager self-approval/cap violation attempt(s)."})

        if open_incidents > 0:
            alerts.append({"severity": "CRITICAL", "message": f"{open_incidents} open food safety incident(s) require immediate manager review"})
        if cancelled_orders >= 3:
            alerts.append({"severity": "MEDIUM", "message": f"Elevated cancellation count ({cancelled_orders})"})

        return {
            "today_revenue": today_revenue,
            "net_revenue": net_revenue,
            "expected_cash_drawer": expected_cash_drawer,
            "cash_collected_today": round(cash_collected_today, 2),
            "cash_refunded_today": round(cash_refunded_today, 2),
            "upi_verified_today": round(upi_verified_today, 2),
            "cash_by_staff": cash_by_staff,
            "unpaid_food_released_count": len(unpaid_released),
            "waste_today_units": waste_today,
            "failed_logins_today": failed_logins,
            "gross_sales": round(gross_sales_excl_tax, 2),
            "tax_collected": round(tax_collected, 2),
            "refund_amount": round(refunded_all, 2),
            "outstanding_payment_amount": round(outstanding_amount, 2),
            "cogs": cogs,
            "food_cost_percent": food_cost_pct,
            "estimated_profit": estimated_profit,
            "paid_orders": paid_orders,
            "pending_orders": pending_orders,
            "cancelled_orders": cancelled_orders,
            "pending_approvals": pending_approvals,
            "best_sellers": best_sellers,
            "low_stock_products": get_low_stock_items(),
            "food_waste_units": waste_units,
            "food_waste_events": waste_events,
            "avg_prep_time_min": avg_prep_min,
            "complaint_count": total_complaints,
            "open_complaints": open_complaints,
            "open_food_safety_incidents": open_incidents,
            "suspicious_alerts": alerts,
        }
    finally:
        conn.close()


def get_customers_summary_db() -> list[dict]:
    conn = get_connection()
    try:
        rows = conn.execute(
            """
            SELECT c.customer_id, c.external_ref, c.name, c.phone, c.created_at,
                   COUNT(DISTINCT o.order_id) AS order_count,
                   COALESCE(SUM(CASE WHEN o.payment_status IN ('PAID', 'PARTIALLY_REFUNDED') THEN o.final_total ELSE 0 END), 0) AS total_spent
            FROM customers c
            LEFT JOIN orders o ON o.customer_id = c.customer_id
            GROUP BY c.customer_id
            ORDER BY c.customer_id DESC
            """
        ).fetchall()
        return [dict(r) for r in rows]
    finally:
        conn.close()


def get_manager_approvals_db(status: str = "ALL") -> list[dict]:
    conn = get_connection()
    try:
        if status.upper() == "ALL":
            rows = conn.execute("SELECT * FROM manager_approvals ORDER BY approval_id DESC LIMIT 200").fetchall()
        else:
            rows = conn.execute(
                "SELECT * FROM manager_approvals WHERE status = ? ORDER BY approval_id DESC LIMIT 200",
                (status.upper(),),
            ).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            try:
                d["payload"] = json.loads(d.get("payload_json") or "{}")
            except Exception:
                d["payload"] = {}
            out.append(d)
        return out
    finally:
        conn.close()


def decide_generic_approval_service(approval_id: int, decision: str, manager_username: str, remarks: str = "", actor_role: str = "MANAGER") -> tuple[bool, str]:
    """Process any manager_approvals entry with maker-checker enforcement."""
    dec = (decision or "").strip().lower()
    if dec not in ("approve", "reject"):
        return False, "Decision must be 'approve' or 'reject'."

    role_upper = (actor_role or "MANAGER").upper()
    is_owner = role_upper == "ADMIN"

    conn = get_connection()
    try:
        row = conn.execute("SELECT * FROM manager_approvals WHERE approval_id = ?", (approval_id,)).fetchone()
        if not row:
            return False, "Approval request not found."
        if row["status"] != "PENDING":
            return False, f"Approval #{approval_id} already decided ({row['status']}). Duplicate blocked."
        atype = row["action_type"]
        entity_id = row["entity_id"]
        requested_by = row["requested_by"]
        payload = json.loads(row["payload_json"] or "{}")
    finally:
        conn.close()

    # Maker-checker: staff/manager cannot approve their own stock adjustment or refund!
    if dec == "approve" and not is_owner and atype in ("STOCK_ADJUSTMENT", "REFUND_APPROVAL") and str(requested_by or "").lower() == str(manager_username or "").lower():
        log_audit(manager_username, "SELF_APPROVAL_BLOCKED", "manager_approvals", approval_id, {"action_type": atype}, role_upper)
        return False, "Maker-checker policy: you cannot approve your own request. Ask the ADMIN (owner) to approve."

    if atype == "ORDER_APPROVAL":
        if dec == "approve":
            return approve_order_service(entity_id, note=remarks, actor=manager_username, actor_role="MANAGER")
        return reject_order_service(entity_id, note=remarks, actor=manager_username, actor_role="MANAGER")

    if atype == "POST_PREP_CANCEL":
        if dec == "approve":
            return cancel_order_service(entity_id, actor=manager_username, actor_role="MANAGER", reason=remarks or "Approved post-prep cancel", force_manager=True)
        conn = get_connection()
        try:
            prev_status = payload.get("previous_status", "PREPARING")
            now = utc_now_iso()
            conn.execute("UPDATE orders SET status = ?, manager_note = ?, updated_at = ? WHERE order_id = ?", (prev_status, remarks or "Cancellation declined", now, entity_id))
            conn.execute("UPDATE manager_approvals SET status = 'REJECTED', decided_by = ?, remarks = ?, decided_at = ? WHERE approval_id = ?", (manager_username, remarks, now, approval_id))
            log_audit(manager_username, "POST_PREP_CANCEL_REJECTED", "order", entity_id, {"remarks": remarks}, "MANAGER", conn=conn)
            conn.commit()
            return True, f"Post-prep cancellation rejected; Order #{entity_id} restored to {prev_status}."
        finally:
            conn.close()

    if atype == "STOCK_ADJUSTMENT":
        conn = get_connection()
        try:
            conn.execute("BEGIN IMMEDIATE")
            now = utc_now_iso()
            if dec == "approve":
                ok, msg = apply_stock_adjustment_direct(conn, payload["item_id"], payload["delta_qty"], payload.get("reason", remarks), manager_username)
                if not ok:
                    conn.rollback()
                    return False, msg
                conn.execute("UPDATE manager_approvals SET status = 'APPROVED', decided_by = ?, remarks = ?, decided_at = ? WHERE approval_id = ?", (manager_username, remarks, now, approval_id))
                log_audit(manager_username, "STOCK_ADJUSTMENT_APPROVED", "menu", payload["item_id"], payload, "MANAGER", conn=conn)
                conn.commit()
                return True, msg
            conn.execute("UPDATE manager_approvals SET status = 'REJECTED', decided_by = ?, remarks = ?, decided_at = ? WHERE approval_id = ?", (manager_username, remarks, now, approval_id))
            log_audit(manager_username, "STOCK_ADJUSTMENT_REJECTED", "menu", payload["item_id"], payload, "MANAGER", conn=conn)
            conn.commit()
            return True, f"Stock adjustment #{approval_id} rejected."
        finally:
            conn.close()

    if atype == "REFUND_APPROVAL":
        from services.payments import decide_refund_service
        return decide_refund_service(entity_id, dec, manager_username, remarks=remarks, actor_role=role_upper)

    if atype == "COMPLAINT_RESOLUTION":
        from services.complaints import resolve_complaint_service
        return resolve_complaint_service(entity_id, "PARTIAL_REFUND" if dec == "approve" else "REJECT", manager_username, resolution_note=remarks)

    return False, f"Unsupported approval type: {atype}"
