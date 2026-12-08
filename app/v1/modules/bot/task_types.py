from enum import Enum


class TaskType(str, Enum):
    CREATE_ESTIMATE = "create_estimate"
    ESTIMATE_HISTORY_EXPORT = "estimate_history_export"
    INVOICE_HISTORY_LOOKUP = "invoice_history_lookup"
    PRODUCT_HISTORY_MEMORY = "product_history_memory"
    STOCK_MATERIAL_PRICING = "stock_material_pricing"
    JOB_CHARGES_PRICING = "job_charges_pricing"
    STOCK_MATERIAL_REFRESH = "stock_material_refresh"
    STOCK_MATERIAL_SEARCH = "stock_material_search"
    JOB_CHARGES_REFRESH = "job_charges_refresh"
    JOB_METHODS = "job_methods"
