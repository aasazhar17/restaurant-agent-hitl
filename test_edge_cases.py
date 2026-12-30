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


def test_hitl_security_and_thread_isolation():
    from tools import (
        create_order,
        get_menu,
        get_my_orders,
        get_order_status,
        modify_order,
        cancel_order,
        check_order_feasibility,
    )
    from graph import tools as agent_tools, reset_graph_memory
    from db import get_all_orders_db, partial_approve_order_db

    # 1. Customer-facing LLM must NEVER have update_order_status bound
    agent_tool_names = {t.name for t in agent_tools}
    assert "update_order_status" not in agent_tool_names, "LLM must not self-approve orders!"
    assert "get_menu" in agent_tool_names
    assert "get_my_orders" in agent_tool_names

    # 2. Internal feasibility check inside create_order blocks over-stock bypass
    reset_db_db()
    overstock = create_order.invoke(
        {"items_json": '[{"name": "Mango Shake", "qty": 99}]'},
        config={"configurable": {"thread_id": "owner_1"}}
    )
    assert "INFEASIBLE" in overstock
    assert len(get_all_orders_db()) == 0

    # 3. Duplicate items merge cleanly and compute exact total (2+1 Veg Burger = 3 * 149 = 447)
    res_ok = create_order.invoke(
        {"items_json": '[{"name": "Veg Burger", "qty": 2}, {"name": "burger", "qty": 1}]'},
        config={"configurable": {"thread_id": "owner_1"}}
    )
    assert "Total: ₹447" in res_ok, res_ok
    orders = get_all_orders_db()
    assert len(orders) == 1
    assert orders[0]["total_price"] == 447.0
    assert orders[0]["items"] == [{"name": "Veg Burger", "qty": 3}]
    oid = orders[0]["order_id"]

    # 4. Thread isolation: another session cannot read, modify, or cancel owner_1's order
    other_cfg = {"configurable": {"thread_id": "intruder_2"}}
    owner_cfg = {"configurable": {"thread_id": "owner_1"}}
    assert "does not belong" in get_order_status.invoke({"order_id": oid}, config=other_cfg)
    assert "does not belong" in modify_order.invoke(
        {"order_id": oid, "new_items_json": '[{"name": "Coca-Cola", "qty": 1}]'},
        config=other_cfg
    )
    assert "does not belong" in cancel_order.invoke({"order_id": oid}, config=other_cfg)
    assert "does not belong" in check_order_feasibility.invoke(
        {"items_json": '[{"name": "Coca-Cola", "qty": 1}]', "order_id": oid},
        config=other_cfg
    )

    # 5. get_my_orders & get_menu return real data with INR prices
    assert "₹447" in get_my_orders.invoke({}, config=owner_cfg)
    assert "not placed any orders" in get_my_orders.invoke({}, config=other_cfg)
    menu_out = get_menu.invoke({})
    assert "Margherita Pizza" in menu_out and "₹299" in menu_out

    # 6. Partial approval note has no leading space when manager note is blank
    oid2 = get_all_orders_db()[0]["order_id"]
    create_order.invoke(
        {"items_json": '[{"name": "Veg Burger", "qty": 1}, {"name": "Coca-Cola", "qty": 1}]'},
        config=owner_cfg
    )
    oid_partial = get_all_orders_db()[0]["order_id"]
    assert oid_partial != oid2
    ok, msg = partial_approve_order_db(oid_partial, ["Veg Burger"], "")
    assert ok, msg
    assert not get_all_orders_db()[0]["manager_note"].startswith(" ")

    # 7. reset_graph_memory runs cleanly
    reset_graph_memory()


def test_menu_questions_skip_clarification():
    assert get_clarification_prompt("Do you have pizza?") is None
    assert get_clarification_prompt("What burgers are on the menu?") is None
    assert get_clarification_prompt("How much is a shake?") is None


def run_edge_cases():
    test_clarification_for_generic_menu_requests()
    test_specific_menu_request_does_not_need_clarification()
    test_mixed_specific_and_generic_request_asks_for_missing_details()
    test_non_order_queries_skip_clarification()
    test_menu_questions_skip_clarification()
    test_specific_order_can_be_created_for_manager_approval()
    test_negative_and_duplicate_quantity_validation()
    test_hitl_security_and_thread_isolation()
    print("All edge-case checks passed.")


if __name__ == "__main__":
    run_edge_cases()
