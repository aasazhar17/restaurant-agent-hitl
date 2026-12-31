"""Centralized configuration and business rules for AAS Restaurant."""
import os
from pathlib import Path
from dotenv import load_dotenv

load_dotenv()

BASE_DIR = Path(__file__).resolve().parent
DATA_DIR = BASE_DIR / "data"
DB_PATH = os.getenv("DATABASE_PATH", str(DATA_DIR / "restaurant.db"))

# LLM Configuration
GROQ_API_KEY = os.getenv("GROQ_API_KEY", "")
PRIMARY_MODEL = os.getenv("GROQ_MODEL", "openai/gpt-oss-120b")
FALLBACK_MODEL = os.getenv("GROQ_FALLBACK_MODEL", "openai/gpt-oss-20b")

# Runtime Mode
APP_ENV = os.getenv("APP_ENV", "development").lower()
SANDBOX_PAYMENTS = os.getenv("SANDBOX_PAYMENTS", "true").lower() in ("1", "true", "yes")
ENFORCE_STAFF_AUTH = os.getenv("ENFORCE_STAFF_AUTH", "true").lower() in ("1", "true", "yes")

# Configurable Business Rules (stored as defaults and synced with system_settings table)
DEFAULT_SETTINGS = {
    "tax_rate_percent": float(os.getenv("TAX_RATE_PERCENT", "5.0")),
    "high_value_order_threshold": float(os.getenv("HIGH_VALUE_ORDER_THRESHOLD", "1500.0")),
    "max_auto_discount_percent": float(os.getenv("MAX_AUTO_DISCOUNT_PERCENT", "0.0")),
    "max_manager_discount_percent": float(os.getenv("MAX_MANAGER_DISCOUNT_PERCENT", "25.0")),
    "large_refund_threshold": float(os.getenv("LARGE_REFUND_THRESHOLD", "300.0")),
    "stock_reservation_ttl_minutes": int(os.getenv("STOCK_RESERVATION_TTL_MINUTES", "15")),
    "low_stock_default_reorder": int(os.getenv("LOW_STOCK_DEFAULT_REORDER", "5")),
    "currency_symbol": "₹",
    "restaurant_name": "AAS Restaurant",
    "payment_mode": "SANDBOX" if SANDBOX_PAYMENTS else "LIVE_NOT_CONFIGURED",
}

# Security & Rate Limiting
RATE_LIMIT_REQUESTS = int(os.getenv("RATE_LIMIT_REQUESTS", "60"))
RATE_LIMIT_WINDOW_SECONDS = int(os.getenv("RATE_LIMIT_WINDOW_SECONDS", "60"))
SESSION_TOKEN_TTL_HOURS = int(os.getenv("SESSION_TOKEN_TTL_HOURS", "12"))

# Default bootstrap staff accounts (ONLY used when DB has zero staff users; override via env in production!)
BOOTSTRAP_ADMIN_USER = os.getenv("ADMIN_USERNAME", "admin")
BOOTSTRAP_ADMIN_PASS = os.getenv("ADMIN_PASSWORD", "Admin@12345")
BOOTSTRAP_MANAGER_USER = os.getenv("MANAGER_USERNAME", "manager")
BOOTSTRAP_MANAGER_PASS = os.getenv("MANAGER_PASSWORD", "Manager@12345")
BOOTSTRAP_KITCHEN_USER = os.getenv("KITCHEN_USERNAME", "kitchen")
BOOTSTRAP_KITCHEN_PASS = os.getenv("KITCHEN_PASSWORD", "Kitchen@12345")
BOOTSTRAP_STAFF_USER = os.getenv("STAFF_USERNAME", "staff")
BOOTSTRAP_STAFF_PASS = os.getenv("STAFF_PASSWORD", "Staff@12345")

# Logging
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO").upper()
