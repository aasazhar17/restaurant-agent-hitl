from langchain_core.tools import tool
from langchain_core.runnables import RunnableConfig
from typing import Optional
import json
from db import (
    get_item_by_name, 
    get_menu_items_db,
    create_order_db, 
    get_order_by_id,
    get_orders_by_thread_db,
    reject_order_db,
    approve_order_and_deduct_stock_db,
    modify_order_in_db,
    cancel_order_db
)


def _resolve_item_name(item_name: str) -> str:
    resolved_item = get_item_by_name(item_name)
    return resolved_item['name'] if resolved_item else item_name


def _validate_and_resolve_items(items):
    """Validate items list, resolve names against the active menu, and merge duplicates."""
    if not isinstance(items, list) or not items:
        return None, "Order must contain at least one item."
    merged = {}
    for item in items:
        if not isinstance(item, dict) or 'name' not in item or 'qty' not in item:
            return None, "Each item must be an object with 'name' and 'qty'."
        raw_name = str(item['name']).strip()
        qty = item['qty']
        if not raw_name:
            return None, "Item name cannot be empty."
        if isinstance(qty, bool) or not isinstance(qty, int) or qty <= 0:
            return None, f"Quantity for '{raw_name}' must be a positive whole number."
        resolved_name = _resolve_item_name(raw_name)
        key = resolved_name.lower()
        if key in merged:
            merged[key]["qty"] += qty
        else:
            merged[key] = {"name": resolved_name, "qty": qty}
    return list(merged.values()), None


def _get_thread_id(config: Optional[RunnableConfig]) -> Optional[str]:
    if not config:
        return None
    return config.get("configurable", {}).get("thread_id")


def _check_feasibility_internal(resolved_items, order_id: Optional[int] = None, thread_id: Optional[str] = None):
    """Validate that resolved_items exist on the active menu and fit within available stock."""
    restored_stock = {}
    if order_id is not None:
        order = get_order_by_id(order_id)
        if not order:
            return False, f"Order #{order_id} not found."
        if thread_id and order.get("customer_thread_id") != thread_id:
            return False, f"Order #{order_id} does not belong to your session."
        if order.get("status") in ("DELIVERED", "CANCELLED"):
            return False, f"Order #{order_id} is already {order['status']} and cannot be modified."
        if order.get("status") == "APPROVED":
            for item in order['items']:
                key = item['name'].lower()
                restored_stock[key] = restored_stock.get(key, 0) + item['qty']

    for entry in resolved_items:
        name = entry['name']
        qty = entry['qty']
        db_item = get_item_by_name(name)
        if not db_item:
            return False, f"'{name}' is not on the menu."
        extra = restored_stock.get(db_item['name'].lower(), 0)
        available = db_item['available_qty'] + extra
        if available < qty:
            return False, f"Only {available} '{db_item['name']}' left in stock."
    return True, "FEASIBLE"


def _format_order_total(items):
    """Calculate exact total price in INR from live menu prices."""
    total = 0.0
    parts = []
    for item in items:
        db_item = get_item_by_name(item['name'])
        qty = item['qty']
        if db_item:
            price = db_item['price']
            line_total = price * qty
            total += line_total
            parts.append(f"{db_item['name']} x{qty} (₹{line_total:g})")
        else:
            parts.append(f"{item['name']} x{qty}")
    return ", ".join(parts), total


@tool
def get_menu() -> str:
    """
    Fetch the live restaurant menu with exact item names, prices (INR), and available stock.
    """
    items = get_menu_items_db()
    if not items:
        return "The menu is currently empty."
    lines = [
        f"- {item['name']}: ₹{item['price']:g} ({item['available_qty']} in stock)"
        for item in items
    ]
    return "Current Live Menu:\n" + "\n".join(lines)


@tool
def check_item_availability(item_name: str, qty: int) -> str:
    """
    Check if a single item is available in the requested quantity.
    Input: item_name (str), qty (int)
    """
    if isinstance(qty, bool) or not isinstance(qty, int) or qty <= 0:
        return "UNAVAILABLE: Quantity must be a positive whole number."
    resolved_name = _resolve_item_name(item_name)
    db_item = get_item_by_name(resolved_name)
    if not db_item:
        return f"UNAVAILABLE: {item_name} is not on the menu."
    avail = db_item['available_qty']
    if avail < qty:
        return f"UNAVAILABLE: Only {avail} of {db_item['name']} available in stock."
    return f"AVAILABLE: {db_item['name']} is in stock with {avail} units available."

@tool
def check_order_feasibility(items_json: str, order_id: Optional[int] = None, config: RunnableConfig = None) -> str:
    """
    Check if the entire cart is feasible against live inventory.
    Input: items_json (JSON string of list like [{"name": "Veg Burger", "qty": 2}])
    Optional: order_id (int) if checking feasibility for modifying an existing order.
    """
    try:
        raw_items = json.loads(items_json)
        items, validation_err = _validate_and_resolve_items(raw_items)
        if validation_err:
            return f"INFEASIBLE: {validation_err}"
        thread_id = _get_thread_id(config)
        ok, msg = _check_feasibility_internal(items, order_id=order_id, thread_id=thread_id)
        if not ok:
            return f"INFEASIBLE: {msg}"
        return "FEASIBLE: Order is feasible and can be sent for approval."
    except Exception as e:
        return f"Error checking feasibility: {str(e)}"

@tool
def create_order(items_json: str, config: RunnableConfig) -> str:
    """
    Creates a new order with status PENDING_APPROVAL.
    Validates menu items and live stock feasibility before creating the order.
    Input: items_json (JSON string of list like [{"name": "Veg Burger", "qty": 2}])
    """
    try:
        thread_id = _get_thread_id(config) or "default_thread"
        raw_items = json.loads(items_json)
        resolved_items, validation_err = _validate_and_resolve_items(raw_items)
        if validation_err:
            return f"Error creating order: {validation_err}"
        ok, msg = _check_feasibility_internal(resolved_items)
        if not ok:
            return f"Error creating order: INFEASIBLE - {msg}"
        order_id = create_order_db(thread_id, resolved_items)
        summary, total = _format_order_total(resolved_items)
        return (
            f"Order created with ID: {order_id}. Status: PENDING_APPROVAL. "
            f"Items: {summary}. Total: ₹{total:g}. Waiting for manager approval."
        )
    except Exception as e:
        return f"Error creating order: {str(e)}"

@tool
def get_my_orders(config: RunnableConfig) -> str:
    """
    Fetch all orders belonging to the current customer session (newest first),
    including order IDs, statuses, items, exact INR totals, and manager notes.
    """
    thread_id = _get_thread_id(config) or "default_thread"
    orders = get_orders_by_thread_db(thread_id)
    if not orders:
        return "You have not placed any orders in this session yet."
    lines = []
    for order in orders:
        summary, total = _format_order_total(order['items'])
        note = order.get('manager_note', '') or 'None'
        lines.append(
            f"- Order #{order['order_id']}: Status = {order['status']}, "
            f"Items = {summary}, Total = ₹{total:g}, Manager Note = '{note}'"
        )
    return "Your Orders:\n" + "\n".join(lines)

@tool
def get_order_status(order_id: int, config: RunnableConfig = None) -> str:
    """
    Fetch the current status of an order belonging to the current customer session.
    Input: order_id (int)
    """
    order = get_order_by_id(order_id)
    if not order:
        return f"Order #{order_id} not found."
    thread_id = _get_thread_id(config)
    if thread_id and order.get("customer_thread_id") != thread_id:
        return f"Order #{order_id} does not belong to your session."
    summary, total = _format_order_total(order['items'])
    return (
        f"Order #{order_id}: Status = {order['status']}. "
        f"Items = {summary}. Total = ₹{total:g}. "
        f"Manager Note = '{order.get('manager_note', '')}'."
    )

@tool
def modify_order(order_id: int, new_items_json: str, config: RunnableConfig = None) -> str:
    """
    Modifies items in an existing order belonging to the current customer session.
    Resets status to PENDING_APPROVAL.
    Input: order_id (int), new_items_json (JSON string of list like [{"name": "Veg Burger", "qty": 1}])
    """
    try:
        existing = get_order_by_id(order_id)
        if not existing:
            return f"Error modifying order: Order #{order_id} not found."
        thread_id = _get_thread_id(config)
        if thread_id and existing.get("customer_thread_id") != thread_id:
            return f"Error modifying order: Order #{order_id} does not belong to your session."
        raw_items = json.loads(new_items_json)
        resolved_items, validation_err = _validate_and_resolve_items(raw_items)
        if validation_err:
            return f"Error modifying order: {validation_err}"
        success, message = modify_order_in_db(order_id, resolved_items)
        if success:
            summary, total = _format_order_total(resolved_items)
            return (
                f"Order #{order_id} modified successfully. Status reset to PENDING_APPROVAL. "
                f"Updated Items: {summary}. Updated Total: ₹{total:g}. Please get manager approval again."
            )
        else:
            return f"Error modifying order: {message}"
    except Exception as e:
        return f"Error modifying order: {str(e)}"

@tool
def update_order_status(order_id: int, decision: str, note: str = "") -> str:
    """
    Internal manager HITL tool: approve or reject a pending order.
    Input: order_id (int), decision ('approve' or 'reject'), note (str)
    """
    decision_clean = decision.strip().lower()
    if decision_clean == "approve":
        success, message = approve_order_and_deduct_stock_db(order_id, note)
        if success:
            return f"Order #{order_id} APPROVED. Stock deducted. Status updated to APPROVED."
        else:
            return f"Approval failed: {message}"
    elif decision_clean == "reject":
        success, message = reject_order_db(order_id, note)
        if success:
            return f"Order #{order_id} REJECTED. Reason/Note: {note}."
        else:
            return f"Rejection failed: {message}"
    else:
        return "Invalid decision. Use 'approve' or 'reject'."

@tool
def cancel_order(order_id: int, config: RunnableConfig = None) -> str:
    """
    Cancels an order belonging to the current customer session.
    If it was approved, restores inventory to stock.
    Input: order_id (int)
    """
    try:
        existing = get_order_by_id(order_id)
        if not existing:
            return f"Error cancelling order: Order #{order_id} not found."
        thread_id = _get_thread_id(config)
        if thread_id and existing.get("customer_thread_id") != thread_id:
            return f"Error cancelling order: Order #{order_id} does not belong to your session."
        success, message = cancel_order_db(order_id)
        if success:
            return f"Order #{order_id} has been CANCELLED successfully. Stock is restored if it was approved."
        else:
            return f"Error cancelling order: {message}"
    except Exception as e:
        return f"Error cancelling order: {str(e)}"