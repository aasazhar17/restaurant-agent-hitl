"""Automated verification for Direct UPI QR (mohammadali8587@sbi), UTR fraud protection, Cash at Counter, and Razorpay webhooks."""
import hashlib
import hmac
import json
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

import config
import server
from db import get_connection, get_order_by_id, reset_db_db
from graph import reset_graph_memory
from security import rate_limiter
from services.orders import create_order_service
from services.payments import expire_stale_upi_payments


def run_payment_tests():
    print("=== RUNNING UPI QR, CASH AT COUNTER & RAZORPAY WEBHOOK TESTS ===")
    reset_db_db()
    reset_graph_memory()
    rate_limiter.reset()

    client = TestClient(server.app)
    anon = TestClient(server.app)

    def login(u, p):
        r = client.post("/auth/login", json={"username": u, "password": p})
        assert r.status_code == 200, r.text
        client.cookies.clear()
        return {"Authorization": f"Bearer {r.json()['token']}"}

    admin_hdr = login(config.BOOTSTRAP_ADMIN_USER, config.BOOTSTRAP_ADMIN_PASS)
    mgr_hdr = login(config.BOOTSTRAP_MANAGER_USER, config.BOOTSTRAP_MANAGER_PASS)
    staff_hdr = login(config.BOOTSTRAP_STAFF_USER, config.BOOTSTRAP_STAFF_PASS)

    # 1. Public payment config exposes UPI ID, never secrets
    cfg = anon.get("/payments/config")
    assert cfg.status_code == 200
    cfg_data = cfg.json()
    assert cfg_data["upi_vpa"] == "mohammadali8587@sbi", cfg_data
    assert "secret" not in json.dumps(cfg_data).lower()
    print("[PASS] Public payment config safe (mohammadali8587@sbi, zero secrets)")

    # 2. Create order (2 Veg Burgers = 298 + 5% tax 14.9 = 312.90)
    ok, o1, _ = create_order_service("upi_cust_1", [{"name": "Veg Burger", "qty": 2}])
    assert ok and o1["final_total"] == 312.9

    # 3. Generate Dynamic UPI QR
    r_upi = anon.post("/payments/upi-direct", json={"order_id": o1["order_id"], "thread_id": "upi_cust_1"})
    assert r_upi.status_code == 200, r_upi.text
    p1 = r_upi.json()["payment"]
    assert p1["status"] == "PAYMENT_PENDING"
    assert "pa=mohammadali8587%40sbi" in p1["upi_uri"]
    assert "am=312.90" in p1["upi_uri"]
    assert all(k in r_upi.json()["app_links"] for k in ("upi", "gpay", "phonepe", "paytm", "bhim"))

    # Duplicate call reuses active QR
    r_upi_dup = anon.post("/payments/upi-direct", json={"order_id": o1["order_id"], "thread_id": "upi_cust_1"})
    assert r_upi_dup.json()["payment"]["payment_id"] == p1["payment_id"]

    # QR SVG endpoint returns real SVG
    r_qr = anon.get(r_upi.json()["qr_url"])
    assert r_qr.status_code == 200
    assert "image/svg+xml" in r_qr.headers["content-type"]
    assert "<svg" in r_qr.text
    print("[PASS] Dynamic UPI QR SVG + GPay/PhonePe/Paytm/BHIM deep links + dedup")

    # 4. Reject order ref pasted as UTR; accept real 12-digit numeric UTR WITHOUT marking PAID
    r_utr_bad = anon.post("/payments/upi-utr", json={"payment_id": p1["payment_id"], "utr_ref": p1["transaction_ref"], "thread_id": "upi_cust_1"})
    assert r_utr_bad.status_code == 400 and "order reference" in r_utr_bad.json()["detail"].lower()
    r_utr_short = anon.post("/payments/upi-utr", json={"payment_id": p1["payment_id"], "utr_ref": "AASO12345678", "thread_id": "upi_cust_1"})
    assert r_utr_short.status_code == 400
    r_utr = anon.post("/payments/upi-utr", json={"payment_id": p1["payment_id"], "utr_ref": "432198765432", "thread_id": "upi_cust_1"})
    assert r_utr.status_code == 200
    assert get_order_by_id(o1["order_id"])["payment_status"] == "PAYMENT_PENDING", "UTR must NOT auto-mark PAID!"

    # Reusing same UTR on another order is blocked!
    ok2, o2, _ = create_order_service("upi_cust_2", [{"name": "Coca-Cola", "qty": 1}])
    assert ok2
    p2 = anon.post("/payments/upi-direct", json={"order_id": o2["order_id"], "thread_id": "upi_cust_2"}).json()["payment"]
    r_utr_reuse = anon.post("/payments/upi-utr", json={"payment_id": p2["payment_id"], "utr_ref": "432198765432", "thread_id": "upi_cust_2"})
    assert r_utr_reuse.status_code == 400 and "already submitted" in r_utr_reuse.json()["detail"].lower()
    print("[PASS] UTR recorded without auto-PAID & duplicate UTR fraud blocked")

    # 5. RBAC: anon & STAFF cannot verify UPI_DIRECT; MANAGER CAN!
    assert anon.post(f"/payments/{p1['payment_id']}/reconcile", json={"final_status": "PAID"}).status_code == 401
    assert client.post(f"/payments/{p1['payment_id']}/reconcile", json={"final_status": "PAID"}, headers=staff_hdr).status_code == 403
    assert client.post(f"/payments/{p1['payment_id']}/reconcile", json={"final_status": "PAID"}, headers=mgr_hdr).status_code == 200
    assert get_order_by_id(o1["order_id"])["payment_status"] == "PAID"
    print("[PASS] Only Manager/Admin can verify UPI bank credit (STAFF blocked 403)")

    # 6. UPI QR expiry
    conn = get_connection()
    past = (datetime.now(timezone.utc) - timedelta(minutes=2)).isoformat()
    conn.execute("UPDATE payments SET expires_at = ? WHERE payment_id = ?", (past, p2["payment_id"]))
    conn.commit()
    conn.close()
    assert expire_stale_upi_payments() == 1
    assert get_order_by_id(o2["order_id"])["payment_status"] == "PAYMENT_EXPIRED"
    print("[PASS] Expired UPI QR moves cleanly to PAYMENT_EXPIRED")

    # 7. Cash at Counter workflow (STAFF allowed to mark collected!)
    ok3, o3, _ = create_order_service("cash_cust", [{"name": "French Fries", "qty": 1}])
    r_cash = anon.post("/payments/cash", json={"order_id": o3["order_id"], "thread_id": "cash_cust"})
    assert r_cash.status_code == 200
    pc = r_cash.json()["payment"]
    assert get_order_by_id(o3["order_id"])["payment_status"] == "CASH_DUE_AT_COUNTER"
    assert client.post(f"/payments/{pc['payment_id']}/reconcile", json={"final_status": "PAID"}, headers=staff_hdr).status_code == 200
    assert get_order_by_id(o3["order_id"])["payment_status"] == "PAID"
    print("[PASS] Cash at Counter flow + Staff collection verified")

    # 8. Razorpay Webhook HMAC verification & idempotent deduplication
    orig_secret = config.RAZORPAY_WEBHOOK_SECRET
    config.RAZORPAY_WEBHOOK_SECRET = "test_wh_secret_123"
    try:
        ok4, o4, _ = create_order_service("rzp_cust", [{"name": "Margherita Pizza", "qty": 1}])
        conn = get_connection()
        conn.execute(
            """
            INSERT INTO payments (order_id, thread_id, amount, currency, method, provider, transaction_ref, gateway_order_id, status, is_sandbox, created_at, updated_at)
            VALUES (?, 'rzp_cust', ?, 'INR', 'RAZORPAY_UPI', 'RAZORPAY', 'RZP_TEST_1', 'order_RP123', 'PAYMENT_PENDING', 0, ?, ?)
            """,
            (o4["order_id"], o4["final_total"], datetime.now(timezone.utc).isoformat(), datetime.now(timezone.utc).isoformat()),
        )
        conn.commit()
        conn.close()

        payload = json.dumps({
            "id": "evt_test_001",
            "event": "payment.captured",
            "payload": {"payment": {"entity": {"id": "pay_RP999", "order_id": "order_RP123"}}},
        }).encode("utf-8")

        # Invalid signature rejected
        assert anon.post("/webhooks/razorpay", content=payload, headers={"X-Razorpay-Signature": "bad_sig", "Content-Type": "application/json"}).status_code == 400
        # Valid signature accepted
        good_sig = hmac.new(b"test_wh_secret_123", payload, hashlib.sha256).hexdigest()
        r_wh1 = anon.post("/webhooks/razorpay", content=payload, headers={"X-Razorpay-Signature": good_sig, "Content-Type": "application/json"})
        assert r_wh1.status_code == 200
        assert get_order_by_id(o4["order_id"])["payment_status"] == "PAID"
        # Replay ignored idempotently
        r_wh2 = anon.post("/webhooks/razorpay", content=payload, headers={"X-Razorpay-Signature": good_sig, "Content-Type": "application/json"})
        assert r_wh2.status_code == 200 and "duplicate" in r_wh2.json()["message"].lower()
        print("[PASS] Razorpay HMAC webhook verified & duplicate replay ignored")
    finally:
        config.RAZORPAY_WEBHOOK_SECRET = orig_secret

    # Clean reset
    assert client.post("/reset", headers=admin_hdr).status_code == 200
    print("\n=== ALL UPI, CASH & RAZORPAY PAYMENT TESTS PASSED! ===")


if __name__ == "__main__":
    run_payment_tests()
