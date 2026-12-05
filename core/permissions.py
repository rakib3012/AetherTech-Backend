"""PRD Section 7 permission keys and role-to-permission mappings."""

from core.constants import ROLE_ADMIN, ROLE_OPERATOR, ROLE_SUPER_ADMIN

USER_MANAGE_ADMINS = "user:manage_admins"
USER_MANAGE_OPERATORS = "user:manage_operators"
USER_RESET_OPERATOR_PASSWORD = "user:reset_operator_password"
ACCOUNT_CHANGE_OWN_PASSWORD = "account:change_own_password"

ORDER_VIEW = "order:view"
ORDER_UPDATE_STATUS = "order:update_status"
ORDER_CONFIRM_HIGH_VALUE = "order:confirm_high_value"
ORDER_CANCEL = "order:cancel"
ORDER_MARK_FAKE = "order:mark_fake"
ORDER_EDIT = "order:edit"
ORDER_CREATE_CUSTOM = "order:create_custom"
ORDER_DISPATCH = "order:dispatch"
ORDER_EXPORT = "order:export"
ORDER_DELETE = "order:delete"
ORDER_RECORD_RETURN = "order:record_return"

COURIER_RECONCILE = "courier:reconcile"

INVENTORY_VIEW = "inventory:view"
INVENTORY_STOCK_IN = "inventory:stock_in"
INVENTORY_SKU_UPDATE = "inventory:sku_update"
INVENTORY_ADJUST = "inventory:adjust"
INVENTORY_APPROVE_RESTOCK = "inventory:approve_restock"
INVENTORY_CONFIGURE = "inventory:configure"
INVENTORY_COST = "inventory:cost"
INVENTORY_SYNC_EXPORT = "inventory:sync_export"

PRODUCT_MANAGE = "product:manage"
CATALOG_MANAGE = "catalog:manage"
COUPON_MANAGE = "coupon:manage"
CMS_MANAGE = "cms:manage"

CUSTOMER_VIEW = "customer:view"
CUSTOMER_BLOCK = "customer:block"
CUSTOMER_EXPORT = "customer:export"
CAMPAIGN_SEND = "campaign:send"
MESSAGE_MANAGE = "message:manage"
REPORT_VIEW = "report:view"
SETTINGS_MANAGE = "settings:manage"
AUDIT_VIEW = "audit:view"

ALL_PERMISSIONS: tuple[str, ...] = (
    USER_MANAGE_ADMINS,
    USER_MANAGE_OPERATORS,
    USER_RESET_OPERATOR_PASSWORD,
    ACCOUNT_CHANGE_OWN_PASSWORD,
    ORDER_VIEW,
    ORDER_UPDATE_STATUS,
    ORDER_CONFIRM_HIGH_VALUE,
    ORDER_CANCEL,
    ORDER_MARK_FAKE,
    ORDER_EDIT,
    ORDER_CREATE_CUSTOM,
    ORDER_DISPATCH,
    ORDER_EXPORT,
    ORDER_DELETE,
    ORDER_RECORD_RETURN,
    COURIER_RECONCILE,
    INVENTORY_VIEW,
    INVENTORY_STOCK_IN,
    INVENTORY_SKU_UPDATE,
    INVENTORY_ADJUST,
    INVENTORY_APPROVE_RESTOCK,
    INVENTORY_CONFIGURE,
    INVENTORY_COST,
    INVENTORY_SYNC_EXPORT,
    PRODUCT_MANAGE,
    CATALOG_MANAGE,
    COUPON_MANAGE,
    CMS_MANAGE,
    CUSTOMER_VIEW,
    CUSTOMER_BLOCK,
    CUSTOMER_EXPORT,
    CAMPAIGN_SEND,
    MESSAGE_MANAGE,
    REPORT_VIEW,
    SETTINGS_MANAGE,
    AUDIT_VIEW,
)

ROLE_PERMISSIONS: dict[str, frozenset[str]] = {
    ROLE_SUPER_ADMIN: frozenset(ALL_PERMISSIONS),
    ROLE_ADMIN: frozenset(
        p
        for p in ALL_PERMISSIONS
        if p
        not in {
            USER_MANAGE_ADMINS,
            USER_RESET_OPERATOR_PASSWORD,
            ORDER_DELETE,
            INVENTORY_ADJUST,
            SETTINGS_MANAGE,
            AUDIT_VIEW,
        }
    ),
    ROLE_OPERATOR: frozenset(
        {
            ACCOUNT_CHANGE_OWN_PASSWORD,
            ORDER_VIEW,
            ORDER_UPDATE_STATUS,
            ORDER_CANCEL,
            ORDER_MARK_FAKE,
            ORDER_EDIT,
            ORDER_CREATE_CUSTOM,
            ORDER_DISPATCH,
            ORDER_RECORD_RETURN,
            INVENTORY_VIEW,
            CUSTOMER_VIEW,
            MESSAGE_MANAGE,
            REPORT_VIEW,
        }
    ),
}
