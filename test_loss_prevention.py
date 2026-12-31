"""Automated verification for Anti-Theft, Maker-Checker, Caps, Cash Drawer & Loss Prevention controls."""
import config
from db import get_item_by_name, reset_db_db
from graph import reset_graph_memory
from services.analytics import decide_generic_approval_service, get_dashboard_analytics
from services.inventory import record_waste_service, request_stock_adjustment_service
from services.orders import (
    apply_manual_discount_service,
    approve_order_service,
    create_order_service,
    transition_order_status_service,
)
from services.payments import (
    create_cash_at_counter_payment_service,
    create_upi_direct_payment_service,
    decide_refund_service,
    reconcile_payment_service,
    request_refund_service,
)


def run_loss_prevention_tests():
    print("=== RUNNING ANTI-THEFT & LOSS PREVENTION TESTS ===")
    reset_db_db()
    reset_graph_memory()

    # 1. Manager cannot self-approve own refund; ADMIN can!
    ok, o1, _ = create_order_service("lp_c1", [{"name": "Pepperoni Pizza", "qty": 2}])  # 798 + 5% = 837.90
    assert ok and approve_order_service(o1["order_id"])[0]
    ok_cash, p1, _ = create_cash_at_counter_payment_service(o1["order_id"], thread_id="lp_c1")
    assert ok_cash and reconcile_payment_service(p1["payment_id"], "PAID", "staff")[0]

    ok_r1, r1, _ = request_refund_service(o1["order_id"], 200, "Self refund attempt", requested_by="manager", actor_role="MANAGER")
    assert ok_r1
    ok_self, msg_self = decide_refund_service(r1["refund_id"], "approve", "manager", actor_role="MANAGER")
    assert not ok_self and "maker-checker" in msg_self.lower(), msg_self
    ok_own, _ = decide_refund_service(r1["refund_id"], "approve", "admin", actor_role="ADMIN")
    assert ok_own
    print("[PASS] Maker-checker: Manager cannot approve own refund; ADMIN can")

    # 2. High-value refund (>= ₹500) blocked for MANAGER; allowed for ADMIN
    ok_r2, r2, msg_r2 = request_refund_service(o1["order_id"], 550, "Big refund", thread_id="lp_c1", requested_by="lp_c1", actor_role="CUSTOMER")
    assert ok_r2, msg_r2
    ok_hv, msg_hv = decide_refund_service(r2["refund_id"], "approve", "manager", actor_role="MANAGER")
    assert not ok_hv and "owner" in msg_hv.lower(), msg_hv
    ok_hv_adm, _ = decide_refund_service(r2["refund_id"], "approve", "admin", actor_role="ADMIN")
    assert ok_hv_adm
    print("[PASS] High-value refund (>= ₹500) requires ADMIN (owner)")

    # 3. Manager daily refund cap (₹1000/day)
    ok_b, o_big, _ = create_order_service("lp_c2", [{"name": "Pepperoni Pizza", "qty": 4}])
    assert ok_b and approve_order_service(o_big["order_id"])[0]
    _, p_big, _ = create_cash_at_counter_payment_service(o_big["order_id"], thread_id="lp_c2")
    assert reconcile_payment_service(p_big["payment_id"], "PAID", "staff")[0]
    for idx in range(3):
        _, rx, _ = request_refund_service(o_big["order_id"], 400, f"Refund {idx}", requested_by="lp_c2", actor_role="CUSTOMER")
        ok_d, msg_d = decide_refund_service(rx["refund_id"], "approve", "manager", actor_role="MANAGER")
        if idx < 2:
            assert ok_d, msg_d
        else:
            # 3rd would be 1200 > 1000 daily cap!
            assert not ok_d and ("cap" in msg_d.lower() or "serial" in msg_d.lower()), msg_d
    print("[PASS] Manager daily refund cap & serial refunder guard enforced")

    # 4. Manager cannot self-approve own stock adjustment
    ok_sa, sa, _ = request_stock_adjustment_service(get_item_by_name("Veg Burger")["item_id"], -3, "Missing", "manager", "MANAGER")
    assert ok_sa
    ok_sa_self, msg_sa = decide_generic_approval_service(sa["approval_id"], "approve", "manager", actor_role="MANAGER")
    assert not ok_sa_self and "maker-checker" in msg_sa.lower()
    print("[PASS] Maker-checker: Manager cannot approve own stock adjustment")

    # 5. Staff/Kitchen waste write-off > 2 units escalated (prevents eating stock & marking waste)
    ok_w, msg_w = record_waste_service(get_item_by_name("Veg Burger")["item_id"], 4, "Burnt", "kitchen", "KITCHEN")
    assert not ok_w and "escalated" in msg_w.lower()
    assert get_item_by_name("Veg Burger")["available_qty"] == 15
    print("[PASS] Excessive kitchen waste write-off (>2 units) blocked & escalated")

    # 6. Blind UPI verification without 12-digit UTR blocked
    _, o_upi, _ = create_order_service("lp_c3", [{"name": "Coca-Cola", "qty": 1}])
    _, p_upi, _ = create_upi_direct_payment_service(o_upi["order_id"], thread_id="lp_c3")
    ok_blind, msg_blind = reconcile_payment_service(p_upi["payment_id"], "PAID", "manager")
    assert not ok_blind and "12-digit" in msg_blind.lower(), msg_blind
    ok_ok, _ = reconcile_payment_service(p_upi["payment_id"], "PAID", "manager", utr_ref="987654321012")
    assert ok_ok
    print("[PASS] Blind UPI verification blocked without valid 12-digit UTR")

    # 7. Daily manager discount cap (₹500)
    ok_disc, o_disc, err_disc = create_order_service("lp_c4", [{"name": "Margherita Pizza", "qty": 8}])  # subtotal 2392
    assert ok_disc, err_disc
    assert apply_manual_discount_service(o_disc["order_id"], 450, "VIP", "manager", "MANAGER")[0]
    ok_d_cap, msg_d_cap = apply_manual_discount_service(o_disc["order_id"], 100, "More", "manager", "MANAGER")
    assert not ok_d_cap and "cap" in msg_d_cap.lower(), msg_d_cap
    print("[PASS] Manager daily discount cap enforced")

    # 8. Unpaid Food Released Alert + Cash Drawer Reconciliation accuracy
    _, o_unp, _ = create_order_service("lp_unpaid", [{"name": "French Fries", "qty": 1}])
    assert approve_order_service(o_unp["order_id"])[0]
    assert transition_order_status_service(o_unp["order_id"], "DELIVERED")[0]
    an = get_dashboard_analytics()
    assert an["unpaid_food_released_count"] >= 1
    assert any("UNPAID FOOD RELEASED" in a["message"] for a in an["suspicious_alerts"])
    assert an["expected_cash_drawer"] == round(an["cash_collected_today"] - an["cash_refunded_today"], 2)
    assert len(an["cash_by_staff"]) >= 1 and an["cash_by_staff"][0]["staff"] == "staff"
    print(f"[PASS] Cash drawer reconciled (₹{an['expected_cash_drawer']}) + Unpaid food release alert fired")

    reset_db_db()
    reset_graph_memory()
    print("\n=== ALL ANTI-THEFT & LOSS PREVENTION TESTS PASSED! ===")


if __name__ == "__main__":
    run_loss_prevention_tests()
