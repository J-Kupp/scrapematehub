from decimal import Decimal
import time
from urllib.parse import quote

from adapters.fredys.apply import approved_values

# Supplier catalogue sections for products whose web listing uses a broader category.
SECTIONS = {
    "4207": "Buns & Brioche", "4208": "Süsses zur Pause & to go", "4209": "Süsses zur Pause & to go",
    "4210": "Süsses zur Pause & to go", "4213": "Brote", "4215": "Sandwichbrötli", "4216": "Saisonales",
}
CATEGORY_NAMES = {"Kleinbrötli": "Brötli", "Bio": "BIO-Sortiment", "Süsses": "Süsses zur Pause & to go",
                  "Snacks": "Bella Italia & Snacks"}


def creation_payload(product, categories):
    category_name = SECTIONS.get(product.sku, CATEGORY_NAMES.get(product.category_path, product.category_path))
    matches = [c["id"] for c in categories if c["name"] == category_name]
    size = Decimal(product.vessel_size.replace(",", "."))
    if (len(matches) != 1 or product.vessel_unit not in {"g", "kg"} or not size.is_finite() or size <= 0
            or not product.bundle_size.isdigit() or int(product.bundle_size) < 1 or product.bundle_type != "CT"):
        raise ValueError(f"Missing category or packaging evidence for new article {product.sku}")
    payload = {"id": product.sku, "name": product.item_name, "category": matches[0], "status": "ACTIVE",
               "order_by": "vessel", "vessel": {"size": float(size), "unit": product.vessel_unit},
               "bundles": [{"size": int(product.bundle_size), "type": "CT"}]}
    fields = [k for k in ("ingredients", "allergens") if getattr(product, k)]
    if fields:
        payload["custom_properties"] = approved_values(product, fields)
    return payload


def verify_created(remote, payload):
    for key in ("id", "name", "category", "status", "order_by"):
        if remote.get(key) != payload[key]:
            raise ValueError(f"Connect identity mismatch on {payload['id']}: {key}")
    vessel = remote.get("vessel") or {}
    bundles = remote.get("bundles") or []
    if (any(vessel.get(k) != v for k, v in payload["vessel"].items()) or len(bundles) != 1
            or any(bundles[0].get(k) != v for k, v in payload["bundles"][0].items())):
        raise ValueError(f"Connect packaging mismatch on {payload['id']}")
    for key, expected in payload.get("custom_properties", {}).items():
        value = (remote.get("custom_properties") or {}).get(key)
        if key == "allergens" and isinstance(value, list):
            value = sorted(value)
        if value != expected:
            raise ValueError(f"Connect field mismatch on {payload['id']}: {key}")


def create_if_missing(client, payload):
    path = "products/" + quote(payload["id"], safe="")
    lookup = client.get(path)
    if lookup.status_code != 404:
        lookup.raise_for_status()
        verify_created(lookup.json(), payload)
        return False
    response = client.post("products", json=payload)
    response.raise_for_status()
    # Connect can acknowledge the POST before its detail endpoint sees the new SKU.
    # Only repeat the read. A second POST could create a duplicate.
    for delay in (0, 1, 2, 4, 8, 15, 30):
        if delay:
            time.sleep(delay)
        lookup = client.get(path, headers={"Cache-Control": "no-cache"})
        if lookup.status_code != 404:
            break
    lookup.raise_for_status()
    verify_created(lookup.json(), payload)
    return True
