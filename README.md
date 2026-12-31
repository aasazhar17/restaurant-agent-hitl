# AAS Restaurant — AI Restaurant Management System (v3.0)

A production-oriented, full-stack restaurant management platform powered by **LangGraph AI**, **Human-in-the-Loop (HITL) approval**, **persistent SQLite checkpointing**, **backend RBAC**, **atomic inventory control**, **Kitchen Display System (KDS)**, **dine-in table management**, **food safety & complaint escalation**, **sandbox payments/refunds with idempotency**, and **verified Profit & Loss analytics**.

## Architecture Overview

```text
restaurant_bot/
├── config.py             # Environment config, thresholds, business rules
├── security.py           # scrypt hashing, opaque tokens, RBAC, rate limiter, injection/abuse guards
├── checkpointer.py       # Persistent SQLiteCheckpointer (HITL interrupts survive restarts!)
├── db.py                 # Versioned SQLite migrations (20+ tables), WAL, FKs, fuzzy matching, audit log
├── services/
│   ├── inventory.py      # Atomic reservations, expiry, deduction, waste, quarantine, ledger
│   ├── orders.py         # 12-state order lifecycle, snapshots, tax, KDS, dine-in tables
│   ├── payments.py       # SANDBOX payment & refund lifecycle, idempotency, over-refund cap
│   ├── complaints.py     # Food safety classification, incident logging, ₹ scoping, escalation
│   └── analytics.py      # Verified P&L, suspicious alerts, generic manager_approvals queue
├── tools.py              # 15 validated, session-isolated AI tools (+ internal-only HITL tool)
├── graph.py              # Typed LangGraph StateGraph (intent -> agent -> tools -> HITL pause/resume)
├── schemas.py            # Strict Pydantic request/response models
├── server.py             # FastAPI REST API with backend RBAC & security headers
├── main.py               # Entry point (reads HOST/PORT for Render)
├── static/               # Responsive dark glassmorphic Operations Console + Customer Chat
├── test_system.py        # Core order lifecycle & stock tests
├── test_edge_cases.py    # Security, thread isolation, validation & clarification tests
└── test_enterprise.py    # Enterprise 40-scenario suite (RBAC, concurrency, food safety, persistence)
```

## Key Environment Variables

Create a `.env` file locally (or set in Render Dashboard — **never commit `.env`**):

```env
GROQ_API_KEY="your-groq-api-key"
GROQ_MODEL="openai/gpt-oss-120b"
GROQ_FALLBACK_MODEL="openai/gpt-oss-20b"

# Payments & Business Rules
UPI_VPA="mohammadali8587@sbi"
UPI_PAYEE_NAME="AZHAR ALI"
UPI_PAYMENT_TTL_MINUTES="15"
CASH_AT_COUNTER_ENABLED="true"

# Optional: Enable Razorpay for automatic webhook-verified UPI/Card & real gateway refunds
RAZORPAY_KEY_ID=""
RAZORPAY_KEY_SECRET=""
RAZORPAY_WEBHOOK_SECRET=""

SANDBOX_PAYMENTS="true"  # Automatically disabled when APP_ENV="production"
TAX_RATE_PERCENT="5.0"
HIGH_VALUE_ORDER_THRESHOLD="1500.0"
MAX_MANAGER_DISCOUNT_PERCENT="25.0"
LARGE_REFUND_THRESHOLD="300.0"
STOCK_RESERVATION_TTL_MINUTES="15"

# Staff Bootstrap Credentials (override in production!)
ADMIN_USERNAME="admin"
ADMIN_PASSWORD="change-me-admin"
MANAGER_USERNAME="manager"
MANAGER_PASSWORD="change-me-manager"
KITCHEN_USERNAME="kitchen"
KITCHEN_PASSWORD="change-me-kitchen"
STAFF_USERNAME="staff"
STAFF_PASSWORD="change-me-staff"
```

## Running Locally

```powershell
# 1. Run all automated test suites
.\venv\Scripts\python.exe test_system.py
.\venv\Scripts\python.exe test_edge_cases.py
.\venv\Scripts\python.exe test_enterprise.py

# 2. Start the server
.\venv\Scripts\python.exe main.py
```

Open:
- **App:** `http://127.0.0.1:8000`
- **API Docs:** `http://127.0.0.1:8000/docs`
- **Health:** `http://127.0.0.1:8000/health`

## Database Migration & Rollback Strategy
- `init_db()` runs **idempotent** versioned migrations tracked in `schema_migrations`, safely adding new columns/tables and backfilling legacy v1 `orders` into `order_items` snapshots without dropping existing data.
- Before upgrading production, back up `data/restaurant.db` (`cp data/restaurant.db data/restaurant.db.bak`). To roll back, restore the `.bak` file and deploy the previous Git commit.

## Important Honest Note on Payments & Production
- Payment endpoints run strictly in **`SANDBOX`** mode (clearly labeled in UI, API, and DB `is_sandbox=1`). No real money is moved and no fake external gateway URLs are generated.
- Before accepting real customers/money: integrate a real payment gateway (e.g., Razorpay/Stripe webhooks), migrate SQLite to managed PostgreSQL (Render Postgres), set strong random staff passwords via env vars, and enable HTTPS-only cookies (`secure=True`).
