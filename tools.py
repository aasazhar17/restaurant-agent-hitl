"""Validated, session-isolated LangChain tools wrapping deterministic backend services."""
import json
from typing import Optional

from langchain_core.runnables import RunnableConfig
from langchain_core.tools import tool

from db import (
    approve_order_and_deduct_stock_db,
    fuzzy_match_menu,
    get_item_by_name,
    get_menu_items_db,
    get_order_by_id,
    get_orders_by_thread_db,
    reject_order_db,
)
from services.complaints import (
    create_complaint_service,
    get_complaints_by_thread_db,
)
from services.orders import (
    assign_table_to_order_service,
    cancel_order_service,
    create_order_service,
    list_tables_db,
    modify_order_service,
)
from services.payments import (
    create_cash_at_counter_payment_service,
    create_upi_direct_payment_service,
    get_payments_for_order,
    initiate_payment_service,
    request_refund_service,
)


def _resolve_item_name(item_name: str) -> str:
    resolved = get_item_by_name(item_name)
    return resolved["name"] if resolved else item_name


def _validate_and_resolve_items(items):
    """Validate items list, resolve names against active menu (fuzzy/alias), and merge duplicates."""
    if not isinstance(items, list) or not items:
        return None, "Order must contain at least one item."
    merged = {}
    for item in items:
        if not isinstance(item, dict) or "name" not in item or "qty" not in item:
            return None, "Each item must be an object with 'name' and 'qty'."
        raw_name = str(item["name"]).strip()
        qty = item["qty"]
        if not raw_name:
            return None, "Item name cannot be empty."
        if isinstance(qty, bool) or not isinstance(qty, int) or qty <= 0:
            return None, f"Quantity for '{raw_name}' must be a positive whole number."
        matched = get_item_by_name(raw_name)
        resolved_name = matched["name"] if matched else raw_name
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


def _format_order_total(items: list[dict]) -> tuple[str, float]:
    """Compute exact subtotal in INR from live menu prices."""
    total = 0.0
    parts = []
    for item in items:
        db_item = get_item_by_name(item["name"])
        qty = int(item["qty"])
        if db_item:
            price = float(db_item["price"])
            line_total = round(price * qty, 2)
            total += line_total
            parts.append(f"{db_item['name']} x{qty} (₹{line_total:g})")
        else:
            parts.append(f"{item['name']} x{qty}")
    return ", ".join(parts), round(total, 2)


def _check_feasibility_internal(resolved_items: list[dict], order_id: Optional[int] = None, thread_id: Optional[str] = None):
    restored_stock = {}
    if order_id is not None:
        order = get_order_by_id(order_id)
        if not order:
            return False, f"Order #{order_id} not found."
        if thread_id and order.get("customer_thread_id") != thread_id:
            return False, f"Order #{order_id} does not belong to your session."
        if order.get("status") in ("PREPARING", "READY", "SERVED", "DELIVERED", "COMPLETED", "CANCELLED"):
            return False, f"Order #{order_id} is already {order['status']} and cannot be modified."
        if order.get("status") in ("APPROVED", "CONFIRMED", "ACCEPTED"):
            for item in order["items"]:
                key = item["name"].lower()
                restored_stock[key] = restored_stock.get(key, 0) + int(item["qty"])

    for entry in resolved_items:
        name = entry["name"]
        qty = entry["qty"]
        db_item = get_item_by_name(name)
        if not db_item:
            return False, f"'{name}' is not on the menu."
        if db_item.get("is_quarantined"):
            return False, f"'{db_item['name']}' is temporarily unavailable due to a quality check."
        extra = restored_stock.get(db_item["name"].lower(), 0)
        available = int(db_item["available_qty"]) + extra
        if available < qty:
            return False, f"Only {available} '{db_item['name']}' left in stock."
    return True, "FEASIBLE"


@tool
def get_menu() -> str:
    """
    Fetch the live restaurant menu with exact item names, categories, INR prices (₹), and stock.
    """
    items = get_menu_items_db()
    if not items:
        return "The menu is currently empty."
    lines = []
    for item in items:
        if item.get("is_quarantined"):
            status_str = "TEMPORARILY UNAVAILABLE (quality check)"
        elif item["available_qty"] <= 0:
            status_str = "OUT OF STOCK"
        else:
            status_str = f"{item['available_qty']} in stock"
        lines.append(f"- {item['name']} ({item.get('category', 'Main')}): ₹{item['price']:g} — {status_str}")
    return "Current Live Menu:\n" + "\n".join(lines)


@tool
def search_menu_item(query: str) -> str:
    """
    Search the menu with fuzzy/typo matching (e.g., 'margrita', 'manchurain', 'coke').
    Always use this when checking if an unfamiliar or possibly misspelled dish exists.
    """
    matches = fuzzy_match_menu(query)
    if not matches:
        available = [f"{i['name']} (₹{i['price']:g})" for i in get_menu_items_db() if i["available_qty"] > 0 and not i.get("is_quarantined")]
        return (
            f"NOT FOUND: '{query}' is not currently listed on the AAS Restaurant menu. "
            f"Available alternatives: {', '.join(available)}."
        )
    lines = [
        f"- {m['name']}: ₹{m['price']:g} ({'QUARANTINED' if m.get('is_quarantined') else str(m['available_qty']) + ' in stock'})"
        for m in matches[:5]
    ]
    return f"Menu matches for '{query}':\n" + "\n".join(lines)


@tool
def check_item_availability(item_name: str, qty: int) -> str:
    """
    Check if a single item is available in the requested quantity.
    Input: item_name (str), qty (int)
    """
    if isinstance(qty, bool) or not isinstance(qty, int) or qty <= 0:
        return "UNAVAILABLE: Quantity must be a positive whole number."
    db_item = get_item_by_name(item_name)
    if not db_item:
        return f"UNAVAILABLE: {item_name} is not on the menu."
    if db_item.get("is_quarantined"):
        return f"UNAVAILABLE: {db_item['name']} is temporarily stopped for a food safety check."
    avail = int(db_item["available_qty"])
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
        ok, msg = _check_feasibility_internal(items, order_id=order_id, thread_id=_get_thread_id(config))
        if not ok:
            return f"INFEASIBLE: {msg}"
        return "FEASIBLE: Order is feasible and can be sent for approval."
    except Exception as e:
        return f"Error checking feasibility: {e}"


@tool
def create_order(
    items_json: str,
    order_type: str = "TAKEAWAY",
    table_number: Optional[str] = None,
    config: RunnableConfig = None,
) -> str:
    """
    Creates a new order with status PENDING_APPROVAL.
    Validates menu items, live stock feasibility, tax, and table availability.
    Input: items_json (e.g. '[{"name": "Veg Burger", "qty": 2}]'),
           order_type ('DINE_IN', 'TAKEAWAY', or 'DELIVERY'),
           optional table_number (e.g. 'T1' for dine-in).
    """
    try:
        thread_id = _get_thread_id(config) or "default_thread"
        raw_items = json.loads(items_json)
        resolved_items, validation_err = _validate_and_resolve_items(raw_items)
        if validation_err:
            return f"Error creating order: {validation_err}"
        ok_f, f_msg = _check_feasibility_internal(resolved_items)
        if not ok_f:
            return f"Error creating order: INFEASIBLE - {f_msg}"
        ok, order, err = create_order_service(
            thread_id=thread_id,
            items_list=resolved_items,
            order_type=order_type,
            table_number=table_number,
            initial_status="PENDING_APPROVAL",
            reserve_stock=False,
            actor=thread_id,
            actor_role="CUSTOMER",
        )
        if not ok:
            return f"Error creating order: {err}"
        summary, subtotal = _format_order_total(resolved_items)
        table_info = f" Table: {order['table_number']}." if order.get("table_number") else ""
        return (
            f"Order created with ID: {order['order_id']}. Status: PENDING_APPROVAL. "
            f"Type: {order['order_type']}.{table_info} Items: {summary}. "
            f"Total: ₹{subtotal:g}. (With tax ₹{order['tax_amount']:g}, Final payable: ₹{order['final_total']:g}.) "
            f"Waiting for manager approval."
        )
    except Exception as e:
        return f"Error creating order: {e}"


def _status_meaning(status: str) -> str:
    return {
        "PENDING_APPROVAL": "NOT approved yet; waiting for manager review",
        "APPROVED": "Approved by manager, NOT cooked or ready yet — waiting for kitchen to start",
        "CONFIRMED": "Confirmed, NOT cooked or ready yet — waiting for kitchen",
        "ACCEPTED": "Accepted by kitchen, NOT ready yet",
        "PREPARING": "Currently cooking in kitchen, NOT ready yet",
        "READY": "READY for pickup/serving now",
        "SERVED": "Served to customer",
        "DELIVERED": "Delivered to customer",
        "COMPLETED": "Completed",
        "CANCEL_REQUESTED": "Cancellation requested; waiting for manager approval",
        "CANCELLED": "Cancelled",
        "REJECTED": "Rejected by manager",
    }.get(str(status or "").upper(), str(status or ""))


def _payment_and_refund_summary(order_id: int) -> str:
    from db import get_connection
    pays = get_payments_for_order(order_id)
    conn = get_connection()
    try:
        refs = [dict(r) for r in conn.execute("SELECT * FROM refunds WHERE order_id = ? ORDER BY refund_id DESC", (order_id,)).fetchall()]
    finally:
        conn.close()

    parts = []
    if pays:
        p = pays[0]
        parts.append(f"Payment Method/Provider={p.get('provider')} (Ref={p.get('transaction_ref')}, Status={p.get('status')}, UTR={p.get('utr_ref') or 'None'})")
    if refs:
        ref_strs = [
            f"Refund #{r['refund_id']} ₹{float(r['amount']):g} [{r['status']}] Ref={r.get('transaction_ref') or 'PENDING'} Mode={'SANDBOX (not real money)' if r.get('is_sandbox') else (pays[0].get('provider') if pays else 'MANUAL')}"
            for r in refs
        ]
        parts.append("Refunds: " + "; ".join(ref_strs))
    return " | ".join(parts)


@tool
def get_my_orders(config: RunnableConfig = None) -> str:
    """
    Fetch all orders belonging to the current customer session (newest first),
    including exact order meanings, payment method/refs, and refund ledger details.
    """
    thread_id = _get_thread_id(config) or "default_thread"
    orders = get_orders_by_thread_db(thread_id)
    if not orders:
        return "You have not placed any orders in this session yet."
    lines = []
    for order in orders:
        summary, subtotal = _format_order_total(order["items"])
        delay = f" | Estimated delay: {order['delay_minutes']} min ({order['delay_reason']})" if order.get("delay_minutes") else ""
        table_str = f" | Table: {order['table_number']}" if order.get("table_number") else ""
        pay_ref_info = _payment_and_refund_summary(order["order_id"])
        lines.append(
            f"- Order #{order['order_id']}: Status = {order['status']} ({_status_meaning(order['status'])}) | Type = {order.get('order_type', 'TAKEAWAY')}{table_str} | "
            f"Items = {summary} | Subtotal = ₹{subtotal:g} | Tax = ₹{order.get('tax_amount', 0):g} | Final = ₹{order.get('final_total', subtotal):g} | "
            f"PaymentStatus = {order.get('payment_status', 'UNPAID')}{(' | ' + pay_ref_info) if pay_ref_info else ''}{delay} | Manager Note = '{order.get('manager_note', '') or 'None'}'"
        )
    return "Your Orders:\n" + "\n".join(lines)


@tool
def get_order_status(order_id: int, config: RunnableConfig = None) -> str:
    """
    Fetch the live database status (with exact operational meaning), payment method/ref,
    refund ledger details, kitchen progress, totals, and manager note.
    """
    order = get_order_by_id(order_id)
    if not order:
        return f"Order #{order_id} not found."
    thread_id = _get_thread_id(config)
    if thread_id and order.get("customer_thread_id") != thread_id:
        return f"Order #{order_id} does not belong to your session."
    summary, subtotal = _format_order_total(order["items"])
    delay = f" Estimated delay: {order['delay_minutes']} min ({order['delay_reason']})." if order.get("delay_minutes") else ""
    table_str = f" Table = {order['table_number']}." if order.get("table_number") else ""
    pay_ref_info = _payment_and_refund_summary(order_id)
    return (
        f"Order #{order_id}: Status = {order['status']} ({_status_meaning(order['status'])}). Type = {order.get('order_type', 'TAKEAWAY')}.{table_str} "
        f"Items = {summary}. Total = ₹{subtotal:g}. Tax = ₹{order.get('tax_amount', 0):g}. "
        f"Final = ₹{order.get('final_total', subtotal):g}. PaymentStatus = {order.get('payment_status', 'UNPAID')}."
        f"{(' ' + pay_ref_info + '.') if pay_ref_info else ''}{delay} "
        f"Manager Note = '{order.get('manager_note', '')}'."
    )


@tool
def modify_order(order_id: int, new_items_json: str, config: RunnableConfig = None) -> str:
    """
    Modifies items in an existing order belonging to the current customer session.
    Resets status to PENDING_APPROVAL.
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
        success, message = modify_order_service(order_id, resolved_items, actor=thread_id or "customer", actor_role="CUSTOMER")
        if success:
            summary, subtotal = _format_order_total(resolved_items)
            return (
                f"Order #{order_id} modified successfully. Status reset to PENDING_APPROVAL. "
                f"Updated Items: {summary}. Updated Total: ₹{subtotal:g}. Please get manager approval again."
            )
        return f"Error modifying order: {message}"
    except Exception as e:
        return f"Error modifying order: {e}"


@tool
def cancel_order(order_id: int, reason: str = "Customer requested cancellation", config: RunnableConfig = None) -> str:
    """
    Cancels an order belonging to the current customer session.
    If preparation has already started, escalates a CANCEL_REQUESTED to the manager instead of blind cancellation.
    """
    try:
        existing = get_order_by_id(order_id)
        if not existing:
            return f"Error cancelling order: Order #{order_id} not found."
        thread_id = _get_thread_id(config)
        if thread_id and existing.get("customer_thread_id") != thread_id:
            return f"Error cancelling order: Order #{order_id} does not belong to your session."
        success, message = cancel_order_service(order_id, actor=thread_id or "customer", actor_role="CUSTOMER", reason=reason)
        if not success:
            return f"Error cancelling order: {message}"
        if "CANCEL_REQUESTED" in message:
            return message
        return f"Order #{order_id} has been CANCELLED successfully. Stock is restored if it was approved and not yet prepared."
    except Exception as e:
        return f"Error cancelling order: {e}"


@tool
def check_tables() -> str:
    """List restaurant dine-in tables, seating capacities, and live availability."""
    tables = list_tables_db()
    if not tables:
        return "No tables configured."
    lines = [
        f"- Table {t['table_number']}: Seats {t['capacity']} — {t['status']}"
        + (f" (Order #{t['current_order_id']})" if t.get("current_order_id") else "")
        for t in tables
    ]
    return "Live Table Status:\n" + "\n".join(lines)


@tool
def assign_table(order_id: int, table_number: str, config: RunnableConfig = None) -> str:
    """Assign a dine-in table to an order belonging to the current customer session."""
    existing = get_order_by_id(order_id)
    if not existing:
        return f"Error: Order #{order_id} not found."
    thread_id = _get_thread_id(config)
    if thread_id and existing.get("customer_thread_id") != thread_id:
        return f"Error: Order #{order_id} does not belong to your session."
    ok, msg = assign_table_to_order_service(order_id, table_number, actor=thread_id or "customer", actor_role="CUSTOMER")
    return msg if ok else f"Error assigning table: {msg}"


@tool
def start_upi_payment(order_id: int, config: RunnableConfig = None) -> str:
    """
    Generate a dynamic per-order UPI QR payment intent directly to AAS Restaurant's official UPI ID.
    Does NOT mark the order PAID — stays PAYMENT_PENDING until the manager verifies bank receipt.
    """
    thread_id = _get_thread_id(config)
    ok, pay, msg = create_upi_direct_payment_service(order_id=order_id, thread_id=thread_id, actor=thread_id or "customer", actor_role="CUSTOMER")
    if not ok:
        return f"UPI QR error: {msg}"
    return (
        f"UPI QR READY for Order #{order_id}: Pay exactly ₹{float(pay['amount']):.2f} to UPI ID '{pay['vpa']}' "
        f"(Payee: {pay['payee_name']}, Ref: {pay['transaction_ref']}). "
        f"Please click the 'Pay Online (UPI QR)' button under My Session Orders to scan the QR or open GPay/PhonePe/Paytm/BHIM, "
        f"then enter your 12-digit UTR. Note: Screenshots or claims are NOT accepted as proof; the order turns PAID once our manager verifies the bank credit."
    )


@tool
def select_cash_at_counter(order_id: int, config: RunnableConfig = None) -> str:
    """
    Set an order's payment method to Cash at Counter.
    Customer visits the restaurant counter and pays cash there; order stays unpaid until staff confirms cash collection.
    """
    thread_id = _get_thread_id(config)
    ok, pay, msg = create_cash_at_counter_payment_service(order_id=order_id, thread_id=thread_id, actor=thread_id or "customer", actor_role="CUSTOMER")
    return msg if ok else f"Cash option error: {msg}"


@tool
def pay_order_sandbox(order_id: int, method: str = "SANDBOX_CARD", config: RunnableConfig = None) -> str:
    """
    Process a clearly-labeled SANDBOX (simulated, non-real) payment for an order.
    NEVER describe this as real money or generate external payment URLs.
    """
    thread_id = _get_thread_id(config)
    ok, pay, msg = initiate_payment_service(
        order_id=order_id,
        thread_id=thread_id,
        method=method,
        simulate_outcome="SUCCESS",
        actor=thread_id or "customer",
        actor_role="CUSTOMER",
    )
    return msg if ok else f"Payment not completed: {msg}"


@tool
def request_refund(order_id: int, amount: float, reason: str, config: RunnableConfig = None) -> str:
    """
    Submit a refund request for manager approval. NEVER auto-refunds money.
    """
    thread_id = _get_thread_id(config)
    ok, ref, msg = request_refund_service(
        order_id=order_id,
        amount=amount,
        reason=reason,
        thread_id=thread_id,
        requested_by=thread_id or "customer",
        actor_role="CUSTOMER",
    )
    return msg if ok else f"Refund request blocked: {msg}"


@tool
def report_complaint(
    description: str,
    order_id: Optional[int] = None,
    affected_item: str = "",
    affected_qty: int = 0,
    requested_resolution: str = "",
    config: RunnableConfig = None,
) -> str:
    """
    Create a customer complaint ticket (and critical food safety incident if hair, foreign object,
    undercooked, or spoiled food is reported). Automatically escalates to the manager.
    NEVER auto-refunds or auto-closes a complaint.
    """
    thread_id = _get_thread_id(config) or "default_thread"
    # Verify affected_item exists in order; pass quarantine_batch=True automatically for hair/foreign object/spoilage
    from services.complaints import classify_complaint

    cat, sev, is_safety = classify_complaint(description)
    ok, comp, msg = create_complaint_service(
        thread_id=thread_id,
        description=description,
        order_id=order_id,
        affected_item=affected_item,
        affected_qty=affected_qty,
        requested_resolution=requested_resolution,
        category=cat,
        quarantine_batch=(is_safety and bool(affected_item)),
        actor=thread_id,
        actor_role="CUSTOMER",
    )
    if not ok:
        return f"Complaint error: {msg}"
    safety_note = ""
    if comp["is_food_safety"]:
        safety_note = (
            f" CRITICAL FOOD SAFETY INCIDENT #{comp['incident_id']} logged."
            + (" Affected item temporarily quarantined pending inspection." if comp["batch_quarantined"] else "")
        )
    amt_note = (
        f" Affected item value calculated from order snapshot: {comp['affected_item']} x{comp['affected_qty']} = ₹{comp['affected_amount']:g}."
        if comp["affected_amount"] > 0
        else ""
    )
    return (
        f"Complaint ticket #{comp['complaint_id']} created (Category: {comp['category']}, Severity: {comp['severity']})."
        f"{safety_note}{amt_note} Escalated to the restaurant manager for review. No automatic refund has been issued."
    )


@tool
def get_my_complaints(config: RunnableConfig = None) -> str:
    """Fetch complaint tickets submitted in the current customer session."""
    thread_id = _get_thread_id(config) or "default_thread"
    comps = get_complaints_by_thread_db(thread_id)
    if not comps:
        return "You have no complaint tickets in this session."
    lines = [
        f"- Complaint #{c['complaint_id']} (Order #{c.get('order_id') or 'N/A'}): {c['category']} [{c['severity']}] — Status: {c['status']} | Affected: {c.get('affected_item') or 'Unspecified'} (₹{c.get('affected_amount', 0):g}) | Decision: {c.get('manager_decision') or 'Pending'}"
        for c in comps
    ]
    return "Your Complaints:\n" + "\n".join(lines)


# INTERNAL TOOL ONLY — NEVER bound to customer-facing LLM!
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
        return f"Approval failed: {message}"
    elif decision_clean == "reject":
        success, message = reject_order_db(order_id, note)
        if success:
            return f"Order #{order_id} REJECTED. Reason/Note: {note}."
        return f"Rejection failed: {message}"
    return "Invalid decision. Use 'approve' or 'reject'."
