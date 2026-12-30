# test_edge_cases.py
from db import reset_db_db, get_item_by_name
from tools import create_order
from graph import get_clarification_prompt


def test_clarification_for_generic_menu_requests():
    prompt = get_clarification_prompt("I want pizza")
    assert prompt is not None
    assert "Margherita Pizza" in prompt
    assert "Pepperoni Pizza" in prompt
    assert "flavor" in prompt.lower() or "quantity" in prompt.lower()


def test_specific_menu_request_does_not_need_clarification():
    prompt = get_clarification_prompt("I want 2 Margherita Pizza")
    assert prompt is None


def test_mixed_specific_and_generic_request_asks_for_missing_details():
    prompt = get_clarification_prompt("I want 2 Margherita Pizza and 1 coke")
    assert prompt is not None
    assert "flavor" in prompt.lower() or "drink" in prompt.lower()


def test_specific_order_can_be_created_for_manager_approval():
    reset_db_db()
    result = create_order.invoke(
        {"items_json": '[{"name": "Margherita Pizza", "qty": 1}]'},
        config={"configurable": {"thread_id": "manager-test"}}
    )
    assert "Order created with ID" in result
    assert "PENDING_APPROVAL" in result
    assert get_item_by_name("Margherita Pizza") is not None


def test_non_order_queries_skip_clarification():
    assert get_clarification_prompt("What is the status of my pizza order?") is None
    assert get_clarification_prompt("Cancel my burger order") is None
    assert get_clarification_prompt("Please modify order #1 to add 1 Veg Burger") is None


def test_negative_and_duplicate_quantity_validation():
    from tools import check_item_availability, check_order_feasibility, create_order, modify_order, update_order_status
    from db import get_all_orders_db

    reset_db_db()
    assert "UNAVAILABLE" in check_item_availability.invoke({"item_name": "Veg Burger", "qty": -2})
    assert "INFEASIBLE" in check_order_feasibility.invoke({
        "items_json": '[{"name": "Mango Shake", "qty": 4}, {"name": "Mango Shake", "qty": 4}]'
    })
    assert "Error creating order" in create_order.invoke(
        {"items_json": '[{"name": "Veg Burger", "qty": 0}]'},
        config={"configurable": {"thread_id": "validation-test"}}
    )
    assert len(get_all_orders_db()) == 0

    # Approve an order and ensure rejecting it afterwards is blocked
    create_order.invoke(
        {"items_json": '[{"name": "Mango Shake", "qty": 2}]'},
        config={"configurable": {"thread_id": "validation-test"}}
    )
    order_id = get_all_orders_db()[0]["order_id"]
    assert "APPROVED" in update_order_status.invoke({"order_id": order_id, "decision": "approve"})
    reject_res = update_order_status.invoke({"order_id": order_id, "decision": "reject"})
    assert "Rejection failed" in reject_res

    # Failed modify should not crash or report success
    mod_res = modify_order.invoke({
        "order_id": order_id,
        "new_items_json": '[{"name": "Mango Shake", "qty": 10}]'
    })
    assert "Error modifying order" in mod_res


def run_edge_cases():
    test_clarification_for_generic_menu_requests()
    test_specific_menu_request_does_not_need_clarification()
    test_mixed_specific_and_generic_request_asks_for_missing_details()
    test_non_order_queries_skip_clarification()
    test_specific_order_can_be_created_for_manager_approval()
    test_negative_and_duplicate_quantity_validation()
    print("All edge-case checks passed.")


if __name__ == "__main__":
    run_edge_cases()
