"""FastAPI server for AAS Restaurant with RBAC, persistent LangGraph HITL, KDS, complaints, payments, and analytics."""
import json
import logging
import os
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.responses import FileResponse, Response as FastAPIResponse
from fastapi.staticfiles import StaticFiles
from langchain_core.messages import AIMessage, HumanMessage
from langgraph.types import Command

import config
from db import (
    ensure_customer_and_session,
    get_all_orders_db,
    get_all_settings,
    get_audit_logs_db,
    get_connection,
    get_menu_items_db,
    get_order_by_id,
    get_orders_by_thread_db,
    init_db,
    log_audit,
    log_conversation_message,
    reset_db_db,
    set_setting,
    utc_now_iso,
)
from graph import get_graph_diagram, graph, reset_graph_memory
from schemas import (
    ApproveRequest,
    CancelRequest,
    CashPaymentRequest,
    ChatRequest,
    ComplaintCreateRequest,
    ComplaintResolveRequest,
    DelayReportRequest,
    DeliverRequest,
    DiscountRequest,
    GenericApprovalDecisionRequest,
    IngredientAvailabilityRequest,
    KitchenStatusRequest,
    LoginRequest,
    MenuCreateRequest,
    MenuUpdateRequest,
    OrderCreateRequest,
    PartialApproveRequest,
    QuarantineRequest,
    RazorpayOrderRequest,
    RazorpayVerifyRequest,
    ReconcilePaymentRequest,
    RefundDecisionRequest,
    RefundRequest,
    ReservationRequest,
    SandboxPaymentRequest,
    SettingUpdateRequest,
    StockAdjustmentRequest,
    TableAssignRequest,
    UpiDirectRequest,
    UpiUtrRequest,
    WasteRequest,
)
from security import (
    generate_session_token,
    has_role,
    hash_token,
    rate_limiter,
    sanitize_text,
    verify_password,
)
from services.analytics import (
    decide_generic_approval_service,
    get_customers_summary_db,
    get_dashboard_analytics,
    get_manager_approvals_db,
)
from services.complaints import (
    create_complaint_service,
    get_all_complaints_db,
    get_all_food_safety_incidents_db,
    get_complaints_by_thread_db,
    resolve_complaint_service,
)
from services.inventory import (
    get_ingredients_db,
    get_inventory_transactions,
    get_low_stock_items,
    record_waste_service,
    request_stock_adjustment_service,
    set_item_quarantine_service,
    update_ingredient_availability,
)
from services.orders import (
    apply_manual_discount_service,
    approve_order_service,
    assign_table_to_order_service,
    cancel_order_service,
    create_order_service,
    create_reservation_service,
    list_tables_db,
    partial_approve_order_service,
    reject_order_service,
    release_table_service,
    report_order_delay_service,
    transition_order_status_service,
)
from services.payments import (
    build_upi_app_links,
    create_cash_at_counter_payment_service,
    create_razorpay_order_service,
    create_upi_direct_payment_service,
    decide_refund_service,
    generate_qr_svg,
    get_all_payments_db,
    get_all_refunds_db,
    initiate_payment_service,
    process_razorpay_webhook_service,
    reconcile_payment_service,
    request_refund_service,
    submit_upi_utr_service,
    verify_razorpay_signature_service,
)

logging.basicConfig(
    level=getattr(logging, config.LOG_LEVEL, logging.INFO),
    format="%(asctime)s | %(levelname)s | %(name)s | %(message)s",
)
logger = logging.getLogger("aas_restaurant.server")

AUTH_COOKIE_NAME = "aas_staff_token"


def _sync_graph_event(thread_id: str, message: str, clear_pending: bool = False):
    """Sync dashboard actions into the thread's persistent LangGraph state."""
    if not thread_id:
        return
    cfg = {"configurable": {"thread_id": thread_id}}
    try:
        snapshot = graph.get_state(cfg)
        if not snapshot or not snapshot.values:
            return
        updates = {"messages": [AIMessage(content=message)]}
        if clear_pending:
            updates["pending_approval"] = False
        graph.update_state(cfg, updates)
    except Exception as e:
        logger.warning("Could not sync graph state for %s: %s", thread_id, e)


def _get_current_staff(request: Request) -> Optional[dict]:
    token = None
    auth_hdr = request.headers.get("Authorization", "")
    if auth_hdr.startswith("Bearer "):
        token = auth_hdr[7:].strip()
    if not token:
        token = request.cookies.get(AUTH_COOKIE_NAME)
    if not token:
        return None

    thash = hash_token(token)
    conn = get_connection()
    try:
        row = conn.execute(
            """
            SELECT e.employee_id, e.username, e.full_name, e.role, e.is_active, s.expires_at
            FROM staff_sessions s
            JOIN employees e ON e.employee_id = s.employee_id
            WHERE s.token_hash = ?
            """,
            (thash,),
        ).fetchone()
        if not row or not row["is_active"]:
            return None
        if datetime.fromisoformat(row["expires_at"]) <= datetime.now(timezone.utc):
            conn.execute("DELETE FROM staff_sessions WHERE token_hash = ?", (thash,))
            conn.commit()
            return None
        return {
            "employee_id": row["employee_id"],
            "username": row["username"],
            "full_name": row["full_name"],
            "role": row["role"],
        }
    finally:
        conn.close()


def require_roles(*allowed_roles: str):
    """Backend RBAC dependency. Never relies solely on frontend UI hiding."""
    required = {r.upper() for r in allowed_roles}

    async def _dep(request: Request):
        user = _get_current_staff(request)
        if not user:
            raise HTTPException(status_code=401, detail="Authentication required. Please sign in as authorized staff.")
        if not has_role(user["role"], required):
            raise HTTPException(
                status_code=403,
                detail=f"Forbidden: role '{user['role']}' does not have permission (requires {', '.join(sorted(required))}).",
            )
        return user

    return _dep


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    logger.info("AAS Restaurant Enterprise API started (payment_mode=%s, auth=%s)", "SANDBOX" if config.SANDBOX_PAYMENTS else "OFF", config.ENFORCE_STAFF_AUTH)
    yield


app = FastAPI(title="AAS Restaurant Management System", version="3.0", lifespan=lifespan)
BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"


@app.middleware("http")
async def security_headers_middleware(request: Request, call_next):
    response = await call_next(request)
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Referrer-Policy"] = "same-origin"
    # Prevent stale CSS/JS mismatch after deployments
    if request.url.path == "/" or request.url.path.startswith("/static/"):
        response.headers["Cache-Control"] = "no-store, no-cache, must-revalidate, max-age=0"
        response.headers["Pragma"] = "no-cache"
    return response


# ==================== PUBLIC & HEALTH ====================

@app.get("/health")
async def health_check():
    return {
        "status": "ok",
        "version": "3.1",
        "payment_modes": config.get_active_payment_modes(),
        "upi_direct_enabled": bool(config.UPI_VPA),
        "razorpay_enabled": config.RAZORPAY_ENABLED,
        "cash_at_counter_enabled": config.CASH_AT_COUNTER_ENABLED,
        "persistent_checkpointer": True,
    }


@app.get("/diagram")
async def get_diagram():
    try:
        return {"mermaid": get_graph_diagram()}
    except Exception:
        return {"mermaid": ""}


# ==================== STAFF AUTH & RBAC ====================

@app.post("/auth/login")
async def staff_login(request_body: LoginRequest, req: Request, response: Response):
    client_ip = req.client.host if req.client else "unknown"
    allowed, retry_after = rate_limiter.allow(f"login:{client_ip}")
    if not allowed:
        raise HTTPException(status_code=429, detail=f"Too many login attempts. Try again in {retry_after}s.")

    conn = get_connection()
    try:
        emp = conn.execute(
            "SELECT * FROM employees WHERE LOWER(username) = LOWER(?) AND is_active = 1",
            (request_body.username.strip(),),
        ).fetchone()
        if not emp or not verify_password(request_body.password, emp["password_hash"]):
            log_audit(request_body.username, "LOGIN_FAILED", "auth", client_ip, {}, "ANON", conn=conn)
            conn.commit()
            raise HTTPException(status_code=401, detail="Invalid username or password.")

        raw_token, token_hash = generate_session_token()
        expires = (datetime.now(timezone.utc) + timedelta(hours=config.SESSION_TOKEN_TTL_HOURS)).isoformat()
        conn.execute(
            "INSERT INTO staff_sessions (employee_id, token_hash, expires_at, created_at) VALUES (?, ?, ?, ?)",
            (emp["employee_id"], token_hash, expires, utc_now_iso()),
        )
        log_audit(emp["username"], "LOGIN_SUCCESS", "auth", emp["employee_id"], {"role": emp["role"]}, emp["role"], conn=conn)
        conn.commit()

        response.set_cookie(
            key=AUTH_COOKIE_NAME,
            value=raw_token,
            httponly=True,
            samesite="lax",
            max_age=config.SESSION_TOKEN_TTL_HOURS * 3600,
        )
        return {
            "token": raw_token,
            "user": {
                "employee_id": emp["employee_id"],
                "username": emp["username"],
                "full_name": emp["full_name"],
                "role": emp["role"],
            },
        }
    finally:
        conn.close()


@app.post("/auth/logout")
async def staff_logout(request: Request, response: Response):
    token = None
    auth_hdr = request.headers.get("Authorization", "")
    if auth_hdr.startswith("Bearer "):
        token = auth_hdr[7:].strip()
    if not token:
        token = request.cookies.get(AUTH_COOKIE_NAME)
    if token:
        conn = get_connection()
        try:
            conn.execute("DELETE FROM staff_sessions WHERE token_hash = ?", (hash_token(token),))
            conn.commit()
        finally:
            conn.close()
    response.delete_cookie(AUTH_COOKIE_NAME)
    return {"message": "Logged out."}


@app.get("/auth/me")
async def auth_me(request: Request):
    user = _get_current_staff(request)
    if not user:
        return {"authenticated": False, "user": None}
    return {"authenticated": True, "user": user}


# ==================== CUSTOMER CHAT & HISTORY ====================

@app.get("/history/{thread_id}")
async def get_history(thread_id: str):
    try:
        cfg = {"configurable": {"thread_id": thread_id}}
        snapshot = graph.get_state(cfg)
        history = []
        if snapshot and snapshot.values and snapshot.values.get("messages"):
            for msg in snapshot.values["messages"]:
                if isinstance(msg, HumanMessage):
                    content = msg.content if isinstance(msg.content, str) else str(msg.content)
                    if content.strip():
                        history.append({"sender": "user", "text": content})
                elif isinstance(msg, AIMessage):
                    content = msg.content if isinstance(msg.content, str) else str(msg.content)
                    # Hide internal raw resume bridge message from customer UI if next AI message explains it cleanly
                    if content.strip() and not content.startswith("Manager decision processed:"):
                        history.append({"sender": "bot", "text": content})
        return {"thread_id": thread_id, "messages": history}
    except Exception as e:
        logger.error("Error fetching history for %s: %s", thread_id, e)
        raise HTTPException(status_code=500, detail="Could not retrieve conversation history.")


@app.get("/my-orders/{thread_id}")
async def get_my_orders_api(thread_id: str):
    return {"orders": get_orders_by_thread_db(thread_id)}


@app.get("/my-complaints/{thread_id}")
async def get_my_complaints_api(thread_id: str):
    return {"complaints": get_complaints_by_thread_db(thread_id)}


@app.post("/chat")
async def chat_endpoint(request: ChatRequest, req: Request):
    thread_id = sanitize_text(request.thread_id, 120)
    user_message = sanitize_text(request.message, 2000)
    if not thread_id or not user_message:
        raise HTTPException(status_code=400, detail="thread_id and message are required.")

    client_ip = req.client.host if req.client else "unknown"
    allowed, retry_after = rate_limiter.allow(f"chat:{client_ip}:{thread_id}")
    if not allowed:
        raise HTTPException(status_code=429, detail=f"Too many messages. Please wait {retry_after}s.")

    ensure_customer_and_session(thread_id)
    log_conversation_message(thread_id, "user", user_message)

    cfg = {"configurable": {"thread_id": thread_id}}
    input_messages = {"messages": [("user", user_message)]}

    prev_snapshot = graph.get_state(cfg)
    prev_order_id = prev_snapshot.values.get("current_order_id") if prev_snapshot and prev_snapshot.values else None
    prev_order = get_order_by_id(prev_order_id) if prev_order_id else None
    prev_updated_at = prev_order.get("updated_at") if prev_order else None

    try:
        events = []
        async for event in graph.astream(input_messages, config=cfg, stream_mode="values"):
            if "messages" in event and event["messages"]:
                last_msg = event["messages"][-1]
                content = getattr(last_msg, "content", None)
                if isinstance(content, str) and content.strip():
                    events.append(content)

        state_snapshot = graph.get_state(cfg)
        next_nodes = state_snapshot.next or ()

        if "manager_review_node" in next_nodes:
            order_id = state_snapshot.values.get("current_order_id") if state_snapshot.values else None
            if not order_id:
                conn = get_connection()
                row = conn.execute(
                    "SELECT order_id FROM orders WHERE customer_thread_id = ? ORDER BY updated_at DESC, order_id DESC LIMIT 1",
                    (thread_id,),
                ).fetchone()
                conn.close()
                order_id = row[0] if row else None

            current_order = get_order_by_id(order_id) if order_id else None
            is_new_or_modified = bool(
                current_order
                and current_order.get("status") == "PENDING_APPROVAL"
                and (order_id != prev_order_id or current_order.get("updated_at") != prev_updated_at)
            )
            final_response = events[-1] if events else "Order sent for manager approval."
            log_conversation_message(thread_id, "assistant", final_response, intent=state_snapshot.values.get("intent"))
            return {
                "response": final_response,
                "order_id": order_id,
                "status": current_order["status"] if current_order else "PENDING_APPROVAL",
                "requires_manager": is_new_or_modified,
                "message": "Order requires manager approval before cooking." if is_new_or_modified else "",
            }

        final_response = events[-1] if events else "I couldn't process that. Please try again."
        intent = state_snapshot.values.get("intent") if state_snapshot and state_snapshot.values else None
        log_conversation_message(thread_id, "assistant", final_response, intent=intent)
        return {"response": final_response, "requires_manager": False, "intent": intent}
    except Exception as e:
        logger.exception("Error in /chat for %s: %s", thread_id, e)
        raise HTTPException(status_code=500, detail="Assistant encountered an error processing your request.")


# ==================== MENU & INVENTORY ====================

@app.get("/menu")
async def get_menu(include_inactive: bool = False):
    items = get_menu_items_db(include_inactive=include_inactive)
    return {"menu": items}


@app.post("/menu")
async def add_menu_item(body: MenuCreateRequest, user: dict = Depends(require_roles("MANAGER", "ADMIN"))):
    conn = get_connection()
    try:
        cur = conn.execute(
            """
            INSERT INTO menu
            (name, price, cost_price, available_qty, reorder_level, prep_time_min, category, description, is_active, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (body.name.strip(), body.price, body.cost_price, body.available_qty, body.reorder_level, body.prep_time_min, body.category, body.description, 1 if body.is_active else 0, utc_now_iso()),
        )
        item_id = cur.lastrowid
        log_audit(user["username"], "MENU_ITEM_CREATED", "menu", item_id, body.model_dump(), user["role"], conn=conn)
        conn.commit()
        return {"item_id": item_id, "message": f"Added '{body.name}' to menu."}
    except Exception as e:
        conn.rollback()
        raise HTTPException(status_code=400, detail=f"Could not add item (maybe duplicate name?): {e}")
    finally:
        conn.close()


@app.patch("/menu/{item_id}")
async def update_menu_item(item_id: int, body: MenuUpdateRequest, user: dict = Depends(require_roles("MANAGER", "ADMIN"))):
    updates = []
    params = []
    for field, val in body.model_dump(exclude_none=True).items():
        if field == "is_active":
            val = 1 if val else 0
        updates.append(f"{field} = ?")
        params.append(val)
    if not updates:
        raise HTTPException(status_code=400, detail="No fields provided to update.")
    updates.append("updated_at = ?")
    params.append(utc_now_iso())
    params.append(item_id)

    conn = get_connection()
    try:
        cur = conn.execute(f"UPDATE menu SET {', '.join(updates)} WHERE item_id = ?", params)
        if cur.rowcount == 0:
            raise HTTPException(status_code=404, detail="Menu item not found.")
        log_audit(user["username"], "MENU_ITEM_UPDATED", "menu", item_id, body.model_dump(exclude_none=True), user["role"], conn=conn)
        conn.commit()
        return {"message": f"Menu item #{item_id} updated."}
    finally:
        conn.close()


@app.post("/menu/{item_id}/quarantine")
async def quarantine_item(item_id: int, body: QuarantineRequest, user: dict = Depends(require_roles("MANAGER", "ADMIN"))):
    ok, msg = set_item_quarantine_service(item_id, body.quarantined, body.reason, user["username"], user["role"])
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"message": msg}


@app.get("/inventory/low-stock")
async def low_stock_alerts(user: dict = Depends(require_roles("STAFF", "KITCHEN", "MANAGER", "ADMIN"))):
    return {"items": get_low_stock_items()}


@app.get("/inventory/transactions")
async def inventory_tx_history(limit: int = 100, user: dict = Depends(require_roles("STAFF", "KITCHEN", "MANAGER", "ADMIN"))):
    return {"transactions": get_inventory_transactions(limit)}


@app.post("/inventory/waste")
async def record_waste(body: WasteRequest, user: dict = Depends(require_roles("KITCHEN", "MANAGER", "ADMIN"))):
    ok, msg = record_waste_service(body.item_id, body.qty, body.reason, user["username"], user["role"], body.deduct_from_stock)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"message": msg}


@app.post("/inventory/adjustments/request")
async def request_stock_adjustment(body: StockAdjustmentRequest, user: dict = Depends(require_roles("KITCHEN", "STAFF", "MANAGER", "ADMIN"))):
    ok, data, msg = request_stock_adjustment_service(body.item_id, body.delta_qty, body.reason, user["username"], user["role"])
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"message": msg, "approval": data}


@app.get("/ingredients")
async def list_ingredients(user: dict = Depends(require_roles("KITCHEN", "STAFF", "MANAGER", "ADMIN"))):
    return {"ingredients": get_ingredients_db()}


@app.post("/ingredients/{ingredient_id}/availability")
async def toggle_ingredient(ingredient_id: int, body: IngredientAvailabilityRequest, user: dict = Depends(require_roles("KITCHEN", "MANAGER", "ADMIN"))):
    ok, msg = update_ingredient_availability(ingredient_id, body.is_available, body.reason or "", user["username"], user["role"])
    if not ok:
        raise HTTPException(status_code=404, detail=msg)
    return {"message": msg}


# ==================== ORDERS & HITL APPROVALS ====================

@app.get("/orders")
async def get_orders(user: dict = Depends(require_roles("STAFF", "KITCHEN", "MANAGER", "ADMIN"))):
    return {"orders": get_all_orders_db()}


@app.post("/orders")
async def create_order_api(body: OrderCreateRequest):
    ok, order, msg = create_order_service(
        thread_id=body.thread_id,
        items_list=[it.model_dump() for it in body.items],
        order_type=body.order_type,
        table_number=body.table_number,
        idempotency_key=body.idempotency_key,
        initial_status="PENDING_APPROVAL",
        reserve_stock=True,
        actor=body.thread_id,
        actor_role="CUSTOMER",
    )
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"order": order, "message": msg}


@app.post("/approve")
async def manager_approve(request: ApproveRequest, user: dict = Depends(require_roles("MANAGER", "ADMIN"))):
    order = get_order_by_id(request.order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    decision_clean = request.decision.strip().lower()
    if decision_clean not in ("approve", "reject"):
        raise HTTPException(status_code=400, detail="Invalid decision. Use 'approve' or 'reject'.")

    thread_id = order["customer_thread_id"]
    cfg = {"configurable": {"thread_id": thread_id}}

    try:
        state_snapshot = graph.get_state(cfg)
        paused_order_id = state_snapshot.values.get("current_order_id") if state_snapshot and state_snapshot.values else None
        can_resume = bool(
            state_snapshot
            and "manager_review_node" in (state_snapshot.next or ())
            and paused_order_id == request.order_id
        )

        # Apply authoritative decision first via RBAC-aware service
        if decision_clean == "approve":
            success, db_msg = approve_order_service(request.order_id, request.note or "", actor=user["username"], actor_role=user["role"])
        else:
            success, db_msg = reject_order_service(request.order_id, request.note or "", actor=user["username"], actor_role=user["role"])
        if not success:
            raise HTTPException(status_code=400, detail=db_msg)

        if can_resume:
            result = await graph.ainvoke(
                Command(resume={
                    "decision": decision_clean,
                    "note": request.note or "",
                    "already_applied": True,
                    "details": db_msg,
                }),
                config=cfg,
            )
            final_msg = result["messages"][-1].content if result.get("messages") else db_msg
        else:
            final_msg = db_msg
            status_word = "APPROVED" if decision_clean == "approve" else "REJECTED"
            _sync_graph_event(
                thread_id,
                f"Dashboard Update: Order #{request.order_id} was {status_word} by manager {user['username']}. Note: {request.note or 'None'}.",
                clear_pending=True,
            )

        updated_order = get_order_by_id(request.order_id)
        return {
            "result": final_msg,
            "order_id": request.order_id,
            "status": updated_order["status"] if updated_order else "UNKNOWN",
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error in /approve for order %s: %s", request.order_id, e)
        raise HTTPException(status_code=500, detail="Error processing approval.")


@app.post("/partial-approve")
async def partial_approve(request: PartialApproveRequest, user: dict = Depends(require_roles("MANAGER", "ADMIN"))):
    order = get_order_by_id(request.order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    thread_id = order["customer_thread_id"]
    cfg = {"configurable": {"thread_id": thread_id}}

    try:
        success, message = partial_approve_order_service(
            request.order_id, request.approved_items, request.note or "",
            actor=user["username"], actor_role=user["role"],
        )
        if not success:
            raise HTTPException(status_code=400, detail=message)

        state_snapshot = graph.get_state(cfg)
        paused_order_id = state_snapshot.values.get("current_order_id") if state_snapshot and state_snapshot.values else None
        if state_snapshot and "manager_review_node" in (state_snapshot.next or ()) and paused_order_id == request.order_id:
            result = await graph.ainvoke(
                Command(resume={
                    "decision": "approve",
                    "note": f"{request.note or ''} (Partial Approval)".strip(),
                    "already_applied": True,
                    "details": message,
                }),
                config=cfg,
            )
            final_msg = result["messages"][-1].content if result.get("messages") else message
        else:
            final_msg = message
            _sync_graph_event(
                thread_id,
                f"Dashboard Update: Order #{request.order_id} was partially APPROVED by manager {user['username']}. {message}",
                clear_pending=True,
            )

        return {"result": final_msg, "order_id": request.order_id, "status": "APPROVED", "message": message}
    except HTTPException:
        raise
    except Exception as e:
        logger.exception("Error in /partial-approve for order %s: %s", request.order_id, e)
        raise HTTPException(status_code=500, detail="Error processing partial approval.")


@app.get("/approvals")
async def list_approvals(status: str = "ALL", user: dict = Depends(require_roles("MANAGER", "ADMIN"))):
    return {"approvals": get_manager_approvals_db(status)}


@app.post("/approvals/{approval_id}/decide")
async def decide_approval(approval_id: int, body: GenericApprovalDecisionRequest, user: dict = Depends(require_roles("MANAGER", "ADMIN"))):
    conn = get_connection()
    arow = conn.execute("SELECT action_type, entity_id, thread_id FROM manager_approvals WHERE approval_id = ?", (approval_id,)).fetchone()
    conn.close()
    ok, msg = decide_generic_approval_service(approval_id, body.decision, user["username"], remarks=body.remarks or "", actor_role=user["role"])
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    if arow and arow["thread_id"]:
        _sync_graph_event(arow["thread_id"], f"Dashboard Update: {msg}", clear_pending=True)
    return {"message": msg}


@app.post("/cancel")
async def cancel_order(request: CancelRequest, req: Request):
    user = _get_current_staff(req)
    order = get_order_by_id(request.order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found.")

    # Authorization: authorized manager/staff OR owning customer thread_id
    if user and has_role(user["role"], {"MANAGER", "ADMIN"}):
        actor, actor_role, force_mgr = user["username"], user["role"], True
    elif request.thread_id and order["customer_thread_id"] == request.thread_id:
        actor, actor_role, force_mgr = request.thread_id, "CUSTOMER", False
    else:
        raise HTTPException(status_code=401, detail="Manager login (or matching customer thread_id) required to cancel this order.")

    success, message = cancel_order_service(request.order_id, actor=actor, actor_role=actor_role, reason=request.reason or "", force_manager=force_mgr)
    if not success:
        raise HTTPException(status_code=400, detail=message)
    _sync_graph_event(
        order["customer_thread_id"],
        f"Dashboard Update: Order #{request.order_id} — {message}",
        clear_pending=("CANCELLED" in message.upper() or "cancelled successfully" in message.lower()),
    )
    return {"message": message}


@app.post("/deliver")
async def deliver_order(request: DeliverRequest, user: dict = Depends(require_roles("STAFF", "KITCHEN", "MANAGER", "ADMIN"))):
    order = get_order_by_id(request.order_id)
    ok, msg = transition_order_status_service(request.order_id, "DELIVERED", actor=user["username"], actor_role=user["role"])
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    if order:
        _sync_graph_event(order["customer_thread_id"], f"Dashboard Update: Order #{request.order_id} has been marked DELIVERED.")
    return {"message": msg}


@app.post("/discounts")
async def apply_discount(body: DiscountRequest, user: dict = Depends(require_roles("MANAGER", "ADMIN"))):
    ok, msg = apply_manual_discount_service(body.order_id, body.discount_amount, body.reason, user["username"], user["role"])
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"message": msg}


# ==================== KITCHEN DISPLAY SYSTEM ====================

@app.get("/kitchen/orders")
async def kitchen_orders(user: dict = Depends(require_roles("KITCHEN", "STAFF", "MANAGER", "ADMIN"))):
    all_orders = get_all_orders_db()
    kitchen_visible = {"APPROVED", "CONFIRMED", "ACCEPTED", "PREPARING", "READY", "SERVED", "CANCEL_REQUESTED"}
    return {"orders": [o for o in all_orders if o["status"] in kitchen_visible]}


@app.post("/kitchen/orders/{order_id}/status")
async def kitchen_update_status(order_id: int, body: KitchenStatusRequest, user: dict = Depends(require_roles("KITCHEN", "STAFF", "MANAGER", "ADMIN"))):
    order = get_order_by_id(order_id)
    ok, msg = transition_order_status_service(order_id, body.status, actor=user["username"], actor_role=user["role"], note=body.note or "")
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    if order:
        _sync_graph_event(order["customer_thread_id"], f"Kitchen Update: Order #{order_id} is now {body.status.upper()}.")
    return {"message": msg}


@app.post("/kitchen/orders/{order_id}/delay")
async def kitchen_report_delay(order_id: int, body: DelayReportRequest, user: dict = Depends(require_roles("KITCHEN", "MANAGER", "ADMIN"))):
    order = get_order_by_id(order_id)
    ok, msg = report_order_delay_service(order_id, body.delay_minutes, body.reason, user["username"], user["role"])
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    if order:
        _sync_graph_event(order["customer_thread_id"], f"Kitchen Update: Order #{order_id} has an ESTIMATED delay of {body.delay_minutes} min ({body.reason}).")
    return {"message": msg}


# ==================== TABLES & RESERVATIONS ====================

@app.get("/tables")
async def list_tables():
    return {"tables": list_tables_db()}


@app.post("/tables/assign")
async def assign_table(body: TableAssignRequest, user: dict = Depends(require_roles("STAFF", "MANAGER", "ADMIN"))):
    ok, msg = assign_table_to_order_service(body.order_id, body.table_number, user["username"], user["role"])
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"message": msg}


@app.post("/tables/{table_number}/release")
async def release_table(table_number: str, user: dict = Depends(require_roles("STAFF", "MANAGER", "ADMIN"))):
    ok, msg = release_table_service(table_number, user["username"], user["role"])
    if not ok:
        raise HTTPException(status_code=404, detail=msg)
    return {"message": msg}


@app.post("/reservations")
async def create_reservation(body: ReservationRequest, user: dict = Depends(require_roles("STAFF", "MANAGER", "ADMIN"))):
    ok, data, msg = create_reservation_service(body.table_number, body.customer_name, body.party_size, body.reserved_for_time, body.phone or "", user["username"], user["role"])
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"message": msg, "reservation": data}


# ==================== PAYMENTS & REFUNDS ====================

@app.get("/payments/config")
async def public_payment_config():
    """Return ONLY public payment configuration (NEVER secrets!)."""
    return {
        "modes": config.get_active_payment_modes(),
        "upi_direct_enabled": bool(config.UPI_VPA),
        "upi_vpa": config.UPI_VPA,
        "upi_payee_name": config.UPI_PAYEE_NAME,
        "upi_ttl_minutes": config.UPI_PAYMENT_TTL_MINUTES,
        "cash_at_counter_enabled": config.CASH_AT_COUNTER_ENABLED,
        "razorpay_enabled": config.RAZORPAY_ENABLED,
        "razorpay_key_id": config.RAZORPAY_KEY_ID if config.RAZORPAY_ENABLED else "",
        "sandbox_enabled": config.SANDBOX_PAYMENTS and config.APP_ENV != "production",
    }


@app.post("/payments/upi-direct")
async def create_upi_direct_api(body: UpiDirectRequest, req: Request):
    user = _get_current_staff(req)
    actor = user["username"] if user else (body.thread_id or "customer")
    role = user["role"] if user else "CUSTOMER"
    ok, pay, msg = create_upi_direct_payment_service(
        order_id=body.order_id,
        thread_id=body.thread_id,
        idempotency_key=body.idempotency_key,
        actor=actor,
        actor_role=role,
    )
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {
        "payment": pay,
        "qr_url": f"/payments/upi-qr/{pay['payment_id']}",
        "app_links": pay.get("app_links") or build_upi_app_links(pay.get("upi_uri", "")),
        "message": msg,
    }


@app.get("/payments/upi-qr/{payment_id}")
async def get_upi_qr_image(payment_id: int):
    conn = get_connection()
    try:
        row = conn.execute("SELECT upi_uri, status FROM payments WHERE payment_id = ?", (payment_id,)).fetchone()
        if not row or not row["upi_uri"]:
            raise HTTPException(status_code=404, detail="UPI QR payment not found.")
        svg = generate_qr_svg(row["upi_uri"], scale=6)
        return FastAPIResponse(content=svg, media_type="image/svg+xml", headers={"Cache-Control": "no-store"})
    finally:
        conn.close()


@app.post("/payments/upi-utr")
async def submit_upi_utr_api(body: UpiUtrRequest):
    ok, msg = submit_upi_utr_service(body.payment_id, body.utr_ref, thread_id=body.thread_id)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    conn = get_connection()
    prow = conn.execute("SELECT order_id, thread_id FROM payments WHERE payment_id = ?", (body.payment_id,)).fetchone()
    conn.close()
    if prow:
        _sync_graph_event(prow["thread_id"], f"Payment Update: {msg}")
    return {"message": msg, "status": "PAYMENT_PENDING"}


@app.post("/payments/cash")
async def select_cash_at_counter_api(body: CashPaymentRequest, req: Request):
    user = _get_current_staff(req)
    actor = user["username"] if user else (body.thread_id or "customer")
    role = user["role"] if user else "CUSTOMER"
    ok, pay, msg = create_cash_at_counter_payment_service(body.order_id, thread_id=body.thread_id, actor=actor, actor_role=role)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    _sync_graph_event(pay["thread_id"], f"Payment Update: Order #{body.order_id} selected Cash at Counter (₹{float(pay['amount']):.2f}). Please pay at the counter.")
    return {"payment": pay, "message": msg}


@app.post("/payments/razorpay/order")
async def create_razorpay_order_api(body: RazorpayOrderRequest, req: Request):
    user = _get_current_staff(req)
    actor = user["username"] if user else (body.thread_id or "customer")
    role = user["role"] if user else "CUSTOMER"
    ok, data, msg = create_razorpay_order_service(body.order_id, thread_id=body.thread_id, actor=actor, actor_role=role)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"checkout": data, "message": msg}


@app.post("/payments/razorpay/verify")
async def verify_razorpay_api(body: RazorpayVerifyRequest):
    ok, msg = verify_razorpay_signature_service(body.razorpay_order_id, body.razorpay_payment_id, body.razorpay_signature)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"message": msg, "status": "PAID"}


@app.post("/webhooks/razorpay")
async def razorpay_webhook_api(req: Request):
    raw_body = await req.body()
    sig = req.headers.get("X-Razorpay-Signature", "")
    ok, msg = process_razorpay_webhook_service(raw_body, sig)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"status": "ok", "message": msg}


@app.get("/payments")
async def list_payments(user: dict = Depends(require_roles("STAFF", "MANAGER", "ADMIN"))):
    return {"payments": get_all_payments_db(), "modes": config.get_active_payment_modes(), "upi_vpa": config.UPI_VPA}


@app.post("/payments/sandbox")
async def pay_sandbox(body: SandboxPaymentRequest, req: Request):
    user = _get_current_staff(req)
    actor = user["username"] if user else (body.thread_id or "customer")
    role = user["role"] if user else "CUSTOMER"
    ok, pay, msg = initiate_payment_service(
        order_id=body.order_id,
        thread_id=body.thread_id,
        method=body.method,
        idempotency_key=body.idempotency_key,
        simulate_outcome=body.simulate_outcome,
        actor=actor,
        actor_role=role,
    )
    if not ok and not pay:
        raise HTTPException(status_code=400, detail=msg)
    return {"success": ok, "payment": pay, "message": msg, "is_sandbox": True}


@app.post("/payments/{payment_id}/reconcile")
async def reconcile_payment(payment_id: int, body: ReconcilePaymentRequest, user: dict = Depends(require_roles("STAFF", "MANAGER", "ADMIN"))):
    # Only MANAGER/ADMIN can verify UPI/online bank credits; STAFF can only mark CASH_COUNTER collected
    conn = get_connection()
    prow = conn.execute("SELECT provider, order_id, thread_id FROM payments WHERE payment_id = ?", (payment_id,)).fetchone()
    conn.close()
    if not prow:
        raise HTTPException(status_code=404, detail="Payment not found.")
    if prow["provider"] != "CASH_COUNTER" and not has_role(user["role"], {"MANAGER", "ADMIN"}):
        raise HTTPException(status_code=403, detail="Only Manager or Admin can verify online/UPI payments.")

    ok, msg = reconcile_payment_service(payment_id, body.final_status, user["username"], utr_ref=body.utr_ref)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    _sync_graph_event(prow["thread_id"], f"Payment Verified: Order #{prow['order_id']} payment #{payment_id} marked {body.final_status.upper()} by {user['username']}.")
    return {"message": msg}


@app.get("/refunds")
async def list_refunds(user: dict = Depends(require_roles("MANAGER", "ADMIN"))):
    return {"refunds": get_all_refunds_db()}


@app.post("/refunds/request")
async def request_refund_api(body: RefundRequest, req: Request):
    user = _get_current_staff(req)
    actor = user["username"] if user else (body.thread_id or "customer")
    role = user["role"] if user else "CUSTOMER"
    ok, data, msg = request_refund_service(
        order_id=body.order_id,
        amount=body.amount,
        reason=body.reason,
        thread_id=body.thread_id,
        complaint_id=body.complaint_id,
        idempotency_key=body.idempotency_key,
        requested_by=actor,
        actor_role=role,
    )
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"refund": data, "message": msg}


@app.post("/refunds/{refund_id}/decide")
async def decide_refund_api(refund_id: int, body: RefundDecisionRequest, user: dict = Depends(require_roles("MANAGER", "ADMIN"))):
    conn = get_connection()
    rrow = conn.execute("SELECT order_id, thread_id, amount FROM refunds WHERE refund_id = ?", (refund_id,)).fetchone()
    conn.close()
    ok, msg = decide_refund_service(refund_id, body.decision, user["username"], remarks=body.remarks or "", simulate_outcome=body.simulate_outcome, actor_role=user["role"])
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    if rrow:
        _sync_graph_event(rrow["thread_id"], f"Refund Update: {msg}")
    return {"message": msg}


# ==================== COMPLAINTS & FOOD SAFETY ====================

@app.get("/complaints")
async def list_complaints(user: dict = Depends(require_roles("MANAGER", "ADMIN"))):
    return {"complaints": get_all_complaints_db()}


@app.get("/food-safety-incidents")
async def list_food_safety_incidents(user: dict = Depends(require_roles("KITCHEN", "MANAGER", "ADMIN"))):
    return {"incidents": get_all_food_safety_incidents_db()}


@app.post("/complaints")
async def create_complaint_api(body: ComplaintCreateRequest):
    ok, data, msg = create_complaint_service(
        thread_id=body.thread_id,
        description=body.description,
        order_id=body.order_id,
        affected_item=body.affected_item or "",
        affected_qty=body.affected_qty or 0,
        requested_resolution=body.requested_resolution or "",
        category=body.category,
        quarantine_batch=bool(body.quarantine_batch),
        actor=body.thread_id,
        actor_role="CUSTOMER",
    )
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"complaint": data, "message": msg}


@app.post("/complaints/{complaint_id}/resolve")
async def resolve_complaint_api(complaint_id: int, body: ComplaintResolveRequest, user: dict = Depends(require_roles("MANAGER", "ADMIN"))):
    ok, msg = resolve_complaint_service(
        complaint_id=complaint_id,
        decision=body.decision,
        manager_username=user["username"],
        resolution_note=body.resolution_note or "",
        refund_amount=body.refund_amount,
    )
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"message": msg}


# ==================== ANALYTICS, CUSTOMERS, AUDIT, SETTINGS & RESET ====================

@app.get("/analytics")
async def analytics_endpoint(user: dict = Depends(require_roles("MANAGER", "ADMIN"))):
    return get_dashboard_analytics()


@app.get("/customers")
async def customers_endpoint(user: dict = Depends(require_roles("MANAGER", "ADMIN"))):
    return {"customers": get_customers_summary_db()}


@app.get("/audit-logs")
async def audit_logs_endpoint(limit: int = 100, user: dict = Depends(require_roles("MANAGER", "ADMIN"))):
    return {"logs": get_audit_logs_db(limit)}


@app.get("/settings")
async def get_settings_api(user: dict = Depends(require_roles("MANAGER", "ADMIN"))):
    return {"settings": get_all_settings()}


@app.put("/settings/{key}")
async def update_setting_api(key: str, body: SettingUpdateRequest, user: dict = Depends(require_roles("ADMIN"))):
    set_setting(key, body.value, actor=user["username"], actor_role=user["role"])
    return {"message": f"Setting '{key}' updated."}


@app.post("/reset")
async def reset_database(user: dict = Depends(require_roles("ADMIN"))):
    try:
        reset_db_db(preserve_staff=False)
        reset_graph_memory()
        rate_limiter.reset()
        log_audit(user["username"], "SYSTEM_RESET", "system", "all", {}, user["role"])
        return {"message": "Database and persistent conversation memory reset successfully!"}
    except Exception as e:
        logger.exception("Error resetting database: %s", e)
        raise HTTPException(status_code=500, detail="System reset failed.")


# ==================== STATIC FRONTEND ====================

app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


@app.get("/")
async def serve_index():
    return FileResponse(STATIC_DIR / "index.html")


if __name__ == "__main__":
    import uvicorn

    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host=host, port=port)
