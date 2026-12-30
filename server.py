# server.py
from contextlib import asynccontextmanager
from fastapi import FastAPI, HTTPException
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel
from typing import Optional
from pathlib import Path
import os

# Import schemas and db functions
from schemas import ChatRequest, ApproveRequest
from db import (
    get_connection, 
    init_db, 
    get_order_by_id, 
    get_all_orders_db, 
    reset_db_db,
    deliver_order_db,
    cancel_order_db,
    partial_approve_order_db,
    approve_order_and_deduct_stock_db,
    reject_order_db
)
from graph import graph, get_graph_diagram, reset_graph_memory
from langgraph.types import Command
from langchain_core.messages import AIMessage, HumanMessage


def _sync_graph_event(thread_id: str, message: str, clear_pending: bool = False):
    """Record dashboard actions (cancel/deliver/fallback approve) inside the thread's LangGraph state."""
    if not thread_id:
        return
    config = {"configurable": {"thread_id": thread_id}}
    try:
        snapshot = graph.get_state(config)
        # Only update if the thread already has a checkpoint (avoid polluting fresh threads)
        if not snapshot or not snapshot.values:
            return
        updates = {"messages": [AIMessage(content=message)]}
        if clear_pending:
            updates["pending_approval"] = False
        graph.update_state(config, updates)
    except Exception as e:
        print(f"Warning: could not sync graph state for {thread_id}: {e}")


@asynccontextmanager
async def lifespan(app: FastAPI):
    init_db()
    print("FastAPI Server with HITL & Static Assets is running!")
    yield


app = FastAPI(title="Restaurant Agent API with HITL", version="2.0", lifespan=lifespan)
BASE_DIR = Path(__file__).resolve().parent
STATIC_DIR = BASE_DIR / "static"

# Request schemas for new endpoints
class DeliverRequest(BaseModel):
    order_id: int

class CancelRequest(BaseModel):
    order_id: int

class PartialApproveRequest(BaseModel):
    order_id: int
    approved_items: list
    note: Optional[str] = ""

@app.get("/health")
async def health_check():
    """Lightweight health check endpoint for uptime monitoring."""
    return {"status": "ok"}

@app.get("/history/{thread_id}")
async def get_history(thread_id: str):
    """Return visible customer and assistant chat history for a thread."""
    try:
        config = {"configurable": {"thread_id": thread_id}}
        snapshot = graph.get_state(config)
        history = []
        if snapshot and snapshot.values and snapshot.values.get("messages"):
            for msg in snapshot.values["messages"]:
                if isinstance(msg, HumanMessage):
                    content = msg.content if isinstance(msg.content, str) else str(msg.content)
                    if content.strip():
                        history.append({"sender": "user", "text": content})
                elif isinstance(msg, AIMessage):
                    content = msg.content if isinstance(msg.content, str) else str(msg.content)
                    if content.strip():
                        history.append({"sender": "bot", "text": content})
        return {"thread_id": thread_id, "messages": history}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/menu")
async def get_menu():
    """Fetch all active menu items."""
    try:
        conn = get_connection()
        cursor = conn.cursor()
        cursor.execute("SELECT name, price, available_qty FROM menu WHERE is_active = 1")
        items = [dict(row) for row in cursor.fetchall()]
        conn.close()
        return {"menu": items}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/orders")
async def get_orders():
    """Fetch all orders for the dashboard."""
    try:
        orders = get_all_orders_db()
        return {"orders": orders}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/chat")
async def chat_endpoint(request: ChatRequest):
    """
    Main entry point for customer chat.
    Invokes/streams LangGraph and returns the agent response.
    """
    thread_id = request.thread_id
    user_message = request.message

    # Configuration for LangGraph memory thread
    config = {"configurable": {"thread_id": thread_id}}
    input_messages = {"messages": [("user", user_message)]}
    
    # Check whether the thread was already paused before this message
    prev_snapshot = graph.get_state(config)
    prev_order_id = prev_snapshot.values.get("current_order_id") if prev_snapshot and prev_snapshot.values else None
    prev_order = get_order_by_id(prev_order_id) if prev_order_id else None
    prev_updated_at = prev_order.get("updated_at") if prev_order else None

    try:
        events = []
        # Stream the graph execution
        async for event in graph.astream(input_messages, config=config, stream_mode="values"):
            if "messages" in event and event["messages"]:
                last_msg = event["messages"][-1]
                content = getattr(last_msg, "content", None)
                if isinstance(content, str) and content.strip():
                    events.append(content)
        
        # Check if the graph is paused at an interrupt (manager_review_node)
        state_snapshot = graph.get_state(config)
        next_nodes = state_snapshot.next
        
        if "manager_review_node" in next_nodes:
            # Prefer order_id tracked in graph state, fallback to latest updated order in this thread
            order_id = state_snapshot.values.get("current_order_id") if state_snapshot.values else None
            if not order_id:
                conn = get_connection()
                cursor = conn.cursor()
                cursor.execute(
                    "SELECT order_id FROM orders WHERE customer_thread_id = ? ORDER BY updated_at DESC, order_id DESC LIMIT 1", 
                    (thread_id,)
                )
                row = cursor.fetchone()
                conn.close()
                order_id = row[0] if row else None

            current_order = get_order_by_id(order_id) if order_id else None
            is_new_or_modified = bool(
                current_order
                and current_order.get("status") == "PENDING_APPROVAL"
                and (
                    order_id != prev_order_id
                    or current_order.get("updated_at") != prev_updated_at
                )
            )
            
            final_response = events[-1] if events else "Order sent for manager approval."
            
            return {
                "response": final_response,
                "order_id": order_id,
                "status": current_order["status"] if current_order else "PENDING_APPROVAL",
                "requires_manager": is_new_or_modified,
                "message": "Order requires manager approval before cooking." if is_new_or_modified else ""
            }
        else:
            final_response = events[-1] if events else "I couldn't process that. Please try again."
            return {
                "response": final_response,
                "requires_manager": False
            }
            
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/approve")
async def manager_approve(request: ApproveRequest):
    """
    Resumes the LangGraph interrupt with the manager's decision.
    Falls back to a direct DB update if the graph checkpoint is unavailable (e.g. after server restart).
    """
    order = get_order_by_id(request.order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")

    decision_clean = request.decision.strip().lower()
    if decision_clean not in ("approve", "reject"):
        raise HTTPException(status_code=400, detail="Invalid decision. Use 'approve' or 'reject'.")
        
    thread_id = order['customer_thread_id']
    config = {"configurable": {"thread_id": thread_id}}
    
    try:
        state_snapshot = graph.get_state(config)
        paused_order_id = state_snapshot.values.get("current_order_id") if state_snapshot and state_snapshot.values else None
        can_resume = (
            state_snapshot
            and "manager_review_node" in (state_snapshot.next or ())
            and paused_order_id == request.order_id
        )

        if can_resume:
            result = await graph.ainvoke(
                Command(resume={"decision": decision_clean, "note": request.note}),
                config=config
            )
            final_msg = result["messages"][-1].content if result.get("messages") else "Order processed."
        else:
            # Direct DB fallback (e.g., server restarted and MemorySaver was cleared, or another order is paused)
            if decision_clean == "approve":
                success, db_msg = approve_order_and_deduct_stock_db(request.order_id, request.note)
            else:
                success, db_msg = reject_order_db(request.order_id, request.note)
            if not success:
                raise HTTPException(status_code=400, detail=db_msg)
            final_msg = db_msg
            status_word = "APPROVED" if decision_clean == "approve" else "REJECTED"
            _sync_graph_event(
                thread_id,
                f"Dashboard Update: Order #{request.order_id} was {status_word} by the manager. Note: {request.note or 'None'}.",
                clear_pending=True,
            )
        
        # Reload order to get updated status and items
        updated_order = get_order_by_id(request.order_id)
        if can_resume:
            expected_status = "APPROVED" if decision_clean == "approve" else "REJECTED"
            if updated_order and updated_order["status"] != expected_status:
                raise HTTPException(status_code=400, detail=final_msg)
        
        return {
            "result": final_msg,
            "order_id": request.order_id,
            "status": updated_order["status"] if updated_order else "UNKNOWN"
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/cancel")
async def cancel_order(request: CancelRequest):
    """Cancel an order and restore stock if approved."""
    order = get_order_by_id(request.order_id)
    success, message = cancel_order_db(request.order_id)
    if success:
        if order:
            _sync_graph_event(
                order["customer_thread_id"],
                f"Dashboard Update: Order #{request.order_id} has been CANCELLED by the manager/dashboard. Any reserved stock has been restored.",
                clear_pending=True,
            )
        return {"message": message}
    else:
        raise HTTPException(status_code=400, detail=message)

@app.post("/partial-approve")
async def partial_approve(request: PartialApproveRequest):
    """Resumes the LangGraph interrupt with a partial approval decision."""
    order = get_order_by_id(request.order_id)
    if not order:
        raise HTTPException(status_code=404, detail="Order not found")
        
    thread_id = order['customer_thread_id']
    config = {"configurable": {"thread_id": thread_id}}
    
    try:
        # 1. Apply partial approval stock deduction in DB first
        success, message = partial_approve_order_db(request.order_id, request.approved_items, request.note)
        if not success:
            raise HTTPException(status_code=400, detail=message)
            
        # 2. Resume the graph only if it is currently paused on this order
        state_snapshot = graph.get_state(config)
        paused_order_id = state_snapshot.values.get("current_order_id") if state_snapshot and state_snapshot.values else None
        if (
            state_snapshot
            and "manager_review_node" in (state_snapshot.next or ())
            and paused_order_id == request.order_id
        ):
            result = await graph.ainvoke(
                Command(resume={
                    "decision": "approve",
                    "note": f"{request.note} (Partial Approval)".strip(),
                    "already_applied": True,
                    "details": message
                }),
                config=config
            )
            final_msg = result["messages"][-1].content if result.get("messages") else message
        else:
            final_msg = message
            _sync_graph_event(
                thread_id,
                f"Dashboard Update: Order #{request.order_id} was partially APPROVED by the manager. {message}",
                clear_pending=True,
            )
        
        return {
            "result": final_msg,
            "order_id": request.order_id,
            "status": "APPROVED",
            "message": message
        }
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.post("/deliver")
async def deliver_order(request: DeliverRequest):
    """Deliver an approved order."""
    order = get_order_by_id(request.order_id)
    success = deliver_order_db(request.order_id)
    if success:
        if order:
            _sync_graph_event(
                order["customer_thread_id"],
                f"Dashboard Update: Order #{request.order_id} has been marked DELIVERED.",
                clear_pending=False,
            )
        return {"message": f"Order #{request.order_id} has been delivered successfully!"}
    else:
        raise HTTPException(status_code=400, detail="Order could not be delivered (must be in APPROVED status).")

@app.post("/reset")
async def reset_database():
    """Resets the DB to seed state and clears in-memory LangGraph checkpoints."""
    try:
        reset_db_db()
        reset_graph_memory()
        return {"message": "Database and conversation memory reset successfully!"}
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))

@app.get("/diagram")
async def get_diagram():
    """Returns the LangGraph Mermaid flowchart schema."""
    try:
        mermaid_code = get_graph_diagram()
        return {"mermaid": mermaid_code}
    except Exception as e:
        return {"mermaid": ""}

# Serve static directory (mount frontend files)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

@app.get("/")
async def serve_index():
    """Serve the root index page."""
    return FileResponse(STATIC_DIR / "index.html")

if __name__ == "__main__":
    import uvicorn
    host = os.getenv("HOST", "0.0.0.0")
    port = int(os.getenv("PORT", "8000"))
    uvicorn.run(app, host=host, port=port)