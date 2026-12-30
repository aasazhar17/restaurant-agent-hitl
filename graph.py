import json
import re
import traceback
from typing import Literal, Optional
from langgraph.graph import StateGraph, END, MessagesState
from langgraph.checkpoint.memory import MemorySaver
from langchain_core.messages import HumanMessage, AIMessage, ToolMessage, SystemMessage
from langchain_groq import ChatGroq
from langchain_core.runnables import RunnableConfig
from dotenv import load_dotenv
import os
from db import get_connection, get_order_by_id

# Load environment variables (API key)
load_dotenv()

# --- 1. Import our tools from tools.py ---
from tools import (
    get_menu,
    get_my_orders,
    check_item_availability,
    check_order_feasibility,
    create_order,
    get_order_status,
    modify_order,
    update_order_status,
    cancel_order
)

# --- 2. Define Extended State ---
class AgentState(MessagesState):
    current_order_id: Optional[int] = None
    pending_approval: bool = False

# --- Tools List Definition (Customer-facing LLM CANNOT call update_order_status) ---
# True HITL enforcement: only manager_review_node / manager API endpoints can approve or reject.
tools = [
    get_menu,
    get_my_orders,
    check_item_availability,
    check_order_feasibility,
    create_order,
    get_order_status,
    modify_order,
    cancel_order
]

# --- 3. Initialize Groq Model ---
GROQ_API_KEY = os.getenv("GROQ_API_KEY")
PRIMARY_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
FALLBACK_MODEL = os.getenv("GROQ_FALLBACK_MODEL", "openai/gpt-oss-20b")
if not GROQ_API_KEY:
    print("CRITICAL: GROQ_API_KEY not found in .env file!")
    model_with_tools = None
else:
    try:
        primary_model = ChatGroq(
            model=PRIMARY_MODEL,
            temperature=0,
            api_key=GROQ_API_KEY
        )
        fallback_model = ChatGroq(
            model=FALLBACK_MODEL,
            temperature=0,
            api_key=GROQ_API_KEY
        )
        primary_with_tools = primary_model.bind_tools(tools)
        fallback_with_tools = fallback_model.bind_tools(tools)
        model_with_tools = primary_with_tools.with_fallbacks([fallback_with_tools])
        print(f"Groq model '{PRIMARY_MODEL}' with tools (and '{FALLBACK_MODEL}' fallback) initialized successfully!")
    except Exception as e:
        print(f"Groq initialization failed: {e}")
        model_with_tools = None

def get_clarification_prompt(user_message: str) -> Optional[str]:
    """Return a clarification question for generic menu requests like 'pizza' or 'burger'."""
    if not user_message or not isinstance(user_message, str):
        return None

    message = user_message.strip().lower()
    if not message:
        return None

    # Do not hijack status checks, cancellations, modifications, menu questions, or non-ordering queries
    non_order_intents = [
        "status", "track", "cancel", "where is", "order #", "modify order", "change order",
        "menu", "price", "cost", "how much", "available", "have", "list", "options",
        "recommend", "suggest", "discount", "promo", "coupon", "payment", "pay", "which", "what"
    ]
    if any(phrase in message for phrase in non_order_intents) or "?" in message and not any(
        w in message for w in ["order", "want", "give", "get", "add"]
    ):
        return None

    conn = get_connection()
    cursor = conn.cursor()
    cursor.execute("SELECT name FROM menu WHERE is_active = 1")
    menu_items = [row[0] for row in cursor.fetchall()]
    conn.close()

    mentioned_items = [item for item in menu_items if item.lower() in message]

    category_aliases = {
        "pizza": ["pizza"],
        "burger": ["burger"],
        "shake": ["shake"],
        "fries": ["fries"],
        "drink": ["drink", "coke", "cola", "soda"],
    }

    category_keywords = {
        "pizza": ["pizza"],
        "burger": ["burger"],
        "shake": ["shake"],
        "fries": ["fries"],
        "drink": ["coca-cola", "cola", "coke", "shake", "drink", "soda", "juice"],
    }

    matched_categories = []
    for category, aliases in category_aliases.items():
        if any(re.search(rf"\b{re.escape(alias)}s?\b", message) for alias in aliases):
            matched_categories.append(category)

    if not matched_categories:
        return None

    clarification_parts = []
    for category in matched_categories:
        keywords = category_keywords[category]
        relevant_items = [
            item for item in menu_items
            if any(kw in item.lower() for kw in keywords)
        ]
        if not relevant_items:
            continue

        # Skip this category if the user already specified an exact menu item in it
        if any(item in mentioned_items for item in relevant_items):
            continue

        options = ", ".join(relevant_items)
        if category == "pizza":
            clarification_parts.append(
                f"Which pizza flavor/type would you like? We currently have: {options}. Please tell me the exact flavor and quantity."
            )
        elif category == "drink":
            clarification_parts.append(
                f"Which drink would you like? We currently have: {options}. Please tell me the exact drink and quantity."
            )
        else:
            clarification_parts.append(
                f"Which {category} would you like? We currently have: {options}. Please tell me the exact item and quantity."
            )

    if not clarification_parts:
        return None

    return "I can help with that. " + " ".join(clarification_parts)

# --- 5. System Prompt to guide the Agent ---
SYSTEM_PROMPT = SystemMessage(
    content="""You are a professional, honest restaurant ordering assistant for AAS Restaurant.
    RULES & AVAILABLE TOOLS:
    1. get_menu(): Fetch the exact live menu items, INR prices (₹), and available stock. Call this whenever the customer asks what is available, asks for prices, or needs alternatives.
    2. get_my_orders(): Fetch ALL orders belonging to the current customer session (IDs, statuses, items, exact INR totals, manager notes). Call this when the customer asks about "my order" without giving an order ID.
    3. check_item_availability(item_name, qty): Check if a single item is available.
    4. check_order_feasibility(items_json, order_id): Check if the entire cart/combination of items is feasible against live stock. Always call this BEFORE creating or modifying an order. For modifying an order, pass the optional `order_id`.
    5. create_order(items_json): Place a new order (status starts as PENDING_APPROVAL for manager review). Automatically retrieves the thread context and validates stock.
    6. modify_order(order_id, new_items_json): Modify items in an existing order (resets status to PENDING_APPROVAL).
    7. get_order_status(order_id): Fetch the REAL live status, items, exact INR total, and manager note from the database.
    8. cancel_order(order_id): Cancel an order when the customer explicitly requests cancellation.

    NOTE: Manager approval and rejection happen strictly through the Manager HITL Dashboard. You do NOT have permission to approve or reject orders yourself.

    CRITICAL GROUNDING & HONESTY RULES (NEVER VIOLATE):
    - ALWAYS call get_order_status(order_id) (or get_my_orders() if no ID was given) before answering ANY question about an order's status, total price, cancellation, rejection, or why something happened — the manager may have updated the order from the dashboard since the last message. Never guess or rely only on chat history.
    - NEVER invent menu items (such as salads, desserts, combos, etc.) — only mention items returned by get_menu().
    - NEVER invent or accept promo codes, coupons, or discounts. AAS Restaurant does NOT currently support promo codes or discounts through chat. Politely inform the customer that prices are as listed on the menu and no discount code can be applied.
    - NEVER create a new order unless the customer explicitly confirms they want to place a new order with specific items and quantities. Do NOT place duplicate orders while discussing discounts or complaints.
    - NEVER invent payment links, URLs (like example.com), QR codes, UPI IDs, card/wallet gateways, email/SMS receipts, or delivery estimates. Online payment is NOT integrated yet — politely tell the customer that payment is currently handled at the restaurant (cash or card) upon pickup/delivery.
    - Keep replies friendly, concise, and clear. Match the customer's language (English or Hinglish) when helpful. Avoid large markdown tables; use short plain bullet points instead.
    - If the customer's request is generic or ambiguous (for example: 'I want pizza', 'give me a burger'), do NOT create an order yet. Ask a clarification question first and offer the relevant menu options from get_menu().
    - Always call check_order_feasibility BEFORE calling create_order or modify_order.
    - items_json must be a JSON string of a list. Example: '[{"name": "Veg Burger", "qty": 2}]'
    - Never invent order IDs. If the customer asks for status, modification, or cancellation without an order ID, call get_my_orders() first.
    """
)

# --- 6. Agent Node (LLM Call) ---
def agent_node(state: AgentState, config: RunnableConfig):
    if model_with_tools is None:
        return {"messages": [AIMessage(content="❌ System Error: LLM not configured. Please check API key.")]}

    messages = state['messages']

    # Ensure System Prompt is always at the beginning
    if not messages or not isinstance(messages[0], SystemMessage):
        messages = [SYSTEM_PROMPT] + list(messages)

    latest_user_message = None
    for message in reversed(messages):
        if isinstance(message, HumanMessage):
            latest_user_message = message.content
            break

    if latest_user_message:
        clarification_prompt = get_clarification_prompt(latest_user_message)
        if clarification_prompt:
            return {"messages": [AIMessage(content=clarification_prompt)]}
    
    try:
        response = model_with_tools.invoke(messages)
        return {"messages": [response]}
    except Exception as e:
        print("=" * 60)
        print("=== LLM ERROR OCCURRED ===")
        traceback.print_exc()
        print("=" * 60)
        err_name = type(e).__name__
        if err_name == "RateLimitError":
            error_msg = "Sorry, the AI service is temporarily busy (rate limit). Please wait a few seconds and try again."
        elif err_name == "AuthenticationError":
            error_msg = "System Error: Invalid Groq API key configured on the server."
        else:
            error_msg = f"Sorry, I encountered a technical error ({err_name}). Please try again."
        return {"messages": [AIMessage(content=error_msg)]}

# --- 7. Tools Node (Executes tool calls and updates state) ---
def tools_node(state: AgentState, config: RunnableConfig):
    messages = state['messages']
    last_message = messages[-1]
    tool_calls = getattr(last_message, 'tool_calls', [])
    
    if not tool_calls:
        return {"messages": []}
    
    outputs = []
    new_order_id = state.get('current_order_id')
    pending_flag = state.get('pending_approval', False)
    
    for tool_call in tool_calls:
        tool_name = tool_call['name']
        tool_args = tool_call['args']
        
        for t in tools:
            if t.name == tool_name:
                try:
                    # Pass the config to the tool in case it requires it
                    result = t.invoke(tool_args, config=config)
                    result_str = str(result)
                    
                    # --- State Management: Extract order ID & set pending flag only on success ---
                    if tool_name == "create_order":
                        match = re.search(r"Order created with ID:\s*(\d+)", result_str)
                        if match:
                            new_order_id = int(match.group(1))
                            pending_flag = True
                    elif tool_name == "modify_order":
                        match = re.search(r"Order #(\d+)\s+modified successfully", result_str)
                        if match:
                            new_order_id = int(match.group(1))
                            pending_flag = True
                    elif tool_name == "update_order_status":
                        if "failed:" not in result_str.lower() and ("APPROVED" in result_str or "REJECTED" in result_str):
                            pending_flag = False
                    elif tool_name == "cancel_order":
                        if "CANCELLED successfully" in result_str:
                            pending_flag = False
                    
                    outputs.append(ToolMessage(content=result_str, tool_call_id=tool_call['id']))
                    break
                except Exception as e:
                    error_msg = f"Tool {tool_name} failed: {str(e)}"
                    outputs.append(ToolMessage(content=f"Error: {error_msg}", tool_call_id=tool_call['id']))
                    print(f"Tool Error: {error_msg}")
    
    return {
        "messages": outputs,
        "current_order_id": new_order_id,
        "pending_approval": pending_flag
    }

# --- 8. Manager Review Node (HITL Interrupt) ---
def manager_review_node(state: AgentState):
    order_id = state.get('current_order_id')
    if not order_id:
        return {
            "messages": [AIMessage(content="System Error: Order ID missing. Please start over.")],
            "pending_approval": False
        }
    
    from langgraph.types import interrupt
    interrupt_value = {
        "order_id": order_id,
        "message": f"Manager, please approve or reject Order #{order_id}."
    }
    
    # Pause graph execution and await Command(resume=...)
    # IMPORTANT: Do not wrap interrupt() in a try-except block because LangGraph uses a special exception to signal interrupt.
    decision_data = interrupt(interrupt_value)
    
    # Check if the resume value is a manager decision
    if isinstance(decision_data, dict) and "decision" in decision_data:
        decision = decision_data.get("decision", "reject")
        note = decision_data.get("note", "")

        # If the API endpoint already applied a partial approval in DB, don't re-invoke update_order_status
        if decision_data.get("already_applied"):
            result = decision_data.get("details", f"Order #{order_id} updated.")
        else:
            try:
                result = update_order_status.invoke({
                    "order_id": order_id,
                    "decision": decision,
                    "note": note
                })
            except Exception as e:
                result = f"Failed to update order: {str(e)}"

        return {
            "messages": [AIMessage(content=f"Manager decision processed: {decision.upper()}. Details: {result}")],
            "pending_approval": False
        }
    else:
        # The interrupt was resumed by a customer chat message, not a manager decision.
        # We route back to the agent without rejecting the order.
        return {
            "pending_approval": True
        }

# --- 9. Routing Functions ---
def should_continue(state: AgentState) -> Literal["tools_node", "manager_review_node", END]:
    messages = state['messages']
    if messages and hasattr(messages[-1], 'tool_calls') and messages[-1].tool_calls:
        return "tools_node"
    # If the order is still pending approval in the DB, route back to manager_review_node to interrupt/pause again.
    if state.get('pending_approval', False):
        order_id = state.get('current_order_id')
        if order_id:
            order = get_order_by_id(order_id)
            if order and order.get('status') == 'PENDING_APPROVAL':
                return "manager_review_node"
    return END

def after_tools_router(state: AgentState) -> Literal["manager_review_node", "agent", END]:
    if state.get('pending_approval', False):
        return "manager_review_node"
    
    # Check if there is a ToolMessage that needs agent response
    for msg in reversed(state['messages']):
        if isinstance(msg, ToolMessage):
            return "agent"
            
    return END

# --- 10. Build the StateGraph ---
builder = StateGraph(AgentState)

# Add nodes
builder.add_node("agent", agent_node)
builder.add_node("tools_node", tools_node)
builder.add_node("manager_review_node", manager_review_node)

# Entry point
builder.set_entry_point("agent")

# Conditional edges
builder.add_conditional_edges(
    "agent",
    should_continue,
    {
        "tools_node": "tools_node",
        "manager_review_node": "manager_review_node",
        END: END
    }
)

builder.add_conditional_edges(
    "tools_node",
    after_tools_router,
    {
        "manager_review_node": "manager_review_node",
        "agent": "agent",
        END: END
    }
)

# Go back to agent to report outcome after approval resume
builder.add_edge("manager_review_node", "agent")

# --- 11. Compile with Checkpointer ---
memory = MemorySaver()
graph = builder.compile(checkpointer=memory)

def get_graph_diagram():
    return graph.get_graph().draw_mermaid()


def reset_graph_memory():
    """Clear all in-memory LangGraph thread checkpoints (used on system reset)."""
    if hasattr(memory, "storage"):
        memory.storage.clear()
    if hasattr(memory, "writes"):
        memory.writes.clear()


if __name__ == "__main__":
    print("Graph compiled successfully with MemorySaver!")