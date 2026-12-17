"""
shopify.py – complete with all functions needed by main.py.
Now includes per-variant SKU image upload via Shopify Images API.
"""

import re
import time
import logging
import requests
from fastapi import HTTPException
from .config import get_settings
import time as _time

import threading

logger = logging.getLogger(__name__)
settings = get_settings()

_cached_token = None
_token_expires_at = 0

_rate_lock = threading.Lock()
_last_call_time = 0.0
MIN_INTERVAL = 0.55  # ~1.8 req/sec, safely under Shopify's 2/sec sustained limit
_product_price_locks = {}
_product_price_locks_guard = threading.Lock()


def _product_price_lock(product_id):
    with _product_price_locks_guard:
        return _product_price_locks.setdefault(str(product_id), threading.RLock())


def product_price_lock(product_id):
    return _product_price_lock(product_id)


# ─────────────────────────────────────────────
# TOKEN
# ─────────────────────────────────────────────
def _get_shopify_token(force_refresh=False):
    global _cached_token, _token_expires_at
    if not force_refresh and _cached_token and time.time() < _token_expires_at - 60:
        return _cached_token
    if not settings.SHOPIFY_CLIENT_ID or not settings.SHOPIFY_CLIENT_SECRET:
        raise HTTPException(500, "SHOPIFY_CLIENT_ID / SHOPIFY_CLIENT_SECRET missing")
    shop = settings.SHOPIFY_STORE.replace(".myshopify.com", "").strip()
    try:
        res = requests.post(
            f"https://{shop}.myshopify.com/admin/oauth/access_token",
            headers={"Content-Type": "application/x-www-form-urlencoded"},
            data={
                "grant_type": "client_credentials",
                "client_id": settings.SHOPIFY_CLIENT_ID,
                "client_secret": settings.SHOPIFY_CLIENT_SECRET,
            },
            timeout=15,
        )
        res.raise_for_status()
        body = res.json()
        _cached_token = body["access_token"]
        _token_expires_at = time.time() + body.get("expires_in", 86399)
        return _cached_token
    except Exception as e:
        raise HTTPException(502, "Shopify token request failed") from e

def get_shopify_token():
    return _get_shopify_token()

def _base():
    shop = settings.SHOPIFY_STORE.replace(".myshopify.com", "").strip()
    return f"https://{shop}.myshopify.com/admin/api/{settings.SHOPIFY_API_VERSION}"

def _h():
    return {"X-Shopify-Access-Token": _get_shopify_token(), "Content-Type": "application/json"}

# ─────────────────────────────────────────────
# EXISTENCE & LOOKUP
# ─────────────────────────────────────────────
def check_product_exists_in_shopify(title: str) -> bool:
    if not settings.SHOPIFY_STORE:
        return False
    try:
        res = _shopify_request(
            "GET", f"{_base()}/products.json",
            params={"title": title, "limit": 1, "fields": "id,title"},
            headers=_h(), timeout=15,
        )
        res.raise_for_status()
        return len(res.json().get("products", [])) > 0
    except Exception as exc:
        cause = exc
        response = None
        causes = []
        while cause is not None and response is None:
            causes.append(cause)
            response = getattr(cause, "response", None)
            cause = cause.__cause__
        detail = "Could not check Shopify for an existing product; please retry shortly"
        if response is not None:
            logger.error("Shopify product existence check failed with HTTP %s", response.status_code)
            status = response.status_code
            if status in (400, 401):
                detail = "Shopify rejected authentication or the request (HTTP %s). Check the server's SHOPIFY_STORE, SHOPIFY_CLIENT_ID and SHOPIFY_CLIENT_SECRET, then restart the backend." % status
            elif status == 403:
                detail = "Shopify denied access (HTTP 403). Check the app installation and product access permissions for the server's configured store."
            elif status == 404:
                detail = "Shopify endpoint not found (HTTP 404). Check the server's SHOPIFY_STORE and SHOPIFY_API_VERSION."
            elif status == 429:
                detail = "Shopify rate limit reached after retries. Wait briefly and retry the import."
            elif status >= 500:
                detail = "Shopify is unavailable (HTTP %s). Please retry shortly." % status
        else:
            logger.error("Shopify product existence check failed (%s)", type(causes[-1]).__name__)
            if any(isinstance(c, requests.exceptions.SSLError) for c in causes):
                detail = "The server could not verify Shopify's TLS certificate. Check the server CA certificates and HTTPS proxy configuration."
            elif any(isinstance(c, requests.Timeout) for c in causes):
                detail = "The server timed out connecting to Shopify. Check outbound HTTPS connectivity and retry."
            elif any(isinstance(c, requests.ConnectionError) for c in causes):
                detail = "The server could not connect to Shopify. Check SHOPIFY_STORE, DNS and outbound HTTPS access."
            elif isinstance(exc, HTTPException) and exc.status_code == 500:
                detail = "Shopify credentials are missing on the server. Set SHOPIFY_CLIENT_ID and SHOPIFY_CLIENT_SECRET, then restart the backend."
        raise HTTPException(502, detail) from exc

def get_shopify_product_by_aliexpress_id(aliexpress_id: str) -> dict | None:
    if not settings.SHOPIFY_STORE:
        return None
    try:
        res = requests.get(
            f"{_base()}/products.json",
            params={
                "fields": "id,title,metafields",
                "metafield[namespace]": "aliexpress",
                "metafield[key]": "product_id",
                "metafield[value]": aliexpress_id
            },
            headers=_h(), timeout=15,
        )
        res.raise_for_status()
        products = res.json().get("products", [])
        return products[0] if products else None
    except Exception:
        return None

def get_all_shopify_imported_products() -> list:
    if not settings.SHOPIFY_STORE:
        return []
    products = []
    url = f"{_base()}/products.json?limit=250&fields=id,title,tags,status,metafields"
    token = _get_shopify_token()
    while url:
        try:
            res = requests.get(url, headers={"X-Shopify-Access-Token": token})
            res.raise_for_status()
            data = res.json()
            for p in data.get("products", []):
                if "aliexpress-import" in p.get("tags", ""):
                    ae_id = None
                    for mf in p.get("metafields", []):
                        if mf.get("namespace") == "aliexpress" and mf.get("key") == "product_id":
                            ae_id = mf.get("value")
                            break
                    products.append({
                        "shopify_id": str(p["id"]),
                        "title": p["title"],
                        "aliexpress_id": ae_id,
                        "status": p.get("status", "draft")
                    })
            link_header = res.headers.get("Link", "")
            next_match = re.search(r'<([^>]+)>;\s*rel="next"', link_header)
            url = next_match.group(1) if next_match else None
        except Exception as e:
            print(f"[Shopify] Fetch error: {e}")
            break
    return products

# ─────────────────────────────────────────────
# RATING HELPERS
# ─────────────────────────────────────────────
def _upsert_metafield(shopify_id: str, namespace: str, key: str, value: str, mf_type: str) -> bool:
    try:
        res = requests.get(
            f"{_base()}/products/{shopify_id}/metafields.json",
            params={"namespace": namespace, "key": key},
            headers=_h(), timeout=15,
        )
        res.raise_for_status()
        existing = res.json().get("metafields", [])
        payload = {"metafield": {"namespace": namespace, "key": key, "value": value, "type": mf_type}}
        if existing:
            mf_id = existing[0]["id"]
            r2 = requests.put(f"{_base()}/metafields/{mf_id}.json", json=payload, headers=_h())
        else:
            r2 = requests.post(f"{_base()}/products/{shopify_id}/metafields.json", json=payload, headers=_h())
        r2.raise_for_status()
        return True
    except Exception as e:
        print(f"[Shopify] Metafield error: {e}")
        return False

def save_rating_to_shopify(shopify_id: str, rating: str) -> dict:
    if not shopify_id or not rating:
        return {"metafield": False, "tag": False, "description": False}
    r = str(rating).strip()
    rating_json = f'{{"scale_min":"1.0","scale_max":"5.0","value":"{r}"}}'
    mf_ok = _upsert_metafield(shopify_id, "reviews", "rating", rating_json, "rating")
    _upsert_metafield(shopify_id, "custom", "rating", r, "number_decimal")
    return {"metafield": mf_ok, "tag": False, "description": False}

# ─────────────────────────────────────────────
# SKU IMAGE HELPERS
# ─────────────────────────────────────────────

def _upload_image_to_shopify(shopify_product_id: str, image_url: str, alt: str = "") -> int | None:
    """
    Upload an image URL to a Shopify product.
    Returns the new Shopify image ID, or None on failure.
    """
    try:
        payload = {"image": {"src": image_url, "alt": alt}}
        res = _shopify_request("POST",
            f"{_base()}/products/{shopify_product_id}/images.json",
            json=payload,
            headers=_h(),
            timeout=30,
        )
        res.raise_for_status()
        return res.json().get("image", {}).get("id")
    except Exception as e:
        print(f"[Shopify][Image] Upload failed for {image_url}: {e}")
        return None



# def attach_sku_images_to_product(shopify_product_id: str, aliexpress_skus: list, shopify_variants: list) -> int:
#     if not aliexpress_skus or not shopify_variants:
#         return 0

#     locked_variant_ids = get_locked_variant_ids(shopify_product_id, "image")
#     url_to_image_id: dict[str, int] = {}
#     attached = 0

#     for i, shopify_variant in enumerate(shopify_variants):
#         if shopify_variant["id"] in locked_variant_ids:
#             continue
#         if i >= len(aliexpress_skus):
#             break

#         ae_sku = aliexpress_skus[i]
#         img_url = ae_sku.get("image")
#         if not img_url:
#             continue

#         if img_url not in url_to_image_id:
#             image_id = _upload_image_to_shopify(shopify_product_id, img_url, alt=ae_sku.get("label", ""))
#             if image_id:
#                 url_to_image_id[img_url] = image_id
#             else:
#                 continue
#         else:
#             image_id = url_to_image_id[img_url]

#         variant_id = shopify_variant["id"]
#         try:
#             res = requests.put(
#                 f"{_base()}/variants/{variant_id}.json",
#                 json={"variant": {"id": variant_id, "image_id": image_id}},
#                 headers=_h(),
#                 timeout=15,
#             )
#             res.raise_for_status()
#             attached += 1
#             print(f"[Shopify][Image] Variant {variant_id} ← image {image_id} ({ae_sku.get('label','')})")
#         except Exception as e:
#             print(f"[Shopify][Image] Variant link failed for {variant_id}: {e}")

#     return attached



def attach_sku_images_to_product(shopify_product_id: str, aliexpress_skus: list, shopify_variants: list) -> int:
    # A newly created product can have incomplete image attachment on the first
    # pass. Re-read variants so retries touch only missing, unlocked images.
    attached = 0
    for attempt in range(3):
        result = backfill_sku_images(shopify_product_id, aliexpress_skus)
        attached += result["attached"]
        if not result.get("remaining"):
            break
        if attempt < 2:
            time.sleep(attempt + 1)
    if result.get("remaining"):
        print(f"[Shopify] {result['remaining']} variant image(s) still missing after import image retries for product {shopify_product_id}")
    return attached



# def backfill_sku_images(shopify_product_id: str, aliexpress_skus: list) -> dict:
#     """
#     Fetch current Shopify variants, then attach any missing SKU images.
#     Skips variants that already have an image_id.
#     Returns {"attached": int, "skipped": int, "total_variants": int}
#     """
#     try:
#         res = requests.get(
#             f"{_base()}/products/{shopify_product_id}.json",
#             params={"fields": "id,variants"},
#             headers=_h(), timeout=15,
#         )
#         res.raise_for_status()
#         shopify_variants = res.json().get("product", {}).get("variants", [])
#     except Exception as e:
#         print(f"[Backfill][Image] Fetch variants failed: {e}")
#         return {"attached": 0, "skipped": 0, "total_variants": 0}

#     # Only process variants that don't have an image yet
#     needs_image = [v for v in shopify_variants if not v.get("image_id")]
#     already_has = len(shopify_variants) - len(needs_image)

#     if not needs_image:
#         return {"attached": 0, "skipped": already_has, "total_variants": len(shopify_variants), "remaining": 0}

#     # Build matching sku list for the ones that need images
#     # We map by position — same assumption as store_aliexpress_sku_ids
#     url_to_image_id: dict[str, int] = {}
#     attached = 0

#     for i, shopify_variant in enumerate(shopify_variants):
#         if shopify_variant.get("image_id"):
#             continue  # already has one
#         if i >= len(aliexpress_skus):
#             break

#         ae_sku = aliexpress_skus[i]
#         img_url = ae_sku.get("image")
#         if not img_url:
#             continue

#         if img_url not in url_to_image_id:
#             image_id = _upload_image_to_shopify(
#                 shopify_product_id,
#                 img_url,
#                 alt=ae_sku.get("label", ""),
#             )
#             if image_id:
#                 url_to_image_id[img_url] = image_id
#             else:
#                 continue
#         else:
#             image_id = url_to_image_id[img_url]

#         variant_id = shopify_variant["id"]
#         try:
#             res2 = requests.put(
#                 f"{_base()}/variants/{variant_id}.json",
#                 json={"variant": {"id": variant_id, "image_id": image_id}},
#                 headers=_h(), timeout=15,
#             )
#             res2.raise_for_status()
#             attached += 1
#             print(f"[Backfill][Image] Variant {variant_id} ← image {image_id}")
#         except Exception as e:
#             print(f"[Backfill][Image] Link failed {variant_id}: {e}")

#     return {
#         "attached": attached,
#         "skipped": already_has,
#         "total_variants": len(shopify_variants),
#     }



def _get_all_variants_for_image_sync(shopify_product_id: str) -> list:
    """Return every variant, including products with more than 100 variants."""
    query = """
    query ImageSyncVariants($id: ID!, $after: String) {
      product(id: $id) {
        variants(first: 100, after: $after) {
          nodes {
            id
            selectedOptions { name value }
            image { id }
            skuId: metafield(namespace: "aliexpress", key: "sku_id") { value }
            skuVerified: metafield(namespace: "aliexpress", key: "sku_link_verified") { value }
          }
          pageInfo { hasNextPage endCursor }
        }
      }
    }
    """
    variants = []
    after = None

    while True:
        data = _graphql(query, {
            "id": _product_gid(shopify_product_id),
            "after": after,
        })
        product = data.get("product")
        if not product:
            raise RuntimeError(f"Shopify product {shopify_product_id} was not found")

        connection = product.get("variants") or {}
        for node in connection.get("nodes", []):
            image = node.get("image") or {}
            sku_metafield = node.get("skuId") or {}
            variants.append({
                "id": int(_numeric_id_from_gid(node["id"])),
                "label": " / ".join(o["value"] for o in node.get("selectedOptions", []) if o["value"] != "Default Title"),
                "image_id": (
                    int(_numeric_id_from_gid(image["id"]))
                    if image.get("id") else None
                ),
                "sku_link_verified": (node.get("skuVerified") or {}).get("value") == "true",
                "aliexpress_sku_id": (
                    str(sku_metafield["value"])
                    if sku_metafield.get("value") is not None else None
                ),
            })

        page_info = connection.get("pageInfo") or {}
        if not page_info.get("hasNextPage"):
            break
        after = page_info.get("endCursor")
        if not after:
            raise RuntimeError("Shopify variant pagination returned no end cursor")

    return variants


def resolve_supplier_images(skus: list) -> list:
    """Share only images explicitly associated with the same option value."""
    images = {}
    for sku in skus:
        for option in sku.get("options", []):
            if option.get("image"):
                key = (str(option["id"]), option["value"])
                images.setdefault(key, set()).add(option["image"])
    resolved = []
    for sku in skus:
        row = dict(sku)
        if not row.get("image"):
            candidates = set()
            for option in sku.get("options", []):
                candidates.update(images.get((str(option["id"]), option["value"]), set()))
            if len(candidates) == 1:
                row["image"] = candidates.pop()
        resolved.append(row)
    return resolved


def backfill_sku_images(shopify_product_id: str, aliexpress_skus: list) -> dict:
    shopify_variants = _get_all_variants_for_image_sync(shopify_product_id)
    aliexpress_skus = resolve_supplier_images(aliexpress_skus)
    locked_variant_ids = get_locked_variant_ids(shopify_product_id, "image")

    # Skip variants that already have an image OR are locked
    needs_image = [
        v for v in shopify_variants
        if not v.get("image_id") and v["id"] not in locked_variant_ids
    ]
    already_has = len(shopify_variants) - len(needs_image)

    if not needs_image:
        return {"attached": 0, "skipped": already_has, "total_variants": len(shopify_variants), "remaining": 0}

    url_to_image_id: dict[str, int] = {}
    matches = _match_supplier_variants({v["id"]: {
        "ae_sku_id": v.get("aliexpress_sku_id"), "label": v.get("label", ""),
        "sku_link_verified": v.get("sku_link_verified", False)
    } for v in shopify_variants}, aliexpress_skus)
    attached = 0
    unmatched = 0

    for i, shopify_variant in enumerate(shopify_variants):
        if shopify_variant.get("image_id"):
            continue
        if shopify_variant["id"] in locked_variant_ids:
            continue  # manually customized — skip
        ae_sku = matches.get(shopify_variant["id"])
        if ae_sku is None:
            unmatched += 1
            continue

        img_url = ae_sku.get("image")
        if not img_url:
            continue

        if img_url not in url_to_image_id:
            image_id = _upload_image_to_shopify(shopify_product_id, img_url, alt=ae_sku.get("label", ""))
            if image_id:
                url_to_image_id[img_url] = image_id
            else:
                continue
        else:
            image_id = url_to_image_id[img_url]

        variant_id = shopify_variant["id"]
        try:
            res2 = _shopify_request("PUT",
                f"{_base()}/variants/{variant_id}.json",
                json={"variant": {"id": variant_id, "image_id": image_id}},
                headers=_h(), timeout=15,
            )
            res2.raise_for_status()
            attached += 1
            print(f"[Backfill][Image] Variant {variant_id} <- image {image_id}")
        except Exception as e:
            print(f"[Backfill][Image] Link failed {variant_id}: {e}")

    if unmatched:
        print(f"[Backfill][Image] {unmatched} variant(s) had no matching AliExpress SKU")

    return {
        "attached": attached,
        "skipped": already_has,
        "total_variants": len(shopify_variants),
        "remaining": len(needs_image) - attached,
    }


# ─────────────────────────────────────────────
# NORMALIZER & CREATE
# ─────────────────────────────────────────────
def build_supplier_options(skus: list):
    """Preserve named supplier dimensions; never invent missing combinations."""
    if not skus:
        return [], []
    structured = [bool(s.get("options")) for s in skus]
    if not any(structured):
        values = [[s.get("label") or " / ".join(
            p.split(":", 1)[-1].split("#", 1)[-1].strip()
            for p in (s.get("sku_attr") or "").split(";") if ":" in p
        ) or "Default Title"] for s in skus]
        names = ["Variant"]
    else:
        if not all(structured):
            raise HTTPException(400, "Incomplete supplier options; fetch the product again before importing")
        first = skus[0]["options"]
        keys = [str(o["id"]) for o in first]
        names = [o["name"] for o in first]
        if len(keys) > 3:
            raise HTTPException(400, f"This product has {len(keys)} option groups ({', '.join(names)}). Shopify supports a maximum of 3 option groups. Combine the options into 3 groups while preserving every variant before importing. Automatic combining is not available yet. Manual import is also possible. Contact us at kabirggod@gmail.com to discuss your product and get help with manual import.")
        if len(set(keys)) != len(keys) or len(set(names)) != len(names):
            raise HTTPException(400, "Supplier options must have up to three distinct names")
        values = []
        for sku in skus:
            by_id = {str(o["id"]): o["value"] for o in sku["options"]}
            if set(by_id) != set(keys) or len(sku["options"]) != len(keys):
                raise HTTPException(400, "Supplier option groups differ between variants")
            values.append([by_id[key] for key in keys])
    if any(not v or len(v) > 255 for row in values for v in row):
        raise HTTPException(400, "Supplier option values must contain 1 to 255 characters")
    if len({tuple(row) for row in values}) != len(values):
        raise HTTPException(400, "Duplicate supplier option combinations; cannot safely import")
    return [{"name": name, "values": list(dict.fromkeys(row[i] for row in values))}
            for i, name in enumerate(names)], values


def normalize_aliexpress_product(product: dict) -> dict:
    title = product.get("title") or "AliExpress Product"
    base_price = str(product.get("sale_price") or product.get("original_price") or "0")
    rating = str(product.get("avg_rating") or "").strip()
    product_id = product.get("product_id", "")
    # Leave descriptions blank until supplier descriptions are supported.
    body_html = ""
    tags = ["aliexpress-import"]
    if rating:
        tags.append(f"rating:{rating}")
    skus = product.get("skus") or []
    options, option_values = build_supplier_options(skus)
    variants = []
    for sku, values in zip(skus, option_values):
        sku_price = str(sku.get("sale_price") or sku.get("price") or base_price)
        v = {"price": sku_price, "inventory_management": "shopify", "inventory_quantity": int(sku.get("stock") or 0)}
        v.update({f"option{i}": value for i, value in enumerate(values, 1)})
        if sku.get("sku_id") is not None:
            v["metafields"] = [{"namespace": "aliexpress", "key": "sku_id",
                                "type": "single_line_text_field", "value": str(sku["sku_id"])}]
        variants.append(v)
    if not variants:
        variants = [{"price": base_price}]
    payload = {
        "title": title,
        "body_html": body_html,
        #"vendor": product.get("store_name") or "AliExpress",
        "vendor": "UGNE",
        "product_type": "",
        "status": "draft",
        "tags": ", ".join(tags),
        "variants": variants,
        "metafields": [
            {"namespace": "aliexpress", "key": "product_id", "value": product_id, "type": "single_line_text_field"}
        ]
    }
    if options:
        payload["options"] = options
    imgs = []
    main = product.get("main_image")
    if main:
        imgs.append(main)
    for img in product.get("all_images") or []:
        if img and img not in imgs:
            imgs.append(img)
    if imgs:
        payload["images"] = [{"src": u} for u in imgs]
    return payload


def repair_supplier_option_groups(shopify_product_id: str, skus: list) -> dict:
    """Update options on existing variant IDs without replacing variants."""
    if not skus or not all(s.get("options") for s in skus):
        raise HTTPException(400, "AliExpress did not return named option groups for this product")
    state = get_variant_sync_state(shopify_product_id)
    matches = _match_supplier_variants(state, skus)
    if not state or len(matches) != len(state):
        raise HTTPException(409, "Some existing variants cannot be matched safely to AliExpress; option repair stopped")
    ids = list(state)
    options, values = build_supplier_options([matches[vid] for vid in ids])
    variants = [{"id": vid, **{f"option{i}": row[i-1] if i <= len(row) else None
                              for i in range(1, 4)}} for vid, row in zip(ids, values)]
    response = requests.put(
        f"{_base()}/products/{shopify_product_id}.json",
        json={"product": {"id": shopify_product_id, "options": options, "variants": variants}},
        headers=_h(), timeout=30,
    )
    response.raise_for_status()
    saved = response.json().get("product", {})
    actual = {int(v["id"]): tuple(v.get(f"option{i}") for i in range(1, 4))
              for v in saved.get("variants", [])}
    expected = {v["id"]: tuple(v.get(f"option{i}") for i in range(1, 4)) for v in variants}
    if actual != expected or [o["name"] for o in saved.get("options", [])] != [o["name"] for o in options]:
        raise HTTPException(502, "Shopify option repair could not be verified; reload the product before retrying")
    return {"message": "Option groups repaired: " + ", ".join(o["name"] for o in options),
            "updated": len(variants)}


def create_shopify_product(product: dict, *, background_tasks=None) -> dict:
    if not settings.SHOPIFY_STORE:
        raise HTTPException(500, "SHOPIFY_STORE missing")
    title = product.get("title") or "AliExpress Product"
    if check_product_exists_in_shopify(title):
        raise HTTPException(409, f"Product '{title}' already exists in Shopify.")
    try:
        payload = normalize_aliexpress_product(product)
        if len(payload['variants']) > 100:
            from .large_product_import import create_large_product
            return create_large_product(product, payload)
        # A 429 means Shopify rejected the request, so retrying is safe.
        # A timeout/5xx may follow a successful creation: never blindly repeat it.
        res = _shopify_request("POST", f"{_base()}/products.json", json={"product": payload},
                               headers=_h(), timeout=30, retry_ambiguous=False)
        if res.status_code == 429:
            raise HTTPException(429, "Shopify is still rate-limiting product imports after automatic retries. Please wait and try again.",
                                headers={"Retry-After": res.headers.get("Retry-After", "5")})
        res.raise_for_status()
        shopify_data = res.json()
        shopify_product = shopify_data["product"]
        shopify_product_id = str(shopify_product["id"])
        shopify_variants   = shopify_product.get("variants", [])

        # ── Store AliExpress SKU ID metafields ──
        skus = product.get("skus", [])
        if skus:
            store_aliexpress_sku_ids(shopify_product_id, skus)

        # ── Upload per-variant SKU images ──
        if skus and shopify_variants:
            if background_tasks is not None:
                background_tasks.add_task(attach_sku_images_to_product,
                                         shopify_product_id, skus, shopify_variants)
            else:
                attached = attach_sku_images_to_product(shopify_product_id, skus, shopify_variants)
                print(f"[Shopify] Attached {attached}/{len(shopify_variants)} SKU images for product {shopify_product_id}")

        return shopify_data
    except HTTPException:
        raise
    except Exception as e:
        detail = getattr(e, "response", None)
        detail = detail.text if detail is not None else str(e)
        raise HTTPException(502, f"Shopify create error: {detail}")

# ─────────────────────────────────────────────
# UPDATE FUNCTIONS
# ─────────────────────────────────────────────

def update_shopify_product(shopify_product_id: str, updates: dict):
    if not settings.SHOPIFY_STORE:
        raise HTTPException(500, "SHOPIFY_STORE missing")

    payload = {}
    if updates.get("title"):
        payload["title"] = updates["title"]
    if updates.get("body_html"):
        payload["body_html"] = updates["body_html"]

    if updates.get("price"):
        try:
            res = requests.get(
                f"{_base()}/products/{shopify_product_id}.json",
                params={"fields": "id,variants"},
                headers=_h(), timeout=15,
            )
            res.raise_for_status()
            existing_variants = res.json().get("product", {}).get("variants", [])

            for v in existing_variants:
                try:
                    r_v = requests.put(
                        f"{_base()}/variants/{v['id']}.json",
                        json={"variant": {"id": v["id"], "price": str(updates["price"])}},
                        headers=_h(), timeout=20,
                    )
                    r_v.raise_for_status()
                except Exception as e:
                    print(f"[Shopify] Variant price update failed for {v['id']}: {e}")

        except Exception as e:
            detail = getattr(e, "response", None)
            detail = detail.text if detail else str(e)
            raise HTTPException(502, f"Failed to fetch existing variants: {detail}")

    if payload:
        try:
            res = requests.put(
                f"{_base()}/products/{shopify_product_id}.json",
                json={"product": payload},
                headers=_h(), timeout=30,
            )
            res.raise_for_status()
        except Exception as e:
            detail = getattr(e, "response", None)
            detail = detail.text if detail else str(e)
            raise HTTPException(502, f"Shopify update failed: {detail}")

    rating = str(updates.get("rating") or "").strip()
    if rating:
        save_rating_to_shopify(shopify_product_id, rating)


def update_shopify_product_price(shopify_product_id: str, new_price: float) -> bool:
    if not settings.SHOPIFY_STORE:
        return False
    try:
        res = requests.get(
            f"{_base()}/products/{shopify_product_id}.json",
            params={"fields": "id,variants"},
            headers=_h(), timeout=15,
        )
        res.raise_for_status()
        variants = res.json().get("product", {}).get("variants", [])
        if not variants:
            return False

        success_count = 0
        for v in variants:
            try:
                r2 = requests.put(
                    f"{_base()}/variants/{v['id']}.json",
                    json={"variant": {"id": v["id"], "price": str(new_price)}},
                    headers=_h(), timeout=20,
                )
                r2.raise_for_status()
                success_count += 1
            except Exception as e:
                print(f"[Shopify] Price update failed for variant {v['id']}: {e}")

        print(f"[Shopify] Price updated for {success_count}/{len(variants)} variant(s) of {shopify_product_id} to {new_price}")
        return success_count > 0
    except Exception as e:
        print(f"[Shopify] Price update failed: {e}")
        return False

# def update_shopify_product_prices_with_skus(shopify_product_id: str, aliexpress_skus: list) -> str:
#     """
#     Returns one of: "updated", "unchanged", "failed"
#     """
#     if not settings.SHOPIFY_STORE:
#         return "failed"
#     print(f"\n[UPDATE] Starting variant price sync for product {shopify_product_id}")

#     price_by_ae_sku = {}
#     for sku in aliexpress_skus:
#         ae_sku_id = str(sku.get("sku_id"))
#         price = sku.get("sale_price") or sku.get("price")
#         if ae_sku_id and price:
#             price_by_ae_sku[ae_sku_id] = float(price)

#     if not price_by_ae_sku:
#         print("[UPDATE] No AE SKU IDs")
#         return "failed"

#     try:
#         res = requests.get(
#             f"{_base()}/products/{shopify_product_id}.json",
#             params={"fields": "id,variants"},
#             headers=_h(), timeout=15,
#         )
#         res.raise_for_status()
#         shopify_variants = res.json().get("product", {}).get("variants", [])
#         if not shopify_variants:
#             return "failed"
#     except Exception as e:
#         print(f"[UPDATE] Fetch error: {e}")
#         return "failed"

#     variant_ae_map = {}
#     for variant in shopify_variants:
#         vid = variant["id"]
#         try:
#             mf_res = requests.get(
#                 f"{_base()}/variants/{vid}/metafields.json",
#                 params={"namespace": "aliexpress", "key": "sku_id"},
#                 headers=_h(), timeout=10,
#             )
#             if mf_res.status_code == 200:
#                 mfs = mf_res.json().get("metafields", [])
#                 if mfs:
#                     variant_ae_map[vid] = mfs[0].get("value")
#         except Exception as e:
#             print(f"[UPDATE] Metafield error for variant {vid}: {e}")

#     matched_via_metafield = any(v["id"] in variant_ae_map for v in shopify_variants)

#     price_by_label = {}
#     for sku in aliexpress_skus:
#         label = (sku.get("label") or sku.get("sku_attr") or "").strip().lower()
#         price = sku.get("sale_price") or sku.get("price")
#         if label and price:
#             price_by_label[label] = float(price)

#     def _variant_label(variant: dict) -> str:
#         parts = [
#             variant.get(f"option{i}")
#             for i in (1, 2, 3)
#             if variant.get(f"option{i}") and variant.get(f"option{i}") != "Default Title"
#         ]
#         return " / ".join(parts).strip().lower()

#     def _fuzzy_label_match(variant_label: str):
#         if not variant_label:
#             return None
#         if variant_label in price_by_label:
#             return price_by_label[variant_label]
#         variant_tokens = set(t.strip() for t in variant_label.split("/"))
#         for label, price in price_by_label.items():
#             label_tokens = set(t.strip() for t in label.split("/"))
#             if variant_tokens and variant_tokens.issubset(label_tokens):
#                 return price
#         return None

#     print(f"[UPDATE][DEBUG] price_by_ae_sku = {price_by_ae_sku}")
#     print(f"[UPDATE][DEBUG] price_by_label = {price_by_label}")
#     print(f"[UPDATE][DEBUG] matched_via_metafield = {matched_via_metafield}")

#     updated_variants = []
#     changes = False
#     any_match_found = False
#     for variant in shopify_variants:
#         new_price = None
#         ae_sku_id = variant_ae_map.get(variant["id"])

#         if ae_sku_id and ae_sku_id in price_by_ae_sku:
#             new_price = price_by_ae_sku[ae_sku_id]
#         elif not matched_via_metafield:
#             label = _variant_label(variant)
#             new_price = _fuzzy_label_match(label)
#             if new_price is None and len(price_by_ae_sku) == 1:
#                 new_price = next(iter(price_by_ae_sku.values()))

#         if new_price is not None:
#             any_match_found = True

#         if new_price is not None and abs(float(variant["price"]) - new_price) > 0.01:
#             var_copy = variant.copy()
#             var_copy["price"] = str(new_price)
#             updated_variants.append(var_copy)
#             changes = True
#             print(f"[UPDATE] {variant.get('option1', '?')}: {variant['price']} → {new_price}")
#         else:
#             updated_variants.append(variant.copy())

#     if not any_match_found:
#         print("[UPDATE] No price changes (no metafield/label/single-SKU match found)")
#         return "failed"

#     if not changes:
#         print("[UPDATE] Price already up to date — no Shopify update needed")
#         return "unchanged"

#     try:
#         r2 = requests.put(
#             f"{_base()}/products/{shopify_product_id}.json",
#             json={"product": {"variants": updated_variants}},
#             headers=_h(), timeout=30,
#         )
#         r2.raise_for_status()
#         print(f"[UPDATE] Success, {len(updated_variants)} variants updated")
#         return "updated"
#     except Exception as e:
#         print(f"[UPDATE] Update failed: {e}")
#         return "failed"


# def update_shopify_product_prices_with_skus(shopify_product_id: str, aliexpress_skus: list) -> str:
#     """
#     Returns one of: "updated", "unchanged", "failed"
#     """
#     if not settings.SHOPIFY_STORE:
#         return "failed"
#     print(f"\n[UPDATE] Starting variant price sync for product {shopify_product_id}")

#     price_by_ae_sku = {}
#     for sku in aliexpress_skus:
#         ae_sku_id = str(sku.get("sku_id"))
#         price = sku.get("sale_price") or sku.get("price")
#         if ae_sku_id and ae_sku_id != "None" and price:
#             price_by_ae_sku[ae_sku_id] = float(price)

#     if not price_by_ae_sku and not aliexpress_skus:
#         print("[UPDATE] No AE SKU IDs")
#         return "failed"

#     try:
#         res = _shopify_request(
#             "GET", f"{_base()}/products/{shopify_product_id}.json",
#             params={"fields": "id,variants"}, headers=_h(), timeout=15,
#         )
#         res.raise_for_status()
#         shopify_variants = res.json().get("product", {}).get("variants", [])
#         if not shopify_variants:
#             return "failed"
#     except Exception as e:
#         print(f"[UPDATE] Fetch error: {e}")
#         return "failed"

#     locked_variant_ids = get_locked_variant_ids(shopify_product_id, "price")
#     if locked_variant_ids:
#         print(f"[UPDATE] {len(locked_variant_ids)} variant(s) locked — will be skipped: {locked_variant_ids}")

#     variant_ae_map = {}
#     for variant in shopify_variants:
#         vid = variant["id"]
#         try:
#             mf_res = _shopify_request(
#                 "GET", f"{_base()}/variants/{vid}/metafields.json",
#                 params={"namespace": "aliexpress", "key": "sku_id"}, headers=_h(),
#             )
#             if mf_res.status_code == 200:
#                 mfs = mf_res.json().get("metafields", [])
#                 if mfs:
#                     variant_ae_map[vid] = mfs[0].get("value")
#         except Exception as e:
#             print(f"[UPDATE] Metafield error for variant {vid}: {e}")

#     price_by_label = {}
#     for sku in aliexpress_skus:
#         label = (sku.get("label") or sku.get("sku_attr") or "").strip().lower()
#         price = sku.get("sale_price") or sku.get("price")
#         if label and price:
#             price_by_label[label] = float(price)

#     def _variant_label(variant: dict) -> str:
#         parts = [
#             variant.get(f"option{i}")
#             for i in (1, 2, 3)
#             if variant.get(f"option{i}") and variant.get(f"option{i}") != "Default Title"
#         ]
#         return " / ".join(parts).strip().lower()

#     def _fuzzy_label_match(variant_label: str):
#         if not variant_label:
#             return None
#         if variant_label in price_by_label:
#             return price_by_label[variant_label]
#         variant_tokens = set(t.strip() for t in variant_label.split("/"))
#         for label, price in price_by_label.items():
#             label_tokens = set(t.strip() for t in label.split("/"))
#             if variant_tokens and variant_tokens.issubset(label_tokens):
#                 return price
#         return None

#     # ── Build update list — per-variant fallback runs even if OTHER variants matched via metafield ──
#     to_update = []
#     any_match_found = False
#     skipped_locked = 0

#     for i, variant in enumerate(shopify_variants):
#         if variant["id"] in locked_variant_ids:
#             skipped_locked += 1
#             continue

#         new_price = None
#         ae_sku_id = variant_ae_map.get(variant["id"])

#         if ae_sku_id and ae_sku_id in price_by_ae_sku:
#             new_price = price_by_ae_sku[ae_sku_id]
#         else:
#             label = _variant_label(variant)
#             new_price = _fuzzy_label_match(label)
#             if new_price is None and i < len(aliexpress_skus):
#                 ae_sku = aliexpress_skus[i]
#                 ae_price = ae_sku.get("sale_price") or ae_sku.get("price")
#                 if ae_price is not None:
#                     new_price = float(ae_price)

#         if new_price is not None:
#             any_match_found = True
#             if abs(float(variant["price"]) - new_price) > 0.01:
#                 to_update.append((variant["id"], new_price, variant.get("option1", "?"), variant["price"]))

#     if skipped_locked:
#         print(f"[UPDATE] Skipped {skipped_locked} price-locked variant(s) for product {shopify_product_id}")

#     if not any_match_found:
#         print("[UPDATE] No price changes (no metafield/label/positional match found)")
#         return "failed"

#     if not to_update:
#         print("[UPDATE] Price already up to date — no Shopify update needed")
#         return "unchanged"

#     # ── Per-variant PUT, throttled + auto-retried on 429 ──
#     success_count = 0
#     for variant_id, new_price, option_label, old_price in to_update:
#         try:
#             r2 = _shopify_request(
#                 "PUT", f"{_base()}/variants/{variant_id}.json",
#                 json={"variant": {"id": variant_id, "price": str(new_price)}},
#                 headers=_h(), timeout=20,
#             )
#             r2.raise_for_status()
#             success_count += 1
#             print(f"[UPDATE] {option_label}: {old_price} → {new_price}")
#         except Exception as e:
#             print(f"[UPDATE] Failed for variant {variant_id}: {e}")

#     if success_count == 0:
#         return "failed"

#     print(f"[UPDATE] Success, {success_count}/{len(to_update)} variants updated")
#     return "updated"


def _sku_label_key(label):
    # Preserve option boundaries and punctuation; normalize only presentation.
    label = str(label or "").casefold().translate(str.maketrans({
        "–": "-", "—": "-", "‑": "-", "−": "-",
    }))
    return tuple(sorted(re.sub(r"\s+", "", part) for part in label.split("/")))


def _match_supplier_variants(variants, skus, *, prefer_sku_ids=False):
    """Return one-to-one matches, never assigning by supplier array position.

    A unique complete option label repairs stale or previously positional links.
    Existing IDs still support custom Shopify titles. Ambiguities fail closed.
    Mapping syncs use prefer_sku_ids to keep saved links authoritative on rename.
    """
    by_label, by_id, by_alias = {}, {}, {}
    def alias(label):
        return _sku_label_key(" / ".join(re.sub(r"^(?:design|style|option)\s+", "", part.strip(), flags=re.I)
                                        for part in str(label or "").split("/")))
    supplier_labels = {alias(s.get("label")) for s in skus}
    for index, sku in enumerate(skus):
        # Also recognize option values produced by older imports (e.g. 29#72v lcd).
        legacy_label = " / ".join(part.split(":")[-1].strip()
                                  for part in (sku.get("sku_attr") or "").split(";") if ":" in part)
        for label in {_sku_label_key(sku.get("label")), _sku_label_key(legacy_label)}:
            if label != ("",):
                by_label.setdefault(label, []).append(index)
        if sku.get("sku_id") is not None:
            by_id.setdefault(str(sku["sku_id"]), []).append(index)
        label = sku.get("label") or ""
        keys = {alias(label)}
        # Infer an explicitly absent nozzle only when the supplier also lists
        # the same design WITH a nozzle. Never infer A/B or sizes by position.
        if label and alias(label + " with nozzle") in supplier_labels:
            keys.add(alias(label + " no nozzle"))
        for key in keys - {("",)}:
            by_alias.setdefault(key, []).append(index)
    proposed = {}
    for vid, variant in variants.items():
        label = _sku_label_key(variant.get("label"))
        candidates = by_label.get(label, [])
        id_candidates = by_id.get(str(variant.get("ae_sku_id")), [])
        if prefer_sku_ids and variant.get("ae_sku_id"):
            # A mapped variant's saved identity survives any Shopify rename.
            # Missing/duplicate supplier IDs require explicit link repair.
            candidates = id_candidates
        elif variant.get("sku_link_verified") and id_candidates:
            candidates = id_candidates
        elif len(candidates) > 1:
            candidates = [i for i in candidates if i in id_candidates]
        elif not candidates:
            candidates = id_candidates
            if not candidates and label == ("",) and not variant.get("ae_sku_id") and len(variants) == len(skus) == 1:
                candidates = [0]
        if len(candidates) == 1:
            proposed[vid] = candidates[0]
    def authoritative(vid):
        return variants[vid].get("sku_link_verified") or (prefer_sku_ids and variants[vid].get("ae_sku_id"))
    verified_indices = {index for vid, index in proposed.items() if authoritative(vid)}
    proposed = {vid: index for vid, index in proposed.items()
                if index not in verified_indices or authoritative(vid)}
    counts = {}
    for index in proposed.values():
        counts[index] = counts.get(index, 0) + 1
    matched = {vid: index for vid, index in proposed.items() if counts[index] == 1}
    # Only try presentation aliases after exact matches and saved IDs. Reject
    # collisions, including an alias claiming an already assigned supplier SKU.
    aliases = {}
    for vid, variant in variants.items():
        if vid in proposed or (prefer_sku_ids and variant.get("ae_sku_id")):
            continue
        candidates = by_alias.get(alias(variant.get("label")), [])
        if len(candidates) == 1 and candidates[0] not in proposed.values():
            aliases[vid] = candidates[0]
    for vid, index in aliases.items():
        if list(aliases.values()).count(index) == 1:
            matched[vid] = index
    return {vid: skus[index] for vid, index in matched.items()}


def missing_supplier_variant_ids(state, skus, matches):
    """Only classify known SKU identities missing from a usable supplier snapshot."""
    from decimal import Decimal, InvalidOperation
    ids = [str(s.get("sku_id") or "") for s in skus]
    linked = [str(v.get("ae_sku_id") or "") for v in state.values()]
    if not ids or "" in ids or len(set(ids)) != len(ids) or len(set(linked)) != len(linked):
        return set()
    if not any(sid in ids for sid in linked):
        return set()  # Could be a remap, wrong product or incomplete response.
    try:
        for sku in skus:
            price = Decimal(str(sku.get("sale_price") or sku.get("price")))
            stock = Decimal(str(sku.get("stock")))
            if not price.is_finite() or price < 0 or not stock.is_finite() or stock < 0 or stock != stock.to_integral_value():
                return set()
    except (InvalidOperation, ValueError, TypeError):
        return set()
    return {vid for vid, row in state.items() if vid not in matches and row.get("ae_sku_id")
            and str(row["ae_sku_id"]) not in ids}


def disable_missing_supplier_variants(product_id, variants, missing, locked):
    targets = {v["id"]: 0 for v in variants if v["id"] in missing and v["id"] not in locked}
    for variant in variants:
        if variant["id"] not in targets:
            continue
        # Zero inventory alone does not stop sales when backorders are enabled.
        if variant.get("inventory_policy") != "deny" or variant.get("inventory_management") != "shopify":
            response = _shopify_request("PUT", f"{_base()}/variants/{variant['id']}.json",
                json={"variant": {"id": variant["id"], "inventory_policy": "deny", "inventory_management": "shopify"}},
                headers=_h(), timeout=20)
            response.raise_for_status()
            saved = response.json().get("variant", {})
            if saved.get("inventory_policy") != "deny" or saved.get("inventory_management") != "shopify":
                raise HTTPException(502, "Shopify did not confirm disabling backorders for a missing supplier variant")
    return set_variant_inventory_quantities(product_id, targets) if targets else 0


def update_shopify_product_prices_with_skus(shopify_product_id: str, aliexpress_skus: list, *, reset_increases: bool = False, prefer_sku_ids: bool = False, product_price_increase=0) -> str:
    """Sync each unlocked variant from its own supplier price and saved increase."""
    with _product_price_lock(shopify_product_id):
        return _update_shopify_product_prices_with_skus_locked(
            shopify_product_id, aliexpress_skus, reset_increases=reset_increases,
            prefer_sku_ids=prefer_sku_ids, product_price_increase=product_price_increase,
        )


def _update_shopify_product_prices_with_skus_locked(shopify_product_id: str, aliexpress_skus: list, *, reset_increases: bool, prefer_sku_ids: bool, product_price_increase) -> str:
    from decimal import Decimal, ROUND_HALF_UP
    from .price_history import observe_supplier_price
    if not settings.SHOPIFY_STORE or not aliexpress_skus:
        return "failed"
    try:
        shared_increase = Decimal("0") if reset_increases else Decimal(str(product_price_increase or 0))
        if not shared_increase.is_finite():
            raise ValueError("Invalid product price adjustment")
        # Fresh snapshot: no stale lock cache and no separate requests per SKU.
        variants = get_variant_sync_state(shopify_product_id)
        if not variants:
            return "failed"
        matched = _match_supplier_variants(variants, aliexpress_skus, prefer_sku_ids=prefer_sku_ids)
        supplier_missing = missing_supplier_variant_ids(variants, aliexpress_skus, matched)
        missing = [f"{v['label']} ({vid})" for vid, v in variants.items()
                   if not v["locks"]["price"] and vid not in matched and vid not in supplier_missing]
        if missing:
            raise HTTPException(409, "Cannot sync prices: missing or ambiguous AliExpress SKU links for "
                                + ", ".join(missing) + ". Open Edit > Repair supplier links, select the matching options, then retry.")
        for sku in aliexpress_skus:
            raw = sku.get("sale_price") or sku.get("price")
            if raw is None:
                continue
            price = Decimal(str(raw))
            if not price.is_finite() or price < 0:
                raise ValueError("Invalid AliExpress variant price")

        updates, unmatched = [], []
        for vid, variant in variants.items():
            if vid in supplier_missing:
                continue  # Keep its price/adjustments; inventory sync disables sales.
            sku = matched.get(vid)
            raw = (sku.get("sale_price") or sku.get("price")) if sku else None
            if raw is None:
                if not variant["locks"]["price"]:
                    unmatched.append(vid)
                continue
            base, supplier_price = Decimal(str(raw)), sku.get("_supplier_price", raw)
            previous = variant.get("supplier_history")
            repairing_link = sku.get("sku_id") is not None and str(sku["sku_id"]) != str(variant["ae_sku_id"])
            # A repaired link may have observed a different supplier variant.
            # Establish its baseline without claiming that difference was a price move.
            history = observe_supplier_price(None if repairing_link else previous, supplier_price)
            # Keep the last actual supplier movement visible after applying it.
            # A successful selling-price sync is not a new supplier observation.
            update = {"variant_id": vid}
            if repairing_link:
                update["ae_sku_id"] = str(sku["sku_id"])
            if history != previous:
                update["supplier_history"] = history
                update["supplier_history_id"] = variant.get("supplier_history_id")
            if variant["locks"]["price"]:
                if len(update) > 1:
                    updates.append(update)
                continue
            increase = Decimal("0") if reset_increases else variant["price_increase"]
            if reset_increases and variant["price_increase"] != 0:
                update["price_increase"] = "0.00"
                update["increase_metafield_id"] = variant.get("increase_metafield_id")
            final = (base + shared_increase + increase).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            if final < 0:
                raise ValueError(f"Negative final price for variant {vid}")
            if Decimal(str(variant["price"])).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP) != final:
                update["price"] = str(final)
            if len(update) > 1:
                updates.append(update)
            print(f"[PriceSync] variant={vid} supplier={base} increase={variant['price_increase']} final={final}")
        if unmatched:
            print(f"[PriceSync] No unambiguous AliExpress SKU match for variants {unmatched}")
        if not updates:
            return "failed" if unmatched else "unchanged"
        for offset in range(0, len(updates), 100):
            batch = updates[offset:offset + 100]
            result = bulk_update_variant_prices(shopify_product_id, batch)
            if not result["success"] or result.get("errors") or result["updated"] != len(batch):
                print(f"[PriceSync] Shopify update incomplete: {result}")
                return "failed"
        return "failed" if unmatched else "updated" if any("price" in row for row in updates) else "unchanged"
    except HTTPException:
        raise
    except Exception as exc:
        print(f"[PriceSync] Product {shopify_product_id} failed: {exc}")
        return "failed"


def store_aliexpress_sku_ids(shopify_product_id: str, aliexpress_skus: list):
    variants = get_variant_sync_state(shopify_product_id)
    matches = _match_supplier_variants(variants, aliexpress_skus)
    updates = [{"variant_id": vid, "ae_sku_id": str(sku["sku_id"])}
               for vid, sku in matches.items() if sku.get("sku_id") is not None
               and str(sku["sku_id"]) != str(variants[vid]["ae_sku_id"])]
    for offset in range(0, len(updates), 100):
        result = bulk_update_variant_prices(shopify_product_id, updates[offset:offset + 100])
        if not result["success"]:
            raise RuntimeError(f"SKU link update failed: {result['errors']}")
    if len(matches) != len(variants):
        raise RuntimeError("Some variants have no unambiguous AliExpress SKU match")
    print(f"[Shopify] Matched SKU IDs for {len(matches)} variants")

def increase_shopify_product_price(shopify_product_id: str, increase_by: float) -> bool:
    """Increase all variants of a Shopify product by a fixed amount — via per-variant PUT so image/inventory links survive."""
    if not settings.SHOPIFY_STORE:
        return False
    try:
        res = requests.get(
            f"{_base()}/products/{shopify_product_id}.json",
            params={"fields": "id,variants"},
            headers=_h(),
            timeout=15,
        )
        res.raise_for_status()
        product_data = res.json().get("product", {})
        variants = product_data.get("variants", [])
        if not variants:
            print(f"[Shopify] No variants found for product {shopify_product_id}")
            return False

        success_count = 0
        for variant in variants:
            try:
                current_price = float(variant["price"])
            except (ValueError, TypeError):
                current_price = 0.0
            new_price = current_price + increase_by

            try:
                r2 = requests.put(
                    f"{_base()}/variants/{variant['id']}.json",
                    json={"variant": {"id": variant["id"], "price": f"{new_price:.2f}"}},
                    headers=_h(),
                    timeout=20,
                )
                r2.raise_for_status()
                success_count += 1
            except Exception as e:
                print(f"[Shopify] Price increase failed for variant {variant['id']}: {e}")

        print(f"[Shopify] Increased {success_count}/{len(variants)} variant(s) by {increase_by} for product {shopify_product_id}")
        return success_count > 0
    except Exception as e:
        print(f"[Shopify] Price increase failed: {e}")
        return False




# def update_shopify_product_inventory_with_skus(shopify_product_id: str, aliexpress_skus: list) -> bool:
#     """
#     Push AliExpress per-SKU stock to matching Shopify variants' inventory_quantity.

#     IMPORTANT: Shopify's variant.inventory_quantity is the SUM across all
#     locations. To avoid double-counting when a store has multiple locations,
#     we set the full target quantity at the PRIMARY location and zero out
#     every other location for that inventory item.

#     Variants that have been manually locked (client customized name/price/image)
#     are skipped entirely — auto-sync never touches their stock.
#     """
#     if not settings.SHOPIFY_STORE:
#         return False

#     stock_by_ae_sku = {}
#     for sku in aliexpress_skus:
#         ae_sku_id = str(sku.get("sku_id"))
#         stock = sku.get("stock")
#         if ae_sku_id and ae_sku_id != "None" and stock is not None:
#             try:
#                 stock_by_ae_sku[ae_sku_id] = int(stock)
#             except (ValueError, TypeError):
#                 continue

#     if not stock_by_ae_sku and not aliexpress_skus:
#         print("[Inventory] No AE stock data to sync")
#         return False

#     try:
#         res = requests.get(
#             f"{_base()}/products/{shopify_product_id}.json",
#             params={"fields": "id,variants"},
#             headers=_h(), timeout=15,
#         )
#         res.raise_for_status()
#         shopify_variants = res.json().get("product", {}).get("variants", [])
#         if not shopify_variants:
#             return False
#     except Exception as e:
#         print(f"[Inventory] Fetch error: {e}")
#         return False

#     # ── Skip variants the client has manually locked ──
#     locked_variant_ids = get_locked_variant_ids(shopify_product_id, "inventory")
#     if locked_variant_ids:
#         print(f"[Inventory] {len(locked_variant_ids)} variant(s) locked — will be skipped: {locked_variant_ids}")

#     # ── Get ALL locations once (cache for this call) ──
#     try:
#         loc_res = requests.get(f"{_base()}/locations.json", headers=_h(), timeout=15)
#         loc_res.raise_for_status()
#         locations = loc_res.json().get("locations", [])
#     except Exception as e:
#         print(f"[Inventory] Failed to fetch locations: {e}")
#         return False

#     if not locations:
#         print("[Inventory] No Shopify locations found")
#         return False

#     primary_location_id = locations[0]["id"]
#     other_location_ids = [loc["id"] for loc in locations[1:]]

#     if len(locations) > 1:
#         print(f"[Inventory] Multi-location store detected ({len(locations)} locations). "
#               f"Primary={primary_location_id}, zeroing others={other_location_ids}")

#     variant_ae_map = {}
#     for variant in shopify_variants:
#         vid = variant["id"]
#         try:
#             mf_res = _shopify_request(
#                 "GET", f"{_base()}/variants/{vid}/metafields.json",
#                 params={"namespace": "aliexpress", "key": "sku_id"}, headers=_h(),
#             )
#             if mf_res.status_code == 200:
#                 mfs = mf_res.json().get("metafields", [])
#                 if mfs:
#                     variant_ae_map[vid] = mfs[0].get("value")
#         except Exception as e:
#             print(f"[UPDATE] Metafield error for variant {vid}: {e}")  # (or [Inventory] in the other function)

#     matched_via_metafield = any(v["id"] in variant_ae_map for v in shopify_variants)

#     stock_by_label = {}
#     for sku in aliexpress_skus:
#         label = (sku.get("label") or sku.get("sku_attr") or "").strip().lower()
#         stock = sku.get("stock")
#         if label and stock is not None:
#             try:
#                 stock_by_label[label] = int(stock)
#             except (ValueError, TypeError):
#                 continue

#     def _variant_label(variant: dict) -> str:
#         parts = [
#             variant.get(f"option{i}")
#             for i in (1, 2, 3)
#             if variant.get(f"option{i}") and variant.get(f"option{i}") != "Default Title"
#         ]
#         return " / ".join(parts).strip().lower()

#     changes = False
#     skipped_locked = 0

#     for i, variant in enumerate(shopify_variants):
#         if variant["id"] in locked_variant_ids:
#             skipped_locked += 1
#             continue  # manually customized — never touch inventory here

#         new_stock = None
#         ae_sku_id = variant_ae_map.get(variant["id"])

#         # 1. Metafield match (most reliable)
#         if ae_sku_id and ae_sku_id in stock_by_ae_sku:
#             new_stock = stock_by_ae_sku[ae_sku_id]

#         # 2. Label fuzzy match
#         elif not matched_via_metafield:
#             label = _variant_label(variant)
#             if label and label in stock_by_label:
#                 new_stock = stock_by_label[label]
#             # 3. Positional fallback — same index in aliexpress_skus
#             elif i < len(aliexpress_skus):
#                 ae_sku = aliexpress_skus[i]
#                 stock_val = ae_sku.get("stock")
#                 if stock_val is not None:
#                     try:
#                         new_stock = int(stock_val)
#                     except (ValueError, TypeError):
#                         new_stock = None

#         if new_stock is None:
#             continue

#         current_stock = variant.get("inventory_quantity")  # SUM across all locations
#         inventory_item_id = variant.get("inventory_item_id")

#         if not inventory_item_id:
#             continue

#         if current_stock == new_stock:
#             if len(locations) <= 1:
#                 continue

#         try:
#             # 1. Set the FULL target quantity at the primary location
#             set_res = requests.post(
#                 f"{_base()}/inventory_levels/set.json",
#                 json={
#                     "location_id": primary_location_id,
#                     "inventory_item_id": inventory_item_id,
#                     "available": new_stock,
#                 },
#                 headers=_h(), timeout=20,
#             )
#             set_res.raise_for_status()

#             # 2. Zero out every OTHER location so the total isn't doubled
#             for other_loc_id in other_location_ids:
#                 try:
#                     zero_res = requests.post(
#                         f"{_base()}/inventory_levels/set.json",
#                         json={
#                             "location_id": other_loc_id,
#                             "inventory_item_id": inventory_item_id,
#                             "available": 0,
#                         },
#                         headers=_h(), timeout=20,
#                     )
#                     # 422 usually means this location isn't connected to this item — safe to ignore
#                     if zero_res.status_code not in (200, 422):
#                         print(f"[Inventory] Could not zero location {other_loc_id} "
#                               f"for variant {variant['id']}: {zero_res.text}")
#                 except Exception as e:
#                     print(f"[Inventory] Error zeroing location {other_loc_id}: {e}")

#             changes = True
#             print(f"[Inventory] Variant {variant['id']}: total {current_stock} → {new_stock} "
#                   f"(set {new_stock} @ location {primary_location_id}"
#                   f"{', zeroed others' if other_location_ids else ''})")
#         except Exception as e:
#             print(f"[Inventory] Update failed for variant {variant['id']}: {e}")

#     if skipped_locked:
#         print(f"[Inventory] Skipped {skipped_locked} locked variant(s) for product {shopify_product_id}")

#     return changes



# def update_shopify_product_inventory_with_skus(shopify_product_id: str, aliexpress_skus: list) -> bool:
#     """
#     Push AliExpress per-SKU stock to matching Shopify variants' inventory_quantity,
#     using ONE GraphQL mutation per product instead of N sequential REST calls.
#     """
#     if not settings.SHOPIFY_STORE:
#         return False

#     stock_by_ae_sku = {}
#     for sku in aliexpress_skus:
#         ae_sku_id = str(sku.get("sku_id"))
#         stock = sku.get("stock")
#         if ae_sku_id and ae_sku_id != "None" and stock is not None:
#             try:
#                 stock_by_ae_sku[ae_sku_id] = int(stock)
#             except (ValueError, TypeError):
#                 continue

#     if not stock_by_ae_sku and not aliexpress_skus:
#         print("[Inventory] No AE stock data to sync")
#         return False

#     try:
#         res = _shopify_request(
#             "GET", f"{_base()}/products/{shopify_product_id}.json",
#             params={"fields": "id,variants"}, headers=_h(), timeout=15,
#         )
#         res.raise_for_status()
#         shopify_variants = res.json().get("product", {}).get("variants", [])
#         if not shopify_variants:
#             return False
#     except Exception as e:
#         print(f"[Inventory] Fetch error: {e}")
#         return False

#     locked_variant_ids = get_locked_variant_ids(shopify_product_id, "inventory")
#     if locked_variant_ids:
#         print(f"[Inventory] {len(locked_variant_ids)} variant(s) locked — will be skipped: {locked_variant_ids}")

#     # ── Locations — filter to ACTIVE only (fixes "location could not be found" errors) ──
#     try:
#         loc_res = requests.get(f"{_base()}/locations.json", headers=_h(), timeout=15)
#         loc_res.raise_for_status()
#         all_locations = loc_res.json().get("locations", [])
#     except Exception as e:
#         print(f"[Inventory] Failed to fetch locations: {e}")
#         return False

#     locations = [loc for loc in all_locations if loc.get("active", True)]
#     if not locations:
#         print("[Inventory] No active Shopify locations found")
#         return False
#     if len(locations) < len(all_locations):
#         skipped_ids = [loc["id"] for loc in all_locations if not loc.get("active", True)]
#         print(f"[Inventory] Skipping {len(all_locations) - len(locations)} inactive location(s): {skipped_ids}")

#     primary_location_id = locations[0]["id"]
#     other_location_ids = [loc["id"] for loc in locations[1:]]

#     if len(locations) > 1:
#         print(f"[Inventory] Multi-location store ({len(locations)} active). "
#               f"Primary={primary_location_id}, zeroing others={other_location_ids}")

#     variant_ae_map = {}
#     for variant in shopify_variants:
#         vid = variant["id"]
#         try:
#             mf_res = _shopify_request(
#                 "GET", f"{_base()}/variants/{vid}/metafields.json",
#                 params={"namespace": "aliexpress", "key": "sku_id"}, headers=_h(),
#             )
#             if mf_res.status_code == 200:
#                 mfs = mf_res.json().get("metafields", [])
#                 if mfs:
#                     variant_ae_map[vid] = mfs[0].get("value")
#         except Exception as e:
#             print(f"[Inventory] Metafield error for variant {vid}: {e}")

#     stock_by_label = {}
#     for sku in aliexpress_skus:
#         label = (sku.get("label") or sku.get("sku_attr") or "").strip().lower()
#         stock = sku.get("stock")
#         if label and stock is not None:
#             try:
#                 stock_by_label[label] = int(stock)
#             except (ValueError, TypeError):
#                 continue

#     def _variant_label(variant: dict) -> str:
#         parts = [
#             variant.get(f"option{i}")
#             for i in (1, 2, 3)
#             if variant.get(f"option{i}") and variant.get(f"option{i}") != "Default Title"
#         ]
#         return " / ".join(parts).strip().lower()

#     # ── Determine target stock per variant — per-variant fallback runs regardless of metafield matches elsewhere ──
#     skipped_locked = 0
#     variant_targets = {}  # {inventory_item_id: new_stock}

#     for i, variant in enumerate(shopify_variants):
#         if variant["id"] in locked_variant_ids:
#             skipped_locked += 1
#             continue

#         new_stock = None
#         ae_sku_id = variant_ae_map.get(variant["id"])

#         if ae_sku_id and ae_sku_id in stock_by_ae_sku:
#             new_stock = stock_by_ae_sku[ae_sku_id]
#         else:
#             label = _variant_label(variant)
#             if label and label in stock_by_label:
#                 new_stock = stock_by_label[label]
#             elif i < len(aliexpress_skus):
#                 stock_val = aliexpress_skus[i].get("stock")
#                 if stock_val is not None:
#                     try:
#                         new_stock = int(stock_val)
#                     except (ValueError, TypeError):
#                         new_stock = None

#         if new_stock is None:
#             continue

#         inventory_item_id = variant.get("inventory_item_id")
#         current_stock = variant.get("inventory_quantity")
#         if not inventory_item_id:
#             continue
#         if current_stock == new_stock and len(locations) <= 1:
#             continue  # already correct on a single-location store — nothing to do

#         variant_targets[inventory_item_id] = new_stock

#     if skipped_locked:
#         print(f"[Inventory] Skipped {skipped_locked} locked variant(s) for product {shopify_product_id}")

#     if not variant_targets:
#         print("[Inventory] No inventory changes needed")
#         return False

#     # ── ONE bulk GraphQL mutation: primary = target, all other active locations = 0 ──
#     bulk_quantities = []
#     for inventory_item_id, new_stock in variant_targets.items():
#         bulk_quantities.append({
#             "inventory_item_id": inventory_item_id,
#             "location_id": primary_location_id,
#             "quantity": new_stock,
#         })
#         for other_loc_id in other_location_ids:
#             bulk_quantities.append({
#                 "inventory_item_id": inventory_item_id,
#                 "location_id": other_loc_id,
#                 "quantity": 0,
#             })

#     result = bulk_set_inventory_quantities(bulk_quantities)
#     if result["success"]:
#         print(f"[Inventory] Bulk-updated {len(variant_targets)} variant(s) for product {shopify_product_id} "
#               f"({len(bulk_quantities)} item/location pairs in 1 API call)")
#         return True
#     else:
#         print(f"[Inventory] Bulk update failed: {result['errors']}")
#         return False






def update_shopify_product_inventory_with_skus(shopify_product_id: str, aliexpress_skus: list, *, strict: bool = False, report: dict = None, prefer_sku_ids: bool = False) -> bool:
    """
    Push AliExpress per-SKU stock to matching Shopify variants' inventory_quantity.

    IMPORTANT: Shopify's variant.inventory_quantity is the SUM across all
    locations. To avoid double-counting when a store has multiple locations,
    we set the full target quantity at the PRIMARY location and zero out
    every other location for that inventory item.

    Variants that have been manually locked (client customized name/price/image)
    are skipped entirely — auto-sync never touches their stock.
    """
    if not settings.SHOPIFY_STORE:
        return False

    if not aliexpress_skus:
        print("[Inventory] No AE stock data to sync")
        return False

    try:
        res = _shopify_request(
            "GET", f"{_base()}/products/{shopify_product_id}.json",
            params={"fields": "id,variants"},
            headers=_h(), timeout=15,
        )
        res.raise_for_status()
        shopify_variants = res.json().get("product", {}).get("variants", [])
        if not shopify_variants:
            if strict:
                raise HTTPException(409, "No Shopify variants found")
            return False
    except Exception as e:
        print(f"[Inventory] Fetch error: {e}")
        if strict:
            if isinstance(e, HTTPException):
                raise
            response = getattr(e, "response", None)
            status = f" (Shopify HTTP {response.status_code})" if response is not None else ""
            raise HTTPException(502, f"Could not read Shopify variants for stock sync{status}") from e
        return False

    # ── Skip variants the client has manually locked ──
    locked_variant_ids = get_locked_variant_ids(shopify_product_id, "inventory")
    if locked_variant_ids:
        print(f"[Inventory] {len(locked_variant_ids)} variant(s) locked — will be skipped: {locked_variant_ids}")

    # ── Get ALL locations once (cache for this call) ──
    try:
        loc_res = _shopify_request("GET", f"{_base()}/locations.json", headers=_h(), timeout=15)
        loc_res.raise_for_status()
        locations = loc_res.json().get("locations", [])
    except Exception as e:
        print(f"[Inventory] Failed to fetch locations: {e}")
        if strict:
            raise HTTPException(502, "Could not read Shopify inventory locations") from e
        return False

    if not locations:
        print("[Inventory] No Shopify locations found")
        if strict:
            raise HTTPException(409, "No Shopify inventory locations found")
        return False

    primary_location_id = locations[0]["id"]
    other_location_ids = [loc["id"] for loc in locations[1:]]

    if len(locations) > 1:
        print(f"[Inventory] Multi-location store detected ({len(locations)} locations). "
              f"Primary={primary_location_id}, zeroing others={other_location_ids}")

    pricing_state = get_variant_sync_state(shopify_product_id)
    variant_ae_map = {vid: row["ae_sku_id"] for vid, row in pricing_state.items()}

    def _variant_label(variant: dict) -> str:
        parts = [
            variant.get(f"option{i}")
            for i in (1, 2, 3)
            if variant.get(f"option{i}") and variant.get(f"option{i}") != "Default Title"
        ]
        return " / ".join(parts).strip().lower()

    changes = False
    skipped_locked = 0
    unmatched_variants = []

    matches = _match_supplier_variants({v["id"]: {
        "label": _variant_label(v), "ae_sku_id": variant_ae_map.get(v["id"]),
        "sku_link_verified": pricing_state.get(v["id"], {}).get("sku_link_verified", False),
    } for v in shopify_variants}, aliexpress_skus, prefer_sku_ids=prefer_sku_ids)

    supplier_missing = missing_supplier_variant_ids(pricing_state, aliexpress_skus, matches)
    disabled_count = disable_missing_supplier_variants(
        shopify_product_id, shopify_variants, supplier_missing, locked_variant_ids)
    changes = bool(disabled_count)

    link_updates = [{"variant_id": vid, "ae_sku_id": str(sku["sku_id"]), "supplier_history": None,
                     "supplier_history_id": pricing_state.get(vid, {}).get("supplier_history_id")}
                    for vid, sku in matches.items() if sku.get("sku_id") is not None
                    and str(variant_ae_map.get(vid)) != str(sku["sku_id"])]
    for offset in range(0, len(link_updates), 100):
        result = bulk_update_variant_prices(shopify_product_id, link_updates[offset:offset + 100])
        if not result["success"]:
            raise HTTPException(502, "Failed to save resolved supplier SKU links")

    if strict:
        targets, skipped = {}, []
        for variant in shopify_variants:
            vid = variant["id"]
            label = variant.get("title") or _variant_label(variant) or str(vid)
            reason = None
            sku = matches.get(vid)
            if vid in locked_variant_ids:
                reason = "inventory locked"
            elif vid in supplier_missing:
                continue  # Already set to zero with backorders disabled above.
            elif sku is None:
                reason = "no matching supplier SKU"
            elif sku.get("stock") is None:
                reason = "supplier stock unavailable"
            else:
                raw = sku["stock"]
                try:
                    qty = int(raw)
                    if isinstance(raw, bool) or str(qty) != str(raw) or qty < 0:
                        raise ValueError()
                    targets[vid] = qty
                except (TypeError, ValueError, OverflowError):
                    reason = "invalid supplier stock"
            if reason:
                skipped.append({"variant_id": vid, "label": label, "reason": reason})
        count = set_variant_inventory_quantities(shopify_product_id, targets) if targets else 0
        message = f"Updated stock for {count} matching variant(s). Disabled {disabled_count} missing supplier variant(s)."
        if skipped:
            message += " Skipped: " + "; ".join(f"{row['label']} ({row['reason']})" for row in skipped) + "."
        if report is not None:
            report.update(updated_count=count + disabled_count, disabled_count=disabled_count, skipped_variants=skipped, message=message)
        return bool(count or disabled_count)

    for variant in shopify_variants:
        if variant["id"] in supplier_missing and variant["id"] not in locked_variant_ids:
            continue
        if variant["id"] in locked_variant_ids:
            skipped_locked += 1
            continue  # manually customized — never touch inventory here

        new_stock = None
        sku = matches.get(variant["id"])
        if sku is not None and sku.get("stock") is not None:
            try:
                new_stock = int(sku["stock"])
            except (ValueError, TypeError):
                pass

        if new_stock is None:
            unmatched_variants.append(variant["id"])
            continue

        current_stock = variant.get("inventory_quantity")  # SUM across all locations
        inventory_item_id = variant.get("inventory_item_id")

        if not inventory_item_id:
            continue

        if current_stock == new_stock:
            if len(locations) <= 1:
                continue

        try:
            # 1. Set the FULL target quantity at the primary location
            set_res = requests.post(
                f"{_base()}/inventory_levels/set.json",
                json={
                    "location_id": primary_location_id,
                    "inventory_item_id": inventory_item_id,
                    "available": new_stock,
                },
                headers=_h(), timeout=20,
            )
            set_res.raise_for_status()

            # 2. Zero out every OTHER location so the total isn't doubled
            for other_loc_id in other_location_ids:
                try:
                    zero_res = requests.post(
                        f"{_base()}/inventory_levels/set.json",
                        json={
                            "location_id": other_loc_id,
                            "inventory_item_id": inventory_item_id,
                            "available": 0,
                        },
                        headers=_h(), timeout=20,
                    )
                    if zero_res.status_code not in (200, 422):
                        print(f"[Inventory] Could not zero location {other_loc_id} "
                              f"for variant {variant['id']}: {zero_res.text}")
                except Exception as e:
                    print(f"[Inventory] Error zeroing location {other_loc_id}: {e}")

            changes = True
            print(f"[Inventory] Variant {variant['id']}: total {current_stock} → {new_stock} "
                  f"(set {new_stock} @ location {primary_location_id}"
                  f"{', zeroed others' if other_location_ids else ''})")
        except Exception as e:
            print(f"[Inventory] Update failed for variant {variant['id']}: {e}")

    if skipped_locked:
        print(f"[Inventory] Skipped {skipped_locked} locked variant(s) for product {shopify_product_id}")
    if unmatched_variants:
        print(f"[Inventory] {len(unmatched_variants)} variant(s) had NO stock match at all: {unmatched_variants}")

    return changes





def set_variant_inventory_quantities(shopify_product_id: str, inventory_updates: dict) -> int:
    """Explicit stock edits bypass automatic inventory locks and report failures."""
    if not inventory_updates:
        return 0

    def read(path, **params):
        response = _shopify_request("GET", f"{_base()}/{path}", params=params, headers=_h(), timeout=20)
        if response.status_code != 200:
            raise HTTPException(502, f"Shopify inventory read failed: HTTP {response.status_code}")
        return response.json()

    variants = {v["id"]: v for v in read(f"products/{shopify_product_id}.json", fields="id,variants")["product"]["variants"]}
    for vid, qty in inventory_updates.items():
        if vid not in variants or not variants[vid].get("inventory_item_id"):
            raise HTTPException(400, f"Inventory variant {vid} is not in this product")
        if isinstance(qty, bool) or not isinstance(qty, int) or qty < 0:
            raise HTTPException(400, "Stock must be a non-negative whole number")
        if variants[vid].get("inventory_management") != "shopify":
            raise HTTPException(409, f"Enable Shopify inventory tracking for variant {vid} before updating stock")
    locations = [loc for loc in read("locations.json")["locations"] if loc.get("active", True) and not loc.get("legacy", False)]
    if not locations:
        raise HTTPException(409, "No active Shopify inventory location available")
    primary = locations[0]["id"]
    # Read actual connected levels before writing. Never create zero levels at
    # unrelated fulfillment-service locations merely because they exist.
    planned = []
    for vid, qty in inventory_updates.items():
        iid = variants[vid]["inventory_item_id"]
        levels = read("inventory_levels.json", inventory_item_ids=str(iid), limit=250)["inventory_levels"]
        planned.append((vid, iid, primary, qty))
        planned.extend((vid, iid, level["location_id"], 0) for level in levels
                       if level["location_id"] != primary and level.get("available") != 0)
    for vid, iid, location, qty in planned:
        response = _shopify_request("POST", f"{_base()}/inventory_levels/set.json",
            json={"location_id": location, "inventory_item_id": iid, "available": qty}, headers=_h(), timeout=20)
        if response.status_code != 200:
            raise HTTPException(502, f"Shopify stock update failed for variant {vid}: {response.text[:500]}")
        if response.json().get("inventory_level", {}).get("available") != qty:
            raise HTTPException(502, f"Shopify did not confirm stock {qty} for variant {vid}")
    return len(inventory_updates)


def set_product_out_of_stock(shopify_product_id: str) -> bool:
    """
    Zero out inventory for ALL variants of a Shopify product across ALL locations,
    AND set inventory_policy to "deny" so Shopify actually shows/enforces
    "Out of stock" instead of silently allowing continued sales at 0 qty.

    Used when an AliExpress listing is confirmed dead (no prices) and hasn't been
    remapped yet — we don't want to keep selling something we can no longer source.

    Skips variants that are inventory-locked (manually protected from auto-sync).
    Does NOT touch price or images.

    Uses _shopify_request() for rate-limit safety during bulk scans.
    """
    if not settings.SHOPIFY_STORE:
        return False

    try:
        res = _shopify_request(
            "GET", f"{_base()}/products/{shopify_product_id}.json",
            params={"fields": "id,variants"}, headers=_h(), timeout=15,
        )
        res.raise_for_status()
        variants = res.json().get("product", {}).get("variants", [])
        if not variants:
            print(f"[DeadStock] No variants found for {shopify_product_id}")
            return False
    except Exception as e:
        print(f"[DeadStock] Fetch variants failed: {e}")
        return False

    try:
        loc_res = _shopify_request("GET", f"{_base()}/locations.json", headers=_h(), timeout=15)
        loc_res.raise_for_status()
        locations = loc_res.json().get("locations", [])
    except Exception as e:
        print(f"[DeadStock] Failed to fetch locations: {e}")
        return False

    if not locations:
        print(f"[DeadStock] No Shopify locations found")
        return False

    # Skip variants the client has manually locked against inventory changes
    locked_variant_ids = get_locked_variant_ids(shopify_product_id, "inventory")
    if locked_variant_ids:
        print(f"[DeadStock] {len(locked_variant_ids)} variant(s) inventory-locked — will be skipped: {locked_variant_ids}")

    success_count = 0
    skipped_locked = 0
    policy_failures = 0

    for variant in variants:
        if variant["id"] in locked_variant_ids:
            skipped_locked += 1
            continue

        inventory_item_id = variant.get("inventory_item_id")
        if not inventory_item_id:
            continue

        variant_ok = True

        # 1. Zero out stock at every location (throttled + auto-retry on 429)
        for loc in locations:
            try:
                res2 = _shopify_request(
                    "POST", f"{_base()}/inventory_levels/set.json",
                    json={
                        "location_id": loc["id"],
                        "inventory_item_id": inventory_item_id,
                        "available": 0,
                    },
                    headers=_h(), timeout=20,
                )
                # 422 usually means this location isn't connected to this item — safe to ignore
                if res2.status_code not in (200, 422):
                    variant_ok = False
                    print(f"[DeadStock] Failed to zero variant {variant['id']} @ location {loc['id']}: {res2.text}")
            except Exception as e:
                variant_ok = False
                print(f"[DeadStock] Error zeroing variant {variant['id']} @ location {loc['id']}: {e}")

        # 2. Force inventory_policy to "deny" so 0 stock actually blocks purchase
        #    and the storefront shows "Out of stock" instead of staying buyable.
        try:
            policy_res = _shopify_request(
                "PUT", f"{_base()}/variants/{variant['id']}.json",
                json={"variant": {"id": variant["id"], "inventory_policy": "deny"}},
                headers=_h(), timeout=20,
            )
            if policy_res.status_code != 200:
                variant_ok = False
                policy_failures += 1
                print(f"[DeadStock] Failed to set inventory_policy=deny for variant {variant['id']}: {policy_res.text}")
        except Exception as e:
            variant_ok = False
            policy_failures += 1
            print(f"[DeadStock] Error setting inventory_policy for variant {variant['id']}: {e}")

        if variant_ok:
            success_count += 1

    if skipped_locked:
        print(f"[DeadStock] Skipped {skipped_locked} inventory-locked variant(s) for product {shopify_product_id}")
    if policy_failures:
        print(f"[DeadStock] {policy_failures} variant(s) had inventory_policy update failures")

    print(f"[DeadStock] Zeroed inventory + set deny-policy for {success_count}/{len(variants)} variant(s) of product {shopify_product_id}")
    return success_count > 0



# ─────────────────────────────────────────────
# VARIANT LOCK (manual override protection)
# ─────────────────────────────────────────────

# LOCK_TYPES = ("price", "inventory", "image")

# def get_variant_lock_map(shopify_product_id: str) -> dict:
#     """Fetch every variant's lock flags in one pass.
#     Returns {variant_id: {"price": bool, "inventory": bool, "image": bool}}"""
#     lock_map = {}
#     try:
#         res = _shopify_request(
#             "GET", f"{_base()}/products/{shopify_product_id}.json",
#             params={"fields": "id,variants"}, headers=_h(),
#         )
#         res.raise_for_status()
#         variants = res.json().get("product", {}).get("variants", [])
#     except Exception as e:
#         print(f"[Lock] Failed to fetch variants for {shopify_product_id}: {e}")
#         return lock_map

#     for v in variants:
#         vid = v["id"]
#         flags = {"price": False, "inventory": False, "image": False}
#         try:
#             mf_res = _shopify_request(
#                 "GET", f"{_base()}/variants/{vid}/metafields.json",
#                 params={"namespace": "sync"}, headers=_h(),
#             )
#             if mf_res.status_code == 200:
#                 for mf in mf_res.json().get("metafields", []):
#                     key = mf.get("key", "")
#                     if key.endswith("_locked") and mf.get("value") == "true":
#                         lt = key.replace("_locked", "")
#                         if lt in flags:
#                             flags[lt] = True
#             else:
#                 print(f"[Lock] Metafield fetch failed for variant {vid}: HTTP {mf_res.status_code}")
#         except Exception as e:
#             print(f"[Lock] Metafield fetch failed for variant {vid}: {e}")
#         lock_map[vid] = flags
#     return lock_map
 

_lock_cache: dict[str, tuple[float, dict]] = {}
_LOCK_CACHE_TTL = 60  # seconds

LOCK_TYPES = ("price", "inventory", "image")

# def get_variant_lock_map(shopify_product_id: str, use_cache: bool = True) -> dict:
#     """Fetch every variant's lock flags in one pass.
#     Returns {variant_id: {"price": bool, "inventory": bool, "image": bool}}
#     Cached for _LOCK_CACHE_TTL seconds to avoid N sequential Shopify calls
#     on every modal open — lock status changes infrequently."""
#     if use_cache:
#         cached = _lock_cache.get(shopify_product_id)
#         if cached and (_time.time() - cached[0]) < _LOCK_CACHE_TTL:
#             return cached[1]

#     lock_map = {}
#     try:
#         res = _shopify_request(
#             "GET", f"{_base()}/products/{shopify_product_id}.json",
#             params={"fields": "id,variants"}, headers=_h(),
#         )
#         res.raise_for_status()
#         variants = res.json().get("product", {}).get("variants", [])
#     except Exception as e:
#         print(f"[Lock] Failed to fetch variants for {shopify_product_id}: {e}")
#         return lock_map

#     for v in variants:
#         vid = v["id"]
#         flags = {"price": False, "inventory": False, "image": False}
#         try:
#             mf_res = _shopify_request(
#                 "GET", f"{_base()}/variants/{vid}/metafields.json",
#                 params={"namespace": "sync"}, headers=_h(),
#             )
#             if mf_res.status_code == 200:
#                 for mf in mf_res.json().get("metafields", []):
#                     key = mf.get("key", "")
#                     if key.endswith("_locked") and mf.get("value") == "true":
#                         lt = key.replace("_locked", "")
#                         if lt in flags:
#                             flags[lt] = True
#             else:
#                 print(f"[Lock] Metafield fetch failed for variant {vid}: HTTP {mf_res.status_code}")
#         except Exception as e:
#             print(f"[Lock] Metafield fetch failed for variant {vid}: {e}")
#         lock_map[vid] = flags

#     _lock_cache[shopify_product_id] = (_time.time(), lock_map)
#     return lock_map

def get_variant_sync_state(shopify_product_id: str) -> dict:
    """Read all prices, SKU links and rules together; never default failed reads."""
    query = """
    query($id: ID!, $after: String) {
      product(id: $id) {
        title
        variants(first: 100, after: $after) {
          pageInfo { hasNextPage endCursor }
          edges { node {
            id price sku compareAtPrice inventoryQuantity selectedOptions { name value }
            aeSku: metafield(namespace: "aliexpress", key: "sku_id") { value }
            skuVerified: metafield(namespace: "aliexpress", key: "sku_link_verified") { value }
            increase: metafield(namespace: "sync", key: "price_increase") { id value }
            supplierHistory: metafield(namespace: "sync", key: "supplier_price_history") { id value }
            priceLock: metafield(namespace: "sync", key: "price_locked") { value }
            inventoryLock: metafield(namespace: "sync", key: "inventory_locked") { value }
            imageLock: metafield(namespace: "sync", key: "image_locked") { value }
          } }
        }
      }
    }
    """
    import json
    from decimal import Decimal
    state, cursor = {}, None
    while True:
        data = _graphql(query, {"id": _product_gid(shopify_product_id), "after": cursor})
        if not data.get("product"):
            raise RuntimeError("Shopify variant pricing rules could not be read")
        connection = data["product"]["variants"]
        for edge in connection["edges"]:
            node = edge["node"]
            vid = int(_numeric_id_from_gid(node["id"]))
            increase = Decimal((node.get("increase") or {}).get("value", "0"))
            if not increase.is_finite():
                raise ValueError(f"Invalid saved increase for variant {vid}")
            state[vid] = {
                "id": vid, "price": node["price"],
                "product_title": data["product"].get("title"),
                "sku": node.get("sku"),
                "compare_at_price": node.get("compareAtPrice"),
                "inventory_quantity": node.get("inventoryQuantity"),
                "ae_sku_id": (node.get("aeSku") or {}).get("value"),
                "sku_link_verified": (node.get("skuVerified") or {}).get("value") == "true",
                "price_increase": increase,
                "supplier_history": json.loads(node["supplierHistory"]["value"]) if node.get("supplierHistory") else None,
                "supplier_history_id": (node.get("supplierHistory") or {}).get("id"),
                "increase_metafield_id": (node.get("increase") or {}).get("id"),
                "label": " / ".join(option["value"] for option in node["selectedOptions"]
                                     if option["value"] != "Default Title"),
                "locks": {field: (node.get(field + "Lock") or {}).get("value") == "true"
                          for field in LOCK_TYPES},
            }
        page = connection["pageInfo"]
        if not page["hasNextPage"]:
            return state
        next_cursor = page["endCursor"]
        if not next_cursor or next_cursor == cursor:
            raise RuntimeError("Shopify variant pagination did not advance")
        cursor = next_cursor


def get_variant_lock_map(shopify_product_id: str, use_cache: bool = True) -> dict:
    if use_cache:
        cached = _lock_cache.get(shopify_product_id)
        if cached and (_time.time() - cached[0]) < _LOCK_CACHE_TTL:
            return cached[1]
    lock_map = {vid: row["locks"] for vid, row in get_variant_sync_state(shopify_product_id).items()}
    _lock_cache[shopify_product_id] = (_time.time(), lock_map)
    return lock_map


def _invalidate_lock_cache(shopify_product_id: str):
    _lock_cache.pop(shopify_product_id, None)





def get_locked_variant_ids(shopify_product_id: str, lock_type: str) -> set:
    return {vid for vid, flags in get_variant_lock_map(shopify_product_id).items() if flags.get(lock_type)}


def get_variant_price_increase_map(shopify_product_id: str) -> dict[int, float]:
    return {vid: float(row["price_increase"])
            for vid, row in get_variant_sync_state(shopify_product_id).items()
            if row["price_increase"]}


def save_variant_price_edits(shopify_product_id: str, edits: list) -> list:
    with _product_price_lock(shopify_product_id):
        return _save_variant_price_edits_locked(shopify_product_id, edits)


def _save_variant_price_edits_locked(shopify_product_id: str, edits: list) -> list:
    """Save each final price and its persistent adjustment in the same mutation."""
    from decimal import Decimal, InvalidOperation, ROUND_HALF_UP
    state = get_variant_sync_state(shopify_product_id)
    updates, seen = [], set()
    for edit in edits:
        try:
            vid = int(edit["variant_id"])
            price = Decimal(str(edit["price"]))
            if vid not in state or vid in seen:
                raise ValueError("Variant is missing from this product or duplicated")
            if not price.is_finite() or price < 0:
                raise ValueError("Price must be finite and non-negative")
            price = price.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            previous = state[vid]
            # Older clients may submit an absolute price without an increase.
            # An absolute edit to a locked selling price preserves its markup.
            # Only an explicit increase changes that saved rule while locked.
            # For unlocked variants, derive the adjustment from the current price.
            increase = (Decimal(str(edit["price_increase"])) if "price_increase" in edit
                        else previous["price_increase"] if previous["locks"]["price"]
                        else previous["price_increase"] + price - Decimal(str(previous["price"])))
            if not increase.is_finite():
                raise ValueError("Increase must be finite")
            increase = increase.quantize(Decimal("0.01"), rounding=ROUND_HALF_UP)
            updates.append({"variant_id": vid, "price": str(price), "price_increase": str(increase),
                            "increase_metafield_id": previous.get("increase_metafield_id")})
            seen.add(vid)
        except (KeyError, TypeError, ValueError, InvalidOperation) as exc:
            raise HTTPException(400, f"Invalid variant price edit: {exc}") from exc
    if not updates:
        raise HTTPException(400, "No variant price edits provided")
    # Validate the complete request before writing any batches.
    for offset in range(0, len(updates), 100):
        result = bulk_update_variant_prices(shopify_product_id, updates[offset:offset + 100])
        if not result["success"]:
            raise HTTPException(502, f"Failed to save variant prices and increases: {result['errors']}")
    _invalidate_lock_cache(shopify_product_id)
    return updates


def set_variant_price_increase(variant_id: int, amount: float) -> bool:
    """Persist a per-variant increase used by future AliExpress price syncs."""
    try:
        res = _shopify_request(
            "GET", f"{_base()}/variants/{variant_id}/metafields.json",
            params={"namespace": "sync", "key": "price_increase"}, headers=_h(),
        )
        existing = res.json().get("metafields", []) if res.status_code == 200 else []
        payload = {"metafield": {
            "namespace": "sync", "key": "price_increase",
            "value": str(float(amount)), "type": "number_decimal",
        }}
        if existing:
            saved = _shopify_request("PUT", f"{_base()}/metafields/{existing[0]['id']}.json", json=payload, headers=_h())
        else:
            saved = _shopify_request("POST", f"{_base()}/variants/{variant_id}/metafields.json", json=payload, headers=_h())
        saved.raise_for_status()
        return True
    except Exception as e:
        print(f"[VariantIncrease] Save failed for variant {variant_id}: {e}")
        return False


def is_variant_locked(variant_id: int, lock_type: str) -> bool:
    try:
        res = _shopify_request(
            "GET", f"{_base()}/variants/{variant_id}/metafields.json",
            params={"namespace": "sync", "key": f"{lock_type}_locked"}, headers=_h(),
        )
        if res.status_code != 200:
            return False
        mfs = res.json().get("metafields", [])
        return bool(mfs) and mfs[0].get("value") == "true"
    except Exception as e:
        print(f"[Lock] Check failed for variant {variant_id} ({lock_type}): {e}")
        return False


def set_variant_lock(variant_id: int, lock_type: str, locked: bool) -> bool:
    if lock_type not in LOCK_TYPES:
        return False
    key = f"{lock_type}_locked"
    try:
        res = _shopify_request(
            "GET", f"{_base()}/variants/{variant_id}/metafields.json",
            params={"namespace": "sync", "key": key}, headers=_h(),
        )
        existing = res.json().get("metafields", []) if res.status_code == 200 else []
        payload = {"metafield": {"namespace": "sync", "key": key, "value": "true" if locked else "false", "type": "single_line_text_field"}}
        if existing:
            r2 = _shopify_request("PUT", f"{_base()}/metafields/{existing[0]['id']}.json", json=payload, headers=_h())
        else:
            r2 = _shopify_request("POST", f"{_base()}/variants/{variant_id}/metafields.json", json=payload, headers=_h())
        r2.raise_for_status()
        print(f"[Lock] Variant {variant_id} {lock_type} {'locked' if locked else 'unlocked'}")
        return True
    except Exception as e:
        print(f"[Lock] Failed to set {lock_type} lock for variant {variant_id}: {e}")
        return False

def _throttle():
    global _last_call_time
    with _rate_lock:
        now = time.time()
        wait = MIN_INTERVAL - (now - _last_call_time)
        if wait > 0:
            time.sleep(wait)
        _last_call_time = time.time()


def _shopify_request(method: str, url: str, max_retries: int = 5, *, retry_ambiguous: bool = True, **kwargs) -> requests.Response:
    kwargs.setdefault("timeout", 20)
    for attempt in range(max_retries):
        _throttle()
        try:
            res = requests.request(method, url, **kwargs)
        except requests.RequestException as exc:
            if not retry_ambiguous or attempt == max_retries - 1:
                raise
            delay = min(float(attempt + 1), 5.0)
            print(f"[Shopify][Retry] {method} request failed: {exc}; retrying in {delay:.1f}s")
            time.sleep(delay)
            continue
        if res.status_code != 429 and res.status_code not in (500, 502, 503, 504):
            return res
        if res.status_code != 429 and not retry_ambiguous:
            return res
        if attempt == max_retries - 1:
            return res
        retry_after = res.headers.get("Retry-After")
        try:
            import math
            delay = float(retry_after)
            if not math.isfinite(delay) or delay < 0:
                raise ValueError("Invalid Retry-After")
        except (ValueError, TypeError):
            delay = min(2 ** attempt, 10.0)
        # Never cap Shopify's requested wait to five seconds.
        delay = max(delay, 0.5)
        print(f"[Shopify][Retry] HTTP {res.status_code} on {method} {url} — retrying in {delay:.1f}s (attempt {attempt+1}/{max_retries})")
        time.sleep(delay)
    print(f"[Shopify][RateLimit] Giving up after {max_retries} retries: {method} {url}")
    return res

def _fetch_inventory_levels_bulk(inventory_item_ids: list) -> dict:
    """
    Returns {inventory_item_id: {location_id: available}} using Shopify's
    batch inventory_levels endpoint — ONE call covers many items across
    ALL their locations, instead of one call per item per location.
    Shopify allows up to 50 inventory_item_ids per request.
    """
    if not inventory_item_ids:
        return {}
    levels_map = {}
    CHUNK = 50
    for i in range(0, len(inventory_item_ids), CHUNK):
        chunk = inventory_item_ids[i:i + CHUNK]
        ids_param = ",".join(str(x) for x in chunk)
        try:
            res = _shopify_request(
                "GET", f"{_base()}/inventory_levels.json",
                params={"inventory_item_ids": ids_param, "limit": 250},
                headers=_h(), timeout=20,
            )
            if res.status_code == 200:
                for lvl in res.json().get("inventory_levels", []):
                    iid = lvl["inventory_item_id"]
                    levels_map.setdefault(iid, {})[lvl["location_id"]] = lvl.get("available", 0)
            else:
                print(f"[Inventory] Bulk levels fetch failed: HTTP {res.status_code}")
        except Exception as e:
            print(f"[Inventory] Bulk levels fetch error: {e}")
    return levels_map

def _graphql_url() -> str:
    shop = settings.SHOPIFY_STORE.replace(".myshopify.com", "").strip()
    return f"https://{shop}.myshopify.com/admin/api/{settings.SHOPIFY_API_VERSION}/graphql.json"


def _graphql(query: str, variables: dict = None) -> dict:
    """Single throttled/retried POST to Shopify's GraphQL Admin API."""
    payload = {"query": query, "variables": variables or {}}
    res = _shopify_request("POST", _graphql_url(), json=payload, headers=_h(), timeout=30)
    res.raise_for_status()
    data = res.json()
    if "errors" in data:
        raise HTTPException(502, f"Shopify GraphQL error: {data['errors']}")
    return data.get("data", {})


def _variant_gid(variant_id) -> str:
    return f"gid://shopify/ProductVariant/{variant_id}"

def _product_gid(product_id) -> str:
    return f"gid://shopify/Product/{product_id}"

def _inventory_item_gid(item_id) -> str:
    return f"gid://shopify/InventoryItem/{item_id}"

def _location_gid(location_id) -> str:
    return f"gid://shopify/Location/{location_id}"

def _numeric_id_from_gid(gid: str) -> str:
    return gid.rsplit("/", 1)[-1]

def bulk_update_variant_prices(shopify_product_id: str, variant_prices: list) -> dict:
    """
    variant_prices: [{"variant_id": 123, "price": "19.99"}, ...]
    Updates ALL variant prices in ONE GraphQL mutation instead of N sequential REST PUTs.
    Returns {"success": bool, "updated": int, "errors": list}
    """
    if not variant_prices:
        return {"success": True, "updated": 0, "errors": []}

    mutation = """
    mutation productVariantsBulkUpdate($productId: ID!, $variants: [ProductVariantsBulkInput!]!) {
      productVariantsBulkUpdate(productId: $productId, variants: $variants, allowPartialUpdates: false) {
        productVariants { id price priceIncrease: metafield(namespace: "sync", key: "price_increase") { value }
          aeSku: metafield(namespace: "aliexpress", key: "sku_id") { value }
            skuVerified: metafield(namespace: "aliexpress", key: "sku_link_verified") { value } }
        userErrors { field message }
      }
    }
    """
    variants_input = []
    for edit in variant_prices:
        row = {"id": _variant_gid(edit["variant_id"])}
        if "price" in edit:
            row["price"] = str(edit["price"])
        if "price_increase" in edit:
            metafield = {"value": str(edit["price_increase"])}
            if edit.get("increase_metafield_id"):
                metafield["id"] = edit["increase_metafield_id"]
            else:
                metafield.update({"namespace": "sync", "key": "price_increase", "type": "number_decimal"})
            row["metafields"] = [metafield]
        if "supplier_history" in edit:
            import json
            history = {"value": json.dumps(edit["supplier_history"])}
            if edit.get("supplier_history_id"):
                history["id"] = edit["supplier_history_id"]
            else:
                history.update({"namespace": "sync", "key": "supplier_price_history", "type": "json"})
            row.setdefault("metafields", []).append(history)
        if "ae_sku_id" in edit:
            row.setdefault("metafields", []).append({"namespace": "aliexpress", "key": "sku_id",
                "type": "single_line_text_field", "value": str(edit["ae_sku_id"])})
        if "sku_link_verified" in edit:
            row.setdefault("metafields", []).append({"namespace": "aliexpress", "key": "sku_link_verified",
                "type": "boolean", "value": "true" if edit["sku_link_verified"] else "false"})
        variants_input.append(row)
    try:
        data = _graphql(mutation, {
            "productId": _product_gid(shopify_product_id),
            "variants": variants_input,
        })
        result = data.get("productVariantsBulkUpdate", {})
        errors = result.get("userErrors", [])
        returned = {row["id"]: row for row in result.get("productVariants", [])}
        updated = len(returned)
        from decimal import Decimal
        for edit in variant_prices:
            if "sku_link_verified" in edit:
                saved = returned.get(_variant_gid(edit["variant_id"]), {})
                if (saved.get("skuVerified") or {}).get("value") != ("true" if edit["sku_link_verified"] else "false"):
                    errors.append({"message": f"Supplier link verification was not saved for variant {edit['variant_id']}"})
            if "ae_sku_id" in edit:
                saved = returned.get(_variant_gid(edit["variant_id"]), {})
                if (saved.get("aeSku") or {}).get("value") != str(edit["ae_sku_id"]):
                    errors.append({"message": f"SKU link was not confirmed for variant {edit['variant_id']}"})
            if "price_increase" in edit:
                saved = returned.get(_variant_gid(edit["variant_id"]), {})
                amount = (saved.get("priceIncrease") or {}).get("value")
                if amount is None or Decimal(amount) != Decimal(str(edit["price_increase"])):
                    errors.append({"message": f"Increase was not confirmed for variant {edit['variant_id']}"})
        if errors:
            print(f"[BulkPrice] userErrors: {errors}")
        return {"success": not errors and updated == len(variants_input), "updated": updated, "errors": errors}
    except Exception as e:
        print(f"[BulkPrice] Mutation failed: {e}")
        return {"success": False, "updated": 0, "errors": [str(e)]}


# def bulk_set_inventory_quantities(quantities: list) -> dict:
#     """
#     quantities: [{"inventory_item_id": 111, "location_id": 222, "quantity": 5}, ...]
#     Sets inventory across MANY item/location pairs in ONE GraphQL mutation,
#     instead of N REST calls per variant per location.
#     Returns {"success": bool, "errors": list}
#     """
#     if not quantities:
#         return {"success": True, "errors": []}

#     mutation = """
#     mutation inventorySetQuantities($input: InventorySetQuantitiesInput!) {
#       inventorySetQuantities(input: $input) {
#         userErrors { field message }
#       }
#     }
#     """
#     input_quantities = [
#         {
#             "inventoryItemId": _inventory_item_gid(q["inventory_item_id"]),
#             "locationId": _location_gid(q["location_id"]),
#             "quantity": q["quantity"],
#         }
#         for q in quantities
#     ]
#     try:
#         data = _graphql(mutation, {
#             "input": {
#                 "name": "available",
#                 "reason": "correction",
#                 "ignoreCompareQuantity": True,
#                 "quantities": input_quantities,
#             }
#         })
#         errors = data.get("inventorySetQuantities", {}).get("userErrors", [])
#         if errors:
#             print(f"[BulkInventory] userErrors: {errors}")
#         return {"success": not errors, "errors": errors}
#     except Exception as e:
#         print(f"[BulkInventory] Mutation failed: {e}")
#         return {"success": False, "errors": [str(e)]}



def bulk_set_inventory_quantities(quantities: list) -> dict:
    """
    quantities: [{"inventory_item_id": 111, "location_id": 222, "quantity": 5}, ...]
    Sets inventory across many item/location pairs in ONE GraphQL mutation.
    If specific locations are rejected ("could not be found"), retries once
    without those entries instead of failing the whole batch.
    """
    if not quantities:
        return {"success": True, "errors": []}

    result = _run_inventory_mutation(quantities)
    if result["success"]:
        return result

    bad_indices = set()
    for err in result["errors"]:
        field = err.get("field", [])
        if len(field) >= 2 and field[-1] == "locationId":
            try:
                bad_indices.add(int(field[-2]))
            except (ValueError, IndexError):
                pass

    if bad_indices and len(bad_indices) < len(quantities):
        print(f"[BulkInventory] Retrying without {len(bad_indices)} invalid location entries")
        filtered = [q for i, q in enumerate(quantities) if i not in bad_indices]
        return _run_inventory_mutation(filtered)

    return result


def _run_inventory_mutation(quantities: list) -> dict:
    mutation = """
    mutation inventorySetQuantities($input: InventorySetQuantitiesInput!) {
      inventorySetQuantities(input: $input) {
        userErrors { field message }
      }
    }
    """
    input_quantities = [
        {
            "inventoryItemId": _inventory_item_gid(q["inventory_item_id"]),
            "locationId": _location_gid(q["location_id"]),
            "quantity": q["quantity"],
        }
        for q in quantities
    ]
    try:
        data = _graphql(mutation, {
            "input": {
                "name": "available",
                "reason": "correction",
                "ignoreCompareQuantity": True,
                "quantities": input_quantities,
            }
        })
        errors = data.get("inventorySetQuantities", {}).get("userErrors", [])
        if errors:
            print(f"[BulkInventory] userErrors: {errors}")
        return {"success": not errors, "errors": errors}
    except Exception as e:
        print(f"[BulkInventory] Mutation failed: {e}")
        return {"success": False, "errors": [str(e)]}
