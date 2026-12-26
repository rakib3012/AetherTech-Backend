"""Application-wide constants for auth, cookies, roles, and security policies."""

CUSTOMER_AUTH_COOKIE = "aethertech_customer_token"
CUSTOMER_CSRF_COOKIE = "aethertech_customer_csrf"
ADMIN_AUTH_COOKIE = "aethertech_admin_token"
ADMIN_CSRF_COOKIE = "aethertech_admin_csrf"
CSRF_HEADER_NAME = "X-CSRF-Token"

CUSTOMER_JWT_AUDIENCE = "customer"
ADMIN_JWT_AUDIENCE = "admin"
JWT_ISSUER = "aethertech"
JWT_ALGORITHM = "HS256"

ROLE_SUPER_ADMIN = "super_admin"
ROLE_ADMIN = "admin"
ROLE_OPERATOR = "operator"

ALL_ROLES: tuple[str, ...] = (ROLE_SUPER_ADMIN, ROLE_ADMIN, ROLE_OPERATOR)

TRUST_LEVEL_NEW = "New"
TRUST_LEVEL_TRUSTED = "Trusted"
TRUST_LEVEL_VIP = "VIP"
TRUST_LEVEL_FLAGGED = "Flagged"

ADMIN_MAX_FAILED_ATTEMPTS = 5
ADMIN_LOCKOUT_MINUTES = 15
ADMIN_IDLE_TIMEOUT_MINUTES = 480  # 8 hours per PRD AD-01
ADMIN_SESSION_TTL_MINUTES = 60 * 12
CUSTOMER_SESSION_TTL_MINUTES = 60 * 24 * 7  # 7 days

LOGIN_RATE_LIMIT_MAX_ATTEMPTS = 10
LOGIN_RATE_LIMIT_WINDOW_SECONDS = 60
REGISTER_RATE_LIMIT_MAX_ATTEMPTS = 5
REGISTER_RATE_LIMIT_WINDOW_SECONDS = 60
CONTACT_RATE_LIMIT_MAX_ATTEMPTS = 5
CONTACT_RATE_LIMIT_WINDOW_SECONDS = 60

SETTING_SOFT_LOCK_RESERVE_WINDOW_MINUTES = "soft_lock_reserve_window_minutes"
SETTING_SOFT_LOCK_LOW_STOCK_THRESHOLD = "soft_lock_low_stock_threshold"
SETTING_DELIVERY_RATE_DHAKA = "delivery_rate_dhaka"
SETTING_DELIVERY_RATE_OUTSIDE_DHAKA = "delivery_rate_outside_dhaka"
SETTING_FREE_DELIVERY_THRESHOLD = "free_delivery_threshold"
DEFAULT_SOFT_LOCK_RESERVE_WINDOW_MINUTES = 120
DEFAULT_SOFT_LOCK_LOW_STOCK_THRESHOLD = 3
SETTING_DUPLICATE_ORDER_WINDOW_HOURS = "duplicate_order_window_hours"
DEFAULT_DUPLICATE_ORDER_WINDOW_HOURS = 24
DEFAULT_FREE_DELIVERY_THRESHOLD = "2000.00"

STOCK_LEDGER_REASONS: tuple[str, ...] = (
    "initial_stock",
    "stock_in",
    "bulk_stock_in",
    "adjustment",
    "damage",
    "order_confirm",
    "order_cancel_restore",
    "order_fake_restore",
    "return_restock",
)
