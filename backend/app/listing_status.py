"""Conservative supplier availability checks shared by scans and syncs."""
from decimal import Decimal, InvalidOperation

from fastapi import HTTPException


def is_listing_dead(raw):
    """Unknown is an error, never an instruction to zero stock or clear a flag.

    Missing prices alone do not establish that a listing was removed. Only
    AliExpress's explicit all-SKU-unsaleable response confirms unavailability
    for the requested destination. A later priced response recovers it.
    """
    if isinstance(raw, dict) and not raw.get("error_response"):
        response = raw.get("aliexpress_ds_product_get_response")
        if isinstance(response, dict) and not response.get("result"):
            if (str(response.get("rsp_code")) == "604"
                    and str(response.get("rsp_msg", "")).strip().casefold() == "all sku unsaleable"):
                return True
        elif raw.get("product_id") and isinstance(raw.get("skus"), list):
            prices = [raw.get("sale_price"), raw.get("original_price")]
            for sku in raw["skus"]:
                if isinstance(sku, dict):
                    prices.extend([sku.get("sale_price"), sku.get("price")])
            for price in prices:
                try:
                    value = Decimal(str(price))
                    if value.is_finite() and value > 0:
                        return False
                except (InvalidOperation, ValueError, TypeError):
                    continue
    raise HTTPException(502, "AliExpress availability could not be verified. "
                        "Listing status and inventory were left unchanged; retry later.")
