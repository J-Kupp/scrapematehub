"""Match the public catalogue to existing Connect articles before filling gaps."""
from collections import defaultdict
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
import re

from adapters.lactalis.transform import AMBIGUOUS_CODES


@dataclass(frozen=True)
class ReviewedMatch:
    name: str
    pack: tuple[str, int]  # Grams or millilitres, as returned by measure().
    carton: int
    connect_name: str = ""


# Each key is BOTH the exact supplier SKU and the approved Connect ID.
REVIEWED_MATCHES = {
    "15192": ReviewedMatch("Galbani Mozzarella Lactose Free 100g", ("g", 100), 9),
    "15206": ReviewedMatch("Galbani Gorgonzola Cremoso D.O.P 200g", ("g", 200), 8),
    "38342": ReviewedMatch("Président Professionnel Cheesecake 1L", ("ml", 1000), 6),
    "42068": ReviewedMatch("Galbani Taleggio D.O.P. 2.2kg", ("g", 2200), 2),
    "50161": ReviewedMatch("Galbani Gorgonzola Cremoso D.O.P. 1.5kg", ("g", 1500), 2),
    "92335": ReviewedMatch("Galbani Mascarpone 500g", ("g", 500), 8),
    "99438": ReviewedMatch("Galbani Professionale Grana Padano Scaglie D.O.P. 500g", ("g", 500), 6),
    "15199": ReviewedMatch("Galbani Prosciutto Crudo Campagnolo 6kg", ("g", 6000), 2),
    "99456": ReviewedMatch("Galbani Professionale Mozzarella 12x80g, Eimer", ("g", 960), 4),
    "175989": ReviewedMatch("Galbani ‚Nduja Piccante 200g", ("g", 200), 6, "Galbani ‹Nduja Piccante 200g"),
    "176193": ReviewedMatch(
        "Galbani Professionale Mozzarella Fiordilatte Taglio Napoli, 2.5 KG", ("g", 2500), 2,
        "Galbani Professionale Mozzarella Fiordilatte Taglio Napoli, 2.5…",
    ),
    "176223": ReviewedMatch(
        "Galbani Professionale Mozzarella di Bufala Campana DOP 12x125g, Eimer", ("g", 1500), 3,
        "Galbani Professionale Mozzarella di Bufala Campana DOP 12x125g,…",
    ),
}

# Keep these cases in the review report until their disposition is confirmed.
PENDING_REVIEW = {"36364", "121094", "167231", "175979", "176263", "243012", "246263"}


def code_key(value: str) -> str:
    # Some existing imports assigned suffixes to collisions. Their entire group
    # normally requires review even if another product has the literal website code.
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
        reviewed = REVIEWED_MATCHES.get(key)
        if reviewed:
            candidates = [r for r in candidates if r["id"] == key == source["id"]]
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
        if reviewed:
            names_match = (source["catalogue_name"] == reviewed.name and
                           remote.get("name") in (reviewed.name, reviewed.connect_name or reviewed.name))
        else:
            names_match = source["name"].casefold().split() == str(remote.get("name", "")).casefold().split()
        if not names_match:
            yield source, remote, {}, "different_product_name"
            continue
        size = measure(source.get("vessel"))
        if size is None or size != measure(remote.get("vessel")) or (reviewed and size != reviewed.pack):
            yield source, remote, {}, "different_or_missing_pack_size"
            continue
        cartons = source.get("bundles", [])
        existing = remote.get("bundles") or []
        source_cartons = [(b["size"], b["type"]) for b in cartons]
        remote_cartons = [(b.get("size"), b.get("type")) for b in existing]
        if ((existing and remote_cartons != source_cartons) or
                (reviewed and remote_cartons != [(reviewed.carton, "CT")])):
            yield source, remote, {}, "different_carton"
            continue
        if key in PENDING_REVIEW:
            yield source, remote, {}, "pending_manual_review"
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
