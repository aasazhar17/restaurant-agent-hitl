from langchain_core.tools import tool
from langchain_core.runnables import RunnableConfig
from typing import Optional
import json
from db import (
    get_item_by_name, 
    get_menu_items_db,
    create_order_db, 
    get_order_by_id, 
    reject_order_db,
    approve_order_and_deduct_stock_db,
    modify_order_in_db,
    cancel_order_db
)


def _resolve_item_name(item_name: str) -> str:
    resolved_item = get_item_by_name(item_name)
    return resolved_item['name'] if resolved_item else item_name


def _validate_and_resolve_items(items):
    """Validate items list and resolve names against the active menu."""
    if not isinstance(items, list) or not items:
        return None, "Order must contain at least one item."
    resolved_items = []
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
        resolved_items.append({"name": resolved_name, "qty": qty})
    return resolved_items, None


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
def check_order_feasibility(items_json: str, order_id: Optional[int] = None) -> str:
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
        
        # If we are checking feasibility for an order modification,
        # we temporarily restore the stock of the old items if the order was approved.
        restored_stock = {}
        if order_id is not None:
            order = get_order_by_id(order_id)
            if order and order['status'] == 'APPROVED':
                for item in order['items']:
                    key = item['name'].lower()
                    restored_stock[key] = restored_stock.get(key, 0) + item['qty']

        # Sum quantities for duplicate items in the same cart
        requested_totals = {}
        for item in items:
            key = item['name'].lower()
            if key in requested_totals:
                requested_totals[key]['qty'] += item['qty']
            else:
                requested_totals[key] = {'name': item['name'], 'qty': item['qty']}
                    
        for entry in requested_totals.values():
            name = entry['name']
            qty = entry['qty']
            db_item = get_item_by_name(name)
            if not db_item:
                return f"INFEASIBLE: '{name}' is not on the menu."
            
            extra = restored_stock.get(db_item['name'].lower(), 0)
            available = db_item['available_qty'] + extra
            if available < qty:
                return f"INFEASIBLE: Only {available} '{db_item['name']}' left in stock."
                
        return "FEASIBLE: Order is feasible and can be sent for approval."
    except Exception as e:
        return f"Error checking feasibility: {str(e)}"

@tool
def create_order(items_json: str, config: RunnableConfig) -> str:
    """
    Creates a new order with status PENDING_APPROVAL.
    Input: items_json (JSON string of list like [{"name": "Veg Burger", "qty": 2}])
    """
    try:
        thread_id = config.get("configurable", {}).get("thread_id", "default_thread")
        raw_items = json.loads(items_json)
        resolved_items, validation_err = _validate_and_resolve_items(raw_items)
        if validation_err:
            return f"Error creating order: {validation_err}"
        for item in resolved_items:
            if not get_item_by_name(item['name']):
                return f"Error creating order: '{item['name']}' is not on the menu."
        order_id = create_order_db(thread_id, resolved_items)
        summary, total = _format_order_total(resolved_items)
        return (
            f"Order created with ID: {order_id}. Status: PENDING_APPROVAL. "
            f"Items: {summary}. Total: ₹{total:g}. Waiting for manager approval."
        )
    except Exception as e:
        return f"Error creating order: {str(e)}"

@tool
def get_order_status(order_id: int) -> str:
    """
    Fetch the current status of an order.
    Input: order_id (int)
    """
    order = get_order_by_id(order_id)
    if not order:
        return f"Order #{order_id} not found."
    summary, total = _format_order_total(order['items'])
    return (
        f"Order #{order_id}: Status = {order['status']}. "
        f"Items = {summary}. Total = ₹{total:g}. "
        f"Manager Note = '{order.get('manager_note', '')}'."
    )

@tool
def modify_order(order_id: int, new_items_json: str) -> str:
    """
    Modifies items in an existing order. Resets status to PENDING_APPROVAL.
    Input: order_id (int), new_items_json (JSON string of list like [{"name": "Veg Burger", "qty": 1}])
    """
    try:
        raw_items = json.loads(new_items_json)
        resolved_items, validation_err = _validate_and_resolve_items(raw_items)
        if validation_err:
            return f"Error modifying order: {validation_err}"
        success, message = modify_order_in_db(order_id, resolved_items)
        if success:
            return f"Order #{order_id} modified successfully. Status reset to PENDING_APPROVAL. Please get manager approval again."
        else:
            return f"Error modifying order: {message}"
    except Exception as e:
        return f"Error modifying order: {str(e)}"

@tool
def update_order_status(order_id: int, decision: str, note: str = "") -> str:
    """
    Approve or reject a pending order.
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
def cancel_order(order_id: int) -> str:
    """
    Cancels an order. If it was approved, restores inventory to stock.
    Input: order_id (int)
    """
    try:
        success, message = cancel_order_db(order_id)
        if success:
            return f"Order #{order_id} has been CANCELLED successfully. Stock is restored if it was approved."
        else:
            return f"Error cancelling order: {message}"
    except Exception as e:
        return f"Error cancelling order: {str(e)}"