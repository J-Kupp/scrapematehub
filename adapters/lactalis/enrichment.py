"""Match the public catalogue to existing Connect articles before filling gaps."""
from collections import defaultdict
from decimal import Decimal, InvalidOperation
import re

from adapters.lactalis.transform import AMBIGUOUS_CODES


def code_key(value: str) -> str:
    # Some existing imports assigned suffixes to collisions. Their entire group
    # requires review even if another product has the literal website code.
    match = re.fullmatch(r"([0-9]+)(?:-(?:row)?[0-9]+)?", str(value))
    return match[1].lstrip("0") if match else ""


def measure(vessel: dict):
    units = {"kg": ("g", 1000), "g": ("g", 1), "l": ("ml", 1000),
             "dl": ("ml", 100), "cl": ("ml", 10), "ml": ("ml", 1)}
    if not vessel or vessel.get("unit") not in units:
        return None
    unit, factor = units[vessel["unit"]]
    try:
        size = Decimal(str(vessel.get("size")))
        return (unit, size * factor) if size.is_finite() and size > 0 else None
    except InvalidOperation:
        return None


def enrichment_plan(payloads: list[dict], remote_products: list[dict], limit: int | None):
    groups = defaultdict(list)
    for remote in remote_products:
        groups[code_key(remote["id"])].append(remote)
    local = defaultdict(list)
    for payload in payloads:
        local[code_key(payload["id"])].append(payload)
    for source in sorted(payloads, key=lambda p: p["id"])[:limit]:
        key = code_key(source["id"])
        candidates = groups.get(key, [])
        if not key or key in AMBIGUOUS_CODES or len(local[key]) != 1 or len(candidates) > 1:
            yield source, None, {}, "ambiguous_article_code"
            continue
        if not candidates:
            yield source, None, {}, "missing_remote_article"
            continue
        remote = candidates[0]
        if not str(remote["id"]).isdigit() or not str(source["id"]).isdigit():
            yield source, remote, {}, "article_code_suffix"
            continue
        if remote.get("status") != "ACTIVE":
            yield source, remote, {}, "remote_article_not_active"
            continue
        if source["name"].casefold().split() != str(remote.get("name", "")).casefold().split():
            yield source, remote, {}, "different_product_name"
            continue
        size = measure(source.get("vessel"))
        if size is None or size != measure(remote.get("vessel")):
            yield source, remote, {}, "different_or_missing_pack_size"
            continue
        cartons = source.get("bundles", [])
        existing = remote.get("bundles") or []
        if existing and [(b.get("size"), b.get("type")) for b in existing] != [
            (b["size"], b["type"]) for b in cartons
        ]:
            yield source, remote, {}, "different_carton"
            continue
        patch = {}
        properties = remote.get("custom_properties") or {}
        additions = {k: v for k, v in source.get("custom_properties", {}).items()
                     if k in {"description", "country"} and not properties.get(k)}
        if additions:
            patch["custom_properties"] = {**properties, **additions}
        if not remote.get("image") and source.get("image"):
            patch["image"] = source["image"]
        if not existing and cartons:
            patch["bundles"] = [{**cartons[0], "id": f"{remote['id']}__bundle"}]
        yield source, remote, patch, ""
