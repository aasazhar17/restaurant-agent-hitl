"""Real-world payment & refund service: Direct UPI QR (NPCI), Cash at Counter, Razorpay (API + Webhooks), and Sandbox."""
import hashlib
import hmac
import io
import json
import re
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional
from urllib.parse import urlencode

import httpx

import config
from db import get_connection, get_setting, log_audit, utc_now_iso


def _gen_tx_ref(prefix: str) -> str:
    return f"{prefix}_{secrets.token_hex(5).upper()}"


def build_upi_uri(vpa: str, payee_name: str, amount: float, tx_ref: str, note: str) -> str:
    """Build standard NPCI UPI payment URI compatible with GPay, PhonePe, Paytm, BHIM, etc."""
    params = {
        "pa": vpa.strip(),
        "pn": payee_name.strip(),
        "am": f"{float(amount):.2f}",
        "cu": "INR",
        "tr": tx_ref,
        "tn": note[:50],
    }
    return "upi://pay?" + urlencode(params)


def build_upi_app_links(upi_uri: str) -> dict:
    """Return app-specific deep links derived from the exact NPCI UPI URI."""
    query = upi_uri.split("?", 1)[1] if "?" in upi_uri else ""
    return {
        "upi": upi_uri,
        "gpay": f"tez://upi/pay?{query}",
        "phonepe": f"phonepe://pay?{query}",
        "paytm": f"paytmmp://pay?{query}",
        "bhim": f"bhim://pay?{query}",
    }


def generate_qr_svg(payload: str, scale: int = 6) -> str:
    """Generate a crisp inline SVG QR code using segno (zero C/Pillow deps)."""
    import segno

    qr = segno.make(payload, error="m")
    buf = io.BytesIO()
    qr.save(buf, kind="svg", scale=scale, border=2, dark="#111827", light="#FFFFFF")
    return buf.getvalue().decode("utf-8")


def expire_stale_upi_payments() -> int:
    """Mark expired PAYMENT_PENDING direct UPI payment intents as PAYMENT_EXPIRED."""
    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        now = utc_now_iso()
        rows = conn.execute(
            """
            SELECT payment_id, order_id, transaction_ref
            FROM payments
            WHERE provider = 'UPI_DIRECT' AND status = 'PAYMENT_PENDING'
              AND COALESCE(expires_at, '') != '' AND expires_at <= ?
            """,
            (now,),
        ).fetchall()
        count = 0
        for r in rows:
            conn.execute(
                "UPDATE payments SET status = 'PAYMENT_EXPIRED', failure_reason = 'UPI QR expired before payment verification.', updated_at = ? WHERE payment_id = ?",
                (now, r["payment_id"]),
            )
            # Only move order back to UNPAID if no newer pending/paid payment exists
            newer = conn.execute(
                "SELECT status FROM payments WHERE order_id = ? AND status IN ('PAID', 'PAYMENT_PENDING', 'CASH_DUE_AT_COUNTER') ORDER BY payment_id DESC LIMIT 1",
                (r["order_id"],),
            ).fetchone()
            if not newer:
                conn.execute(
                    "UPDATE orders SET payment_status = 'PAYMENT_EXPIRED', updated_at = ? WHERE order_id = ? AND payment_status = 'PAYMENT_PENDING'",
                    (now, r["order_id"]),
                )
            log_audit("system", "PAYMENT_EXPIRED", "payment", r["payment_id"], {"order_id": r["order_id"], "tx_ref": r["transaction_ref"]}, "SYSTEM", conn=conn)
            count += 1
        conn.commit()
        return count
    finally:
        conn.close()


# ==================== MODE 1: DIRECT UPI QR (mohammadali8587@sbi) ====================

def create_upi_direct_payment_service(
    order_id: int,
    thread_id: Optional[str] = None,
    idempotency_key: Optional[str] = None,
    actor: str = "customer",
    actor_role: str = "CUSTOMER",
) -> tuple[bool, dict, str]:
    """
    Create a dynamic per-order UPI QR payment intent pointing directly to owner's UPI VPA.
    NEVER auto-marks PAID: stays PAYMENT_PENDING until manager verifies credit in their bank/UPI app.
    """
    vpa = str(get_setting("upi_vpa", config.UPI_VPA) or config.UPI_VPA).strip()
    payee_name = str(get_setting("upi_payee_name", config.UPI_PAYEE_NAME) or config.UPI_PAYEE_NAME).strip()
    if not vpa or "@" not in vpa:
        return False, {}, "Merchant UPI VPA is not configured correctly."

    expire_stale_upi_payments()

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
        if order["payment_status"] == "PAID":
            conn.rollback()
            return False, {}, f"Order #{order_id} is already PAID."

        # Reuse active unexpired UPI_DIRECT pending payment (prevents duplicate QR spam)
        if idempotency_key:
            dup = conn.execute("SELECT * FROM payments WHERE idempotency_key = ?", (idempotency_key,)).fetchone()
            if dup:
                conn.rollback()
                d = dict(dup)
                d["app_links"] = build_upi_app_links(d["upi_uri"]) if d.get("upi_uri") else {}
                return True, d, f"Existing UPI payment {d['transaction_ref']} returned (status: {d['status']})."

        now_dt = datetime.now(timezone.utc)
        now = now_dt.isoformat()
        existing_active = conn.execute(
            """
            SELECT * FROM payments
            WHERE order_id = ? AND provider = 'UPI_DIRECT' AND status = 'PAYMENT_PENDING'
              AND expires_at > ?
            ORDER BY payment_id DESC LIMIT 1
            """,
            (order_id, now),
        ).fetchone()
        if existing_active:
            conn.rollback()
            d = dict(existing_active)
            d["vpa"] = vpa
            d["payee_name"] = payee_name
            d["app_links"] = build_upi_app_links(d["upi_uri"]) if d.get("upi_uri") else {}
            return True, d, f"Active UPI QR {d['transaction_ref']} ready for ₹{float(d['amount']):g}. Awaiting manager verification after payment."

        amount = round(float(order["final_total"] or order["subtotal"]), 2)
        if amount <= 0:
            conn.rollback()
            return False, {}, "Order amount must be greater than zero."

        ttl_min = int(get_setting("upi_payment_ttl_minutes", config.UPI_PAYMENT_TTL_MINUTES))
        expires_at = (now_dt + timedelta(minutes=max(2, ttl_min))).isoformat()
        tx_ref = _gen_tx_ref(f"AAS_O{order_id}")
        upi_uri = build_upi_uri(vpa, payee_name, amount, tx_ref, f"AAS Restaurant Order #{order_id}")

        cur = conn.execute(
            """
            INSERT INTO payments
            (order_id, thread_id, amount, currency, method, provider, transaction_ref, idempotency_key,
             status, is_sandbox, upi_uri, expires_at, metadata_json, created_at, updated_at)
            VALUES (?, ?, ?, 'INR', 'UPI_QR', 'UPI_DIRECT', ?, ?, 'PAYMENT_PENDING', 0, ?, ?, ?, ?, ?)
            """,
            (order_id, order["customer_thread_id"], amount, tx_ref, idempotency_key, upi_uri, expires_at, json.dumps({"vpa": vpa, "payee_name": payee_name}), now, now),
        )
        payment_id = cur.lastrowid
        conn.execute(
            "UPDATE orders SET payment_status = 'PAYMENT_PENDING', updated_at = ? WHERE order_id = ?",
            (now, order_id),
        )
        log_audit(actor, "UPI_QR_CREATED", "payment", payment_id, {"order_id": order_id, "amount": amount, "vpa": vpa, "tx_ref": tx_ref}, actor_role, conn=conn)
        conn.commit()

        row = dict(get_payments_for_order(order_id)[0])
        row["vpa"] = vpa
        row["payee_name"] = payee_name
        row["app_links"] = build_upi_app_links(upi_uri)
        return (
            True,
            row,
            f"Dynamic UPI QR generated for Order #{order_id}: ₹{amount:.2f} to {vpa} (Ref: {tx_ref}). "
            f"After paying, enter your 12-digit UTR — order becomes PAID only after manager verifies bank receipt.",
        )
    except Exception as e:
        conn.rollback()
        return False, {}, f"UPI QR error: {e}"
    finally:
        conn.close()


def submit_upi_utr_service(
    payment_id: int,
    utr_ref: str,
    thread_id: Optional[str] = None,
) -> tuple[bool, str]:
    """
    Record customer's claimed 12-digit numeric UPI UTR reference for manager verification.
    CRITICAL: Does NOT mark the payment or order as PAID, and rejects the restaurant's own order ref!
    """
    utr_clean = re.sub(r"\s+", "", str(utr_ref or "")).upper()
    if utr_clean.startswith("AAS") or utr_clean.startswith("CASH") or utr_clean.startswith("RZP"):
        return False, "That looks like the restaurant order reference, not your bank UTR. Enter the 12-digit numeric UTR/Ref No. from your GPay/PhonePe/Paytm receipt."
    if not re.fullmatch(r"\d{12}", utr_clean):
        return False, "Please enter a valid 12-digit numeric UPI UTR / Ref No. (found inside your GPay, PhonePe, Paytm, or BHIM payment receipt)."

    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        pay = conn.execute("SELECT * FROM payments WHERE payment_id = ?", (payment_id,)).fetchone()
        if not pay:
            conn.rollback()
            return False, "Payment not found."
        if utr_clean == re.sub(r"[^A-Z0-9]", "", (pay["transaction_ref"] or "").upper()):
            conn.rollback()
            return False, "You cannot submit the order reference ID as your UTR. Please enter the 12-digit UTR from your UPI app."
        if thread_id and pay["thread_id"] != thread_id:
            conn.rollback()
            return False, "Payment does not belong to your session."
        if pay["status"] == "PAID":
            conn.rollback()
            return False, "Payment is already verified as PAID."
        if pay["status"] == "PAYMENT_EXPIRED":
            conn.rollback()
            return False, "This UPI QR has expired. Please generate a fresh QR."

        # Prevent reusing the exact same UTR on another payment (fraud protection!)
        dup_utr = conn.execute(
            "SELECT payment_id, order_id FROM payments WHERE UPPER(utr_ref) = ? AND payment_id != ?",
            (utr_clean, payment_id),
        ).fetchone()
        if dup_utr:
            conn.rollback()
            return False, f"UTR '{utr_clean}' was already submitted on another order (#{dup_utr['order_id']}). Contact manager."

        conn.execute(
            "UPDATE payments SET utr_ref = ?, updated_at = ? WHERE payment_id = ?",
            (utr_clean, utc_now_iso(), payment_id),
        )
        log_audit(thread_id or "customer", "UPI_UTR_SUBMITTED", "payment", payment_id, {"order_id": pay["order_id"], "utr_ref": utr_clean, "verified": False}, "CUSTOMER", conn=conn)
        conn.commit()
        return True, f"UTR '{utr_clean}' submitted for verification! Order stays PAYMENT_PENDING until our manager confirms receipt in the bank account."
    finally:
        conn.close()


# ==================== MODE 2: CASH AT COUNTER ====================

def create_cash_at_counter_payment_service(
    order_id: int,
    thread_id: Optional[str] = None,
    actor: str = "customer",
    actor_role: str = "CUSTOMER",
) -> tuple[bool, dict, str]:
    """Mark an order as CASH_DUE_AT_COUNTER. Never marked PAID until staff collects cash!"""
    if not config.CASH_AT_COUNTER_ENABLED:
        return False, {}, "Cash at counter is currently disabled."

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
        if order["payment_status"] == "PAID":
            conn.rollback()
            return False, {}, f"Order #{order_id} is already PAID."

        existing = conn.execute(
            "SELECT * FROM payments WHERE order_id = ? AND provider = 'CASH_COUNTER' AND status = 'CASH_DUE_AT_COUNTER' ORDER BY payment_id DESC LIMIT 1",
            (order_id,),
        ).fetchone()
        if existing:
            conn.rollback()
            d = dict(existing)
            return True, d, f"Please visit the AAS Restaurant counter, share Order #{order_id}, and pay ₹{float(d['amount']):.2f} in cash."

        amount = round(float(order["final_total"] or order["subtotal"]), 2)
        now = utc_now_iso()
        tx_ref = _gen_tx_ref(f"CASH_O{order_id}")
        cur = conn.execute(
            """
            INSERT INTO payments
            (order_id, thread_id, amount, currency, method, provider, transaction_ref,
             status, is_sandbox, metadata_json, created_at, updated_at)
            VALUES (?, ?, ?, 'INR', 'CASH', 'CASH_COUNTER', ?, 'CASH_DUE_AT_COUNTER', 0, '{}', ?, ?)
            """,
            (order_id, order["customer_thread_id"], amount, tx_ref, now, now),
        )
        payment_id = cur.lastrowid
        conn.execute(
            "UPDATE orders SET payment_status = 'CASH_DUE_AT_COUNTER', updated_at = ? WHERE order_id = ?",
            (now, order_id),
        )
        log_audit(actor, "CASH_COUNTER_SELECTED", "payment", payment_id, {"order_id": order_id, "amount": amount, "tx_ref": tx_ref}, actor_role, conn=conn)
        conn.commit()
        row = dict(get_payments_for_order(order_id)[0])
        return True, row, f"Cash at counter selected for Order #{order_id} (Ref: {tx_ref}). Please visit the AAS Restaurant counter and pay ₹{amount:.2f} in cash."
    except Exception as e:
        conn.rollback()
        return False, {}, f"Error creating cash record: {e}"
    finally:
        conn.close()


# ==================== MODE 3: RAZORPAY GATEWAY (REAL AUTO-VERIFY & WEBHOOKS) ====================

def create_razorpay_order_service(
    order_id: int,
    thread_id: Optional[str] = None,
    actor: str = "customer",
    actor_role: str = "CUSTOMER",
) -> tuple[bool, dict, str]:
    """Create a real Razorpay Order server-side (amount strictly computed from DB in paise)."""
    if not config.RAZORPAY_ENABLED:
        return False, {}, "Razorpay gateway is not configured yet (set RAZORPAY_KEY_ID and RAZORPAY_KEY_SECRET)."

    conn = get_connection()
    try:
        order = conn.execute("SELECT * FROM orders WHERE order_id = ?", (order_id,)).fetchone()
        if not order:
            return False, {}, f"Order #{order_id} not found."
        if thread_id and order["customer_thread_id"] != thread_id and actor_role not in ("MANAGER", "ADMIN", "STAFF"):
            return False, {}, f"Order #{order_id} does not belong to your session."
        if order["status"] in ("CANCELLED", "REJECTED"):
            return False, {}, f"Cannot pay for a {order['status']} order."
        if order["payment_status"] == "PAID":
            return False, {}, f"Order #{order_id} is already PAID."
        amount = round(float(order["final_total"] or order["subtotal"]), 2)
    finally:
        conn.close()

    amount_paise = int(round(amount * 100))
    tx_ref = _gen_tx_ref(f"RZP_O{order_id}")
    try:
        resp = httpx.post(
            "https://api.razorpay.com/v1/orders",
            auth=(config.RAZORPAY_KEY_ID, config.RAZORPAY_KEY_SECRET),
            json={
                "amount": amount_paise,
                "currency": "INR",
                "receipt": tx_ref,
                "notes": {"order_id": str(order_id), "thread_id": order["customer_thread_id"]},
            },
            timeout=15.0,
        )
        if resp.status_code not in (200, 201):
            return False, {}, f"Razorpay order creation failed ({resp.status_code})."
        rp_order = resp.json()
    except Exception as e:
        return False, {}, f"Razorpay gateway unreachable: {e}"

    conn = get_connection()
    try:
        now = utc_now_iso()
        cur = conn.execute(
            """
            INSERT INTO payments
            (order_id, thread_id, amount, currency, method, provider, transaction_ref,
             gateway_order_id, status, is_sandbox, metadata_json, created_at, updated_at)
            VALUES (?, ?, ?, 'INR', 'RAZORPAY_UPI', 'RAZORPAY', ?, ?, 'PAYMENT_PENDING', 0, ?, ?, ?)
            """,
            (order_id, order["customer_thread_id"], amount, tx_ref, rp_order["id"], json.dumps({"rp_order_id": rp_order["id"]}), now, now),
        )
        payment_id = cur.lastrowid
        conn.execute("UPDATE orders SET payment_status = 'PAYMENT_PENDING', updated_at = ? WHERE order_id = ?", (now, order_id))
        log_audit(actor, "RAZORPAY_ORDER_CREATED", "payment", payment_id, {"order_id": order_id, "rp_order_id": rp_order["id"], "amount": amount}, actor_role, conn=conn)
        conn.commit()
        return True, {
            "payment_id": payment_id,
            "order_id": order_id,
            "razorpay_key_id": config.RAZORPAY_KEY_ID,  # PUBLIC key only — secret NEVER sent!
            "razorpay_order_id": rp_order["id"],
            "amount_paise": amount_paise,
            "amount": amount,
            "currency": "INR",
            "name": config.DEFAULT_SETTINGS["restaurant_name"],
        }, "Razorpay checkout order created."
    finally:
        conn.close()


def verify_razorpay_signature_service(rp_order_id: str, rp_payment_id: str, rp_signature: str) -> tuple[bool, str]:
    """Verify Razorpay checkout HMAC-SHA256 signature server-side."""
    if not config.RAZORPAY_ENABLED:
        return False, "Razorpay is not configured."
    expected = hmac.new(
        config.RAZORPAY_KEY_SECRET.encode("utf-8"),
        f"{rp_order_id}|{rp_payment_id}".encode("utf-8"),
        hashlib.sha256,
    ).hexdigest()
    if not hmac.compare_digest(expected, rp_signature or ""):
        return False, "Invalid payment signature. Verification failed."

    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        pay = conn.execute("SELECT * FROM payments WHERE gateway_order_id = ?", (rp_order_id,)).fetchone()
        if not pay:
            conn.rollback()
            return False, "Matching payment order not found."
        if pay["status"] == "PAID":
            conn.rollback()
            return True, "Payment already verified as PAID."
        now = utc_now_iso()
        conn.execute(
            "UPDATE payments SET status = 'PAID', gateway_payment_id = ?, verified_by = 'razorpay_hmac', verified_at = ?, updated_at = ? WHERE payment_id = ?",
            (rp_payment_id, now, now, pay["payment_id"]),
        )
        conn.execute("UPDATE orders SET payment_status = 'PAID', updated_at = ? WHERE order_id = ?", (now, pay["order_id"]))
        log_audit("razorpay_hmac", "RAZORPAY_PAYMENT_VERIFIED", "payment", pay["payment_id"], {"rp_payment_id": rp_payment_id, "order_id": pay["order_id"]}, "SYSTEM", conn=conn)
        conn.commit()
        return True, f"Payment {rp_payment_id} verified via Razorpay signature!"
    finally:
        conn.close()


def process_razorpay_webhook_service(raw_body: bytes, signature_header: str) -> tuple[bool, str]:
    """Verify X-Razorpay-Signature webhook HMAC and process events idempotently."""
    if not config.RAZORPAY_WEBHOOK_SECRET:
        return False, "RAZORPAY_WEBHOOK_SECRET not configured."
    expected = hmac.new(
        config.RAZORPAY_WEBHOOK_SECRET.encode("utf-8"),
        raw_body,
        hashlib.sha256,
    ).hexdigest()
    sig_valid = hmac.compare_digest(expected, signature_header or "")
    if not sig_valid:
        return False, "Invalid webhook signature."

    data = json.loads(raw_body.decode("utf-8"))
    event_type = data.get("event", "")
    event_id = data.get("id") or hashlib.sha256(raw_body).hexdigest()

    conn = get_connection()
    try:
        conn.execute("BEGIN IMMEDIATE")
        # Idempotent webhook deduplication
        dup = conn.execute("SELECT webhook_id FROM payment_webhooks WHERE event_id = ?", (event_id,)).fetchone()
        if dup:
            conn.rollback()
            return True, "Duplicate webhook ignored."
        now = utc_now_iso()
        conn.execute(
            "INSERT INTO payment_webhooks (provider, event_id, event_type, payload_json, signature_valid, processed_status, created_at) VALUES ('RAZORPAY', ?, ?, ?, 1, 'PROCESSING', ?)",
            (event_id, event_type, raw_body.decode("utf-8"), now),
        )

        if event_type == "payment.captured":
            ent = data.get("payload", {}).get("payment", {}).get("entity", {})
            rp_oid = ent.get("order_id", "")
            rp_pid = ent.get("id", "")
            pay = conn.execute("SELECT * FROM payments WHERE gateway_order_id = ?", (rp_oid,)).fetchone()
            if pay and pay["status"] != "PAID":
                conn.execute("UPDATE payments SET status = 'PAID', gateway_payment_id = ?, verified_by = 'razorpay_webhook', verified_at = ?, updated_at = ? WHERE payment_id = ?", (rp_pid, now, now, pay["payment_id"]))
                conn.execute("UPDATE orders SET payment_status = 'PAID', updated_at = ? WHERE order_id = ?", (now, pay["order_id"]))
                log_audit("razorpay_webhook", "PAYMENT_CAPTURED", "payment", pay["payment_id"], {"rp_payment_id": rp_pid}, "SYSTEM", conn=conn)
        elif event_type == "payment.failed":
            ent = data.get("payload", {}).get("payment", {}).get("entity", {})
            rp_oid = ent.get("order_id", "")
            pay = conn.execute("SELECT * FROM payments WHERE gateway_order_id = ?", (rp_oid,)).fetchone()
            if pay and pay["status"] != "PAID":
                conn.execute("UPDATE payments SET status = 'PAYMENT_FAILED', failure_reason = ?, updated_at = ? WHERE payment_id = ?", (ent.get("error_description", "Payment failed"), now, pay["payment_id"]))
                conn.execute("UPDATE orders SET payment_status = 'PAYMENT_FAILED', updated_at = ? WHERE order_id = ?", (now, pay["order_id"]))
        elif event_type == "refund.processed":
            ent = data.get("payload", {}).get("refund", {}).get("entity", {})
            rp_rid = ent.get("id", "")
            ref = conn.execute("SELECT * FROM refunds WHERE gateway_refund_id = ?", (rp_rid,)).fetchone()
            if ref and ref["status"] != "REFUNDED":
                conn.execute("UPDATE refunds SET status = 'REFUNDED', gateway_status = 'processed', updated_at = ? WHERE refund_id = ?", (now, ref["refund_id"]))
                captured, _ = _captured_paid_total(conn, ref["order_id"])
                total_ref = _successful_refunded_total(conn, ref["order_id"])
                new_ps = "REFUNDED" if total_ref >= captured else "PARTIALLY_REFUNDED"
                conn.execute("UPDATE orders SET payment_status = ?, updated_at = ? WHERE order_id = ?", (new_ps, now, ref["order_id"]))
        elif event_type == "refund.failed":
            ent = data.get("payload", {}).get("refund", {}).get("entity", {})
            rp_rid = ent.get("id", "")
            conn.execute("UPDATE refunds SET status = 'REFUND_FAILED', gateway_status = 'failed', updated_at = ? WHERE gateway_refund_id = ?", (now, rp_rid))

        conn.execute("UPDATE payment_webhooks SET processed_status = 'PROCESSED' WHERE event_id = ?", (event_id,))
        conn.commit()
        return True, f"Webhook {event_type} processed."
    except Exception as e:
        conn.rollback()
        return False, f"Webhook processing error: {e}"
    finally:
        conn.close()


# ==================== MODE 4: SANDBOX (DEV/TEST ONLY) ====================

def initiate_payment_service(
    order_id: int,
    thread_id: Optional[str] = None,
    method: str = "SANDBOX_CARD",
    idempotency_key: Optional[str] = None,
    simulate_outcome: str = "SUCCESS",
    actor: str = "customer",
    actor_role: str = "CUSTOMER",
) -> tuple[bool, dict, str]:
    """Clearly-labeled SANDBOX payment simulation (disabled in production)."""
    if config.APP_ENV == "production" or not config.SANDBOX_PAYMENTS:
        return False, {}, "Sandbox payments are disabled in production. Use UPI QR, Cash at Counter, or Razorpay."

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
            pay_status, order_pay_status, failure = "PAID", "PAID", ""
            msg = f"[SANDBOX] Payment {tx_ref} of ₹{amount:g} verified (NOT real money)."
        elif outcome == "TIMEOUT":
            pay_status, order_pay_status, failure = "PAYMENT_PENDING", "PAYMENT_PENDING", "Sandbox gateway timeout; awaiting reconciliation."
            msg = f"[SANDBOX] Payment {tx_ref} timed out (status: PAYMENT_PENDING)."
        else:
            pay_status, order_pay_status, failure = "PAYMENT_FAILED", "PAYMENT_FAILED", "Sandbox gateway declined transaction."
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
        conn.execute("UPDATE orders SET payment_status = ?, updated_at = ? WHERE order_id = ?", (order_pay_status, now, order_id))
        log_audit(actor, f"PAYMENT_{pay_status}", "payment", payment_id, {"order_id": order_id, "amount": amount, "tx_ref": tx_ref, "is_sandbox": True}, actor_role, conn=conn)
        conn.commit()
        return pay_status == "PAID", get_payments_for_order(order_id)[0], msg
    except Exception as e:
        conn.rollback()
        return False, {}, f"Payment error: {e}"
    finally:
        conn.close()


# ==================== REFUNDS & RECONCILIATION ====================

def _successful_refunded_total(conn, order_id: int) -> float:
    row = conn.execute("SELECT COALESCE(SUM(amount), 0) FROM refunds WHERE order_id = ? AND status = 'REFUNDED'", (order_id,)).fetchone()
    return round(float(row[0] or 0.0), 2)


def _captured_paid_total(conn, order_id: int) -> tuple[float, Optional[int]]:
    rows = conn.execute(
        "SELECT payment_id, amount FROM payments WHERE order_id = ? AND status IN ('PAID', 'PARTIALLY_REFUNDED') ORDER BY payment_id DESC",
        (order_id,),
    ).fetchall()
    total = round(sum(float(r["amount"]) for r in rows), 2)
    return total, (rows[0]["payment_id"] if rows else None)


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
            return False, {}, f"Refund amount ₹{amount:g} exceeds remaining refundable balance ₹{remaining_refundable:g}."

        pending_dup = conn.execute(
            "SELECT refund_id FROM refunds WHERE order_id = ? AND status = 'REFUND_PENDING' AND ABS(amount - ?) < 0.01",
            (order_id, amount),
        ).fetchone()
        if pending_dup:
            conn.rollback()
            return False, {}, f"A refund request (#{pending_dup['refund_id']}) for ₹{amount:g} on Order #{order_id} is already pending."

        pay_row = conn.execute("SELECT is_sandbox FROM payments WHERE payment_id = ?", (payment_id,)).fetchone()
        is_sbx = int(pay_row["is_sandbox"]) if pay_row else 0
        now = utc_now_iso()
        cur = conn.execute(
            """
            INSERT INTO refunds
            (payment_id, order_id, complaint_id, thread_id, amount, reason, status, idempotency_key, is_sandbox, requested_by, created_at, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, 'REFUND_PENDING', ?, ?, ?, ?, ?)
            """,
            (payment_id, order_id, complaint_id, order["customer_thread_id"], amount, reason, idempotency_key, is_sbx, requested_by, now, now),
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
            (refund_id, order["customer_thread_id"], amount, risk, f"Verify Order #{order_id} payment (₹{captured:g}) before approving ₹{amount:g} refund.", reason, json.dumps({"refund_id": refund_id, "order_id": order_id, "amount": amount}), requested_by, now),
        )
        log_audit(requested_by, "REFUND_REQUESTED", "refund", refund_id, {"order_id": order_id, "amount": amount, "reason": reason}, actor_role, conn=conn)
        conn.commit()
        return True, {"refund_id": refund_id, "order_id": order_id, "amount": amount, "status": "REFUND_PENDING"}, f"Refund request #{refund_id} for ₹{amount:g} submitted for manager approval."
    except Exception as e:
        conn.rollback()
        return False, {}, f"Database error requesting refund: {e}"
    finally:
        conn.close()


def _manager_daily_refund_total(conn, manager_username: str) -> float:
    today_prefix = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    row = conn.execute(
        "SELECT COALESCE(SUM(amount), 0) FROM refunds WHERE LOWER(approved_by) = LOWER(?) AND status = 'REFUNDED' AND updated_at LIKE ?",
        (manager_username, f"{today_prefix}%"),
    ).fetchone()
    return round(float(row[0] or 0.0), 2)


def _customer_recent_refund_count(conn, thread_id: str, days: int = 7) -> int:
    cutoff = (datetime.now(timezone.utc) - timedelta(days=days)).isoformat()
    row = conn.execute(
        "SELECT COUNT(*) FROM refunds WHERE thread_id = ? AND status IN ('REFUNDED', 'REFUND_PENDING') AND created_at >= ?",
        (thread_id, cutoff),
    ).fetchone()
    return int(row[0] or 0)


def decide_refund_service(
    refund_id: int,
    decision: str,
    manager_username: str,
    remarks: str = "",
    simulate_outcome: str = "SUCCESS",
    actor_role: str = "MANAGER",
) -> tuple[bool, str]:
    dec = (decision or "").strip().lower()
    if dec not in ("approve", "reject"):
        return False, "Decision must be 'approve' or 'reject'."

    role_upper = (actor_role or "MANAGER").upper()
    is_owner = role_upper == "ADMIN"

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
            conn.execute("UPDATE refunds SET status = 'REFUND_FAILED', approved_by = ?, failure_reason = ?, updated_at = ? WHERE refund_id = ?", (manager_username, remarks or "Rejected by manager", now, refund_id))
            conn.execute("UPDATE manager_approvals SET status = 'REJECTED', decided_by = ?, remarks = ?, decided_at = ? WHERE entity_type = 'refund' AND entity_id = ? AND status = 'PENDING'", (manager_username, remarks or "Rejected", now, refund_id))
            log_audit(manager_username, "REFUND_REJECTED", "refund", refund_id, {"remarks": remarks}, role_upper, conn=conn)
            conn.commit()
            return True, f"Refund #{refund_id} rejected."

        # ---- ANTI-THEFT & MAKER-CHECKER CONTROLS ----
        # 1. Self-approval block: a manager CANNOT approve a refund they themselves requested
        if not is_owner and str(ref["requested_by"] or "").lower() == str(manager_username or "").lower():
            conn.rollback()
            log_audit(manager_username, "SELF_APPROVAL_BLOCKED", "refund", refund_id, {"amount": ref["amount"]}, role_upper)
            return False, "Maker-checker policy: you cannot approve a refund you requested yourself. Ask the ADMIN (owner) to review it."

        # 2. High-value refund requires ADMIN (owner) approval
        owner_thresh = float(get_setting("owner_approval_refund_threshold", 500.0))
        if not is_owner and float(ref["amount"]) >= owner_thresh:
            conn.rollback()
            return False, f"Owner approval required: refunds >= ₹{owner_thresh:g} can only be approved by ADMIN."

        # 3. Manager daily refund cap (prevents draining cash drawer in one shift)
        daily_cap = float(get_setting("max_manager_daily_refund_total", 1000.0))
        already_approved_today = _manager_daily_refund_total(conn, manager_username)
        if not is_owner and (already_approved_today + float(ref["amount"])) > daily_cap:
            conn.rollback()
            log_audit(manager_username, "REFUND_CAP_BLOCKED", "refund", refund_id, {"already_today": already_approved_today, "requested": ref["amount"], "cap": daily_cap}, role_upper)
            return False, f"Daily manager refund cap reached (₹{already_approved_today:g} / ₹{daily_cap:g}). Escalate to ADMIN (owner)."

        # 4. Serial refunder check (escalates suspicious repeat refunders to owner)
        serial_limit = int(get_setting("serial_refunder_7d_limit", 2))
        recent_refs = _customer_recent_refund_count(conn, ref["thread_id"], days=7)
        if not is_owner and recent_refs > serial_limit and not ref["complaint_id"]:
            conn.rollback()
            return False, f"Serial refund alert ({recent_refs} refunds in 7 days for this customer). Only ADMIN (owner) can approve."

        captured, _ = _captured_paid_total(conn, ref["order_id"])
        already_refunded = _successful_refunded_total(conn, ref["order_id"])
        if float(ref["amount"]) > round(captured - already_refunded, 2):
            conn.rollback()
            return False, f"Over-refund blocked: remaining refundable balance is ₹{round(captured - already_refunded, 2):g}."

        pay_row = conn.execute("SELECT * FROM payments WHERE payment_id = ?", (ref["payment_id"],)).fetchone()
        provider = pay_row["provider"] if pay_row else "SANDBOX"

        # REAL Razorpay Refund API call — NEVER marks REFUNDED until Razorpay confirms 'processed'!
        if provider == "RAZORPAY" and config.RAZORPAY_ENABLED and pay_row and pay_row["gateway_payment_id"]:
            try:
                resp = httpx.post(
                    f"https://api.razorpay.com/v1/payments/{pay_row['gateway_payment_id']}/refund",
                    auth=(config.RAZORPAY_KEY_ID, config.RAZORPAY_KEY_SECRET),
                    json={"amount": int(round(float(ref["amount"]) * 100)), "notes": {"refund_id": str(refund_id), "reason": ref["reason"]}},
                    timeout=15.0,
                )
                if resp.status_code not in (200, 201):
                    conn.execute("UPDATE refunds SET status = 'REFUND_FAILED', approved_by = ?, failure_reason = ?, updated_at = ? WHERE refund_id = ?", (manager_username, f"Razorpay refund error {resp.status_code}", now, refund_id))
                    conn.commit()
                    return False, f"Razorpay refund API rejected request ({resp.status_code})."
                rp_ref = resp.json()
                gw_status = rp_ref.get("status", "pending")
                gw_id = rp_ref.get("id", "")
                if gw_status != "processed":
                    conn.execute("UPDATE refunds SET gateway_refund_id = ?, gateway_status = ?, approved_by = ?, updated_at = ? WHERE refund_id = ?", (gw_id, gw_status, manager_username, now, refund_id))
                    log_audit(manager_username, "RAZORPAY_REFUND_PENDING", "refund", refund_id, {"gateway_refund_id": gw_id, "gateway_status": gw_status}, "MANAGER", conn=conn)
                    conn.commit()
                    return True, f"Razorpay refund {gw_id} submitted (status: {gw_status}). Will become REFUNDED once Razorpay confirms via webhook."
                tx_ref = gw_id
            except Exception as e:
                conn.rollback()
                return False, f"Razorpay refund call failed: {e}"
        else:
            if (simulate_outcome or "SUCCESS").upper() == "FAIL":
                conn.execute("UPDATE refunds SET status = 'REFUND_FAILED', approved_by = ?, failure_reason = 'Refund execution failed', updated_at = ? WHERE refund_id = ?", (manager_username, now, refund_id))
                conn.commit()
                return False, f"Refund #{refund_id} failed."
            prefix = "MAN_REF" if provider in ("UPI_DIRECT", "CASH_COUNTER") else "SBX_REF"
            tx_ref = _gen_tx_ref(prefix)

        conn.execute("UPDATE refunds SET status = 'REFUNDED', transaction_ref = ?, approved_by = ?, gateway_status = 'processed', updated_at = ? WHERE refund_id = ?", (tx_ref, manager_username, now, refund_id))
        new_refunded_total = round(already_refunded + float(ref["amount"]), 2)
        new_pay_status = "REFUNDED" if new_refunded_total >= captured else "PARTIALLY_REFUNDED"
        conn.execute("UPDATE orders SET payment_status = ?, updated_at = ? WHERE order_id = ?", (new_pay_status, now, ref["order_id"]))
        conn.execute("UPDATE payments SET status = ?, updated_at = ? WHERE payment_id = ?", (new_pay_status, now, ref["payment_id"]))
        conn.execute("UPDATE manager_approvals SET status = 'APPROVED', decided_by = ?, remarks = ?, decided_at = ? WHERE entity_type = 'refund' AND entity_id = ? AND status = 'PENDING'", (manager_username, remarks or "Approved", now, refund_id))
        log_audit(manager_username, "REFUND_PROCESSED", "refund", refund_id, {"order_id": ref["order_id"], "amount": ref["amount"], "tx_ref": tx_ref, "provider": provider}, "MANAGER", conn=conn)
        conn.commit()
        note = " [Manager-verified manual refund via UPI/Cash]" if provider in ("UPI_DIRECT", "CASH_COUNTER") else (" [SANDBOX]" if provider == "SANDBOX" else "")
        return True, f"Refund #{refund_id} of ₹{ref['amount']:g} completed ({tx_ref}).{note} Order payment status: {new_pay_status}."
    except Exception as e:
        conn.rollback()
        return False, f"Database error processing refund: {e}"
    finally:
        conn.close()


def reconcile_payment_service(
    payment_id: int,
    final_status: str,
    manager_username: str,
    utr_ref: Optional[str] = None,
) -> tuple[bool, str]:
    """Authorized Manager/Staff verifies real bank receipt (UPI Direct) or cash collected at counter."""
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
        if pay["status"] not in ("PAYMENT_PENDING", "CASH_DUE_AT_COUNTER", "PAYMENT_EXPIRED"):
            conn.rollback()
            return False, f"Only pending/cash-due payments can be reconciled (current: {pay['status']})."
        now = utc_now_iso()
        new_utr = (utr_ref or pay["utr_ref"] or "").strip().upper()
        # Require a valid 12-digit numeric UTR when verifying a direct UPI payment as PAID (prevents blind/fake verification)
        if target == "PAID" and pay["provider"] == "UPI_DIRECT":
            if not re.fullmatch(r"\d{12}", new_utr):
                conn.rollback()
                return False, "A valid 12-digit numeric UTR is required to verify a UPI_DIRECT payment as PAID."
            dup_utr = conn.execute(
                "SELECT payment_id, order_id FROM payments WHERE utr_ref = ? AND payment_id != ? AND status = 'PAID'",
                (new_utr, payment_id),
            ).fetchone()
            if dup_utr:
                conn.rollback()
                return False, f"Duplicate UTR '{new_utr}' already used on verified Order #{dup_utr['order_id']}!"

        conn.execute(
            "UPDATE payments SET status = ?, utr_ref = ?, verified_by = ?, verified_at = ?, updated_at = ? WHERE payment_id = ?",
            (target, new_utr, manager_username, now, now, payment_id),
        )
        conn.execute("UPDATE orders SET payment_status = ?, updated_at = ? WHERE order_id = ?", (target, now, pay["order_id"]))
        log_audit(manager_username, f"PAYMENT_VERIFIED_{target}", "payment", payment_id, {"order_id": pay["order_id"], "provider": pay["provider"], "utr_ref": new_utr}, "MANAGER", conn=conn)
        conn.commit()
        return True, f"Payment #{payment_id} ({pay['provider']}) verified as {target}."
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
