"""Compare raw supplier values with a dated, read-only Connect reference."""

import argparse
import csv
import json
import re
from collections import defaultdict
from datetime import datetime
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import NamedTuple


FIELDS = {"ingredients": "ingredients", "allergens": "allergens", "nutrition_facts": "nutritional_values"}
REFERENCE_FIELDS = ("name", "status", "vessel.size", "vessel.unit", "bundles[].type", "bundles[].size")


class ArticlePresentation(NamedTuple):
    name: str
    size: str
    unit: str
    pieces: str


# Reviewed against Fredy's 2027 catalogue. Each pair is (website, Connect export).
# These values identify the articles for enrichment only. They are never applied to either record.
REVIEWED_PRESENTATIONS = {
    "4067": (ArticlePresentation("TK Donut mit Schoggi gefüllt *", "69", "g", "48"),
             ArticlePresentation("Donut mit Schoggi gefüllt", "67", "g", "48")),
    "4171": (ArticlePresentation("TK Laugenbrötli SGA *", "32", "g", "120"),
             ArticlePresentation("Laugenbrötli mini", "32", "g", "120")),
    "4199": (ArticlePresentation("TK Laugenbrezel mit gesalzener Butter*", "0", "kg", "30"),
             ArticlePresentation("Laugenbrezel mit Salz und gesalzener Butter", "115", "g", "30")),
    "4201": (ArticlePresentation("GTG Franzbrötchen SGA", "100", "g", "60"),
             ArticlePresentation("Franzbrötchen", "100", "g", "40")),
    "4206": (ArticlePresentation("HB Holzofen Gastro Sauerteigbrot", "600", "g", "10"),
             ArticlePresentation("Holzofen Gastro Sauerteigbrot", "410", "g", "16")),
    "5883": (ArticlePresentation("TK Jumbo-Toast mit Butter *", "1", "kg", "5"),
             ArticlePresentation("Jumbo-Toast mit Butter", "1300", "g", "5")),
    "8147": (ArticlePresentation("HB Holzofen-Grossbrote assortiert", "410", "g", "18"),
             ArticlePresentation("Holzofen-Grossbrote assortiert", "1", "quantity", "18")),
    "8273": (ArticlePresentation("HB Grossbrote assortiert", "440", "g", "18"),
             ArticlePresentation("Grossbrote assortiert", "1", "quantity", "18")),
    "8936": (ArticlePresentation("HB Tischbrötli-Mixkarton Nr. 1", "35", "g", "200"),
             ArticlePresentation("Tischbrötli-Mixkarton Nr.1", "36", "g", "200")),
}


def matches_reviewed_pair(product, entry):
    source = ArticlePresentation(product.item_name, product.vessel_size, product.vessel_unit, product.bundle_size)
    target = ArticlePresentation(entry["name"], entry["vessel.size"], entry["vessel.unit"], entry["bundles[].size"])
    return entry["bundles[].type"] == "PK" and REVIEWED_PRESENTATIONS.get(product.sku) == (source, target)


def title(name):
    name = re.sub(r"\b(hb|gtg|tg|tk|sga|ips)\b", " ", name.casefold())
    name = re.sub(r"ø\s*(?=\d+\s*cm)", "", name)
    name = re.sub(r"\bch-knospe\b", "knospe", name)
    name = re.sub(r"(\d)[,.]0(?=\s*cm\b)", r"\1", name)
    return re.sub(r"[^\w]", "", name)


def same_name(code, source, target):
    if title(source) == title(target):
        return True
    flavour = {"4134": "Felchlin-Schoggi", "4135": "Zitrone", "4136": "Rüebli"}.get(code)
    return (flavour and title(source) == title(f"{flavour} Kuchenwürfel")
            and title(target) == title(f"Kuchenwürfel {flavour}"))


def grams(size, unit):
    try:
        result = Decimal(size.replace(",", ".")) * {"kg": 1000, "g": 1}[unit]
        return result if result.is_finite() and result > 0 else None
    except (InvalidOperation, KeyError):
        return None


def make_reference(articles, reader, as_of):
    if not articles or not {"id", *REFERENCE_FIELDS, *FIELDS}.issubset(reader.fieldnames or []):
        raise ValueError("Expected a nonempty SKU list and a Fredy's Connect catalogue export")
    rows = {sku: [] for sku in sorted(articles)}
    for row in reader:
        if row["id"] in rows:
            entry = {key: row[key] for key in REFERENCE_FIELDS}
            entry["empty_fields"] = [key for key in FIELDS if not row[key].strip()]
            rows[row["id"]].append(entry)
    return {"as_of": as_of, "articles": rows}


def compare_reference(products, reference):
    source = defaultdict(list)
    for p in products:
        source[p.sku].append(p)
    review, proposals = [], {}
    matched = 0
    for sku, entries in reference["articles"].items():
        reasons = []
        candidates = source[sku]
        if len(candidates) != 1:
            reasons.append("Website ohne Treffer" if not candidates else "Mehrere Produktseiten")
        if len(entries) != 1:
            reasons.append("Connect ohne Treffer" if not entries else "Mehrere Connect-Artikel")
        if len(entries) == 1 and entries[0]["status"] != "ACTIVE":
            reasons.append("Connect-Artikel inaktiv")
        if len(candidates) == len(entries) == 1:
            p, r = candidates[0], entries[0]
            if not matches_reviewed_pair(p, r):
                if not same_name(sku, p.item_name, r["name"]):
                    reasons.append("Produktbezeichnung prüfen")
                weight = grams(p.vessel_size, p.vessel_unit)
                if not weight or weight != grams(r["vessel.size"], r["vessel.unit"]):
                    reasons.append("Stückgewicht prüfen")
                if (not p.bundle_size.isdigit() or int(p.bundle_size) <= 0
                        or p.bundle_size != r["bundles[].size"] or r["bundles[].type"] not in {"CT", "PK"}):
                    reasons.append("Karton prüfen")
        if reasons:
            review.append({"sku": sku, "reason": ", ".join(reasons)})
        else:
            matched += 1
            fields = [field for field, attr in FIELDS.items() if field in r["empty_fields"] and getattr(p, attr)]
            if fields:
                proposals[sku] = fields
    return {"as_of": reference["as_of"], "checked": len(reference["articles"]),
            "matched": matched, "with_additions": len(proposals), "review": review, "proposals": proposals}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description="Prepare a minimal Fredy's reference from a Connect export.")
    parser.add_argument("--connect", type=Path, required=True)
    parser.add_argument("--articles", type=Path, required=True, help="One customer article number per line")
    parser.add_argument("--as-of", required=True, type=datetime.fromisoformat, help="Timestamp of the Connect export")
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args()
    skus = set(args.articles.read_text(encoding="utf-8").split())
    with args.connect.open(encoding="utf-8-sig", newline="") as handle:
        reference = make_reference(skus, csv.DictReader(handle), args.as_of.isoformat())
    args.output.write_text(json.dumps(reference, ensure_ascii=False), encoding="utf-8")
