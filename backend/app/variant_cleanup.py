"""Preview and remove Shopify variants absent from a fresh supplier SKU list."""
import hashlib
import json
from fastapi import HTTPException
from . import shopify


def plan_variant_cleanup(skus, state):
    supplier_ids = [str(s.get("sku_id") or "") for s in skus]
    linked_ids = [str(v.get("ae_sku_id") or "") for v in state.values()]
    if not supplier_ids or "" in supplier_ids or len(set(supplier_ids)) != len(supplier_ids):
        raise HTTPException(409, "AliExpress did not return a complete, identifiable SKU list; no variants removed")
    if not state or "" in linked_ids or len(set(linked_ids)) != len(linked_ids):
        raise HTTPException(409, "Repair missing or duplicate supplier links before syncing variants")
    matched = [vid for vid, v in state.items() if str(v["ae_sku_id"]) in supplier_ids]
    if not matched:
        raise HTTPException(409, "No existing Shopify variants match AliExpress; review supplier links or remap the product")
    remove, protected = [], []
    for vid, row in state.items():
        if vid in matched:
            continue
        item = {"variant_id": vid, "label": row.get("label") or str(vid), "sku_id": str(row["ae_sku_id"])}
        (protected if any((row.get("locks") or {}).values()) else remove).append(item)
    fingerprint = {"supplier": sorted(supplier_ids), "shopify": sorted(
        (vid, str(v["ae_sku_id"]), v.get("label"), v.get("locks")) for vid, v in state.items())}
    token = hashlib.sha256(json.dumps(fingerprint, sort_keys=True).encode()).hexdigest()
    return {"remove": remove, "protected": protected, "matched": len(matched), "token": token}


def sync_variant_cleanup(product_id, skus, *, apply=False, token=None):
    state = shopify.get_variant_sync_state(product_id)
    plan = plan_variant_cleanup(skus, state)
    if not apply:
        return plan
    if not token or token != plan["token"]:
        raise HTTPException(409, "Variants changed since preview; preview again before removing anything")
    removed = []
    for item in plan["remove"]:
        # Recheck ownership/links/locks before each deletion, including after
        # earlier deletions in the same request. Never delete the final variant.
        current = shopify.get_variant_sync_state(product_id)
        expected = {vid: v for vid, v in state.items() if vid not in removed}
        if plan_variant_cleanup(skus, current)["token"] != plan_variant_cleanup(skus, expected)["token"]:
            raise HTTPException(409, f"Variants changed during sync; removed {len(removed)}. Refresh and preview again")
        response = shopify._shopify_request("DELETE", f"{shopify._base()}/variants/{item['variant_id']}.json",
            headers=shopify._h(), timeout=30, retry_ambiguous=False)
        if response.status_code not in (200, 204):
            raise HTTPException(502, f"Shopify did not confirm deletion; removed {len(removed)}. Refresh before retrying")
        removed.append(item["variant_id"])
    shopify._invalidate_lock_cache(product_id)
    after = shopify.get_variant_sync_state(product_id)
    if set(after) != set(state) - set(removed):
        raise HTTPException(502, "Variant sync verification failed; refresh the product before retrying")
    return {"message": f"Removed {len(removed)} unmatched variants; {len(after)} remain. {len(plan['protected'])} locked unmatched variants kept.",
            "removed": removed, "remaining": len(after), "protected": plan["protected"]}
