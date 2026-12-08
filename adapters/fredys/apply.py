"""Apply only missing fields proposed by one completed Fredy's ScrapeMate review."""

import argparse
from collections import Counter
from datetime import datetime, timezone
import json
import sys
import tempfile
from pathlib import Path
from urllib.parse import quote

import httpx

from adapters.fredys.comparison import FIELDS, compare_reference
from models import SyncSummary
from orchestrator import compute_products_checksum, load_products_from_jsonl, log_run_summary, setup_service_logger, write_json
from webapp.db import connect
from webapp.jobs import extract_worker_run_summary, get_job, queue_job


# Connect uses a single H code for these individual tree nuts.
ALLERGEN_CODES = {
    "glutenhaltiges Getreide": "A", "Eier": "C", "Soja": "F", "Milch (einschliesslich Lactose)": "G",
    "Mandeln": "H", "Haselnüsse": "H", "Walnüsse": "H", "Macadamianüsse": "H", "Pistazien": "H",
    "Cashewnüsse": "H", "Pecannüsse": "H", "Paranüsse": "H", "Sellerie": "L", "Senf": "M",
    "Sesam": "N", "Sulfite": "O",
}


def approved_values(product, fields):
    result = {}
    for field in fields:
        value = getattr(product, FIELDS[field])
        if not value:
            raise ValueError(f"Missing reviewed source value: {product.sku} {field}")
        if field == "allergens":
            value = sorted({ALLERGEN_CODES[label.strip()] for label in value.split(",")})
        result[field] = value
    return result


def missing(value):
    return value is None or value == [] or (isinstance(value, str) and not value.strip())


def check_identity(remote, sku, reference):
    bundles = remote.get("bundles") or []
    vessel = remote.get("vessel") or {}
    expected_bundles = [(reference["bundles[].size"], reference["bundles[].type"])] if reference["bundles[].size"] else []
    if (remote.get("id") != sku or remote.get("status") != "ACTIVE" or remote.get("name") != reference["name"]
            or str(vessel.get("size")) != reference["vessel.size"] or vessel.get("unit") != reference["vessel.unit"]
            or [(str(b.get("size")), b.get("type")) for b in bundles] != expected_bundles):
        raise ValueError(f"Connect identity or packaging changed for {sku}")


def get_product(client, path):
    response = client.get(path)
    response.raise_for_status()
    return response.json()


def fill_product(client, sku, reference, values, nutrition_supported):
    path = "products/" + quote(sku, safe="")
    before = get_product(client, path)
    check_identity(before, sku, reference)
    properties = before.get("custom_properties") or {}
    additions = {k: v for k, v in values.items() if missing(properties.get(k))}
    if not nutrition_supported:
        additions.pop("nutrition_facts", None)
    if not additions:
        return {}, nutrition_supported
    # The nested object can be replaced by PATCH. Keep every previously stored property.
    def patch():
        return client.patch(path, json={"custom_properties": {**properties, **additions}})
    response = patch()
    if response.status_code in (400, 422) and "nutrition_facts" in additions and "nutrition" in response.text.lower():
        del additions["nutrition_facts"]
        nutrition_supported = False
        if not additions:
            return {}, False
        response = patch()
    response.raise_for_status()
    after = get_product(client, path)
    check_identity(after, sku, reference)
    after_properties = after.get("custom_properties") or {}
    if ({k: v for k, v in before.items() if k != "custom_properties"}
            != {k: v for k, v in after.items() if k != "custom_properties"}
            or any(after_properties.get(k) != v for k, v in properties.items() if k not in additions)):
        raise ValueError(f"Unrelated Connect fields changed for {sku}")
    if "nutrition_facts" in additions and missing(after_properties.get("nutrition_facts")):
        nutrition_supported = False
        del additions["nutrition_facts"]
    for k, v in additions.items():
        stored = after_properties.get(k)
        if k == "allergens" and isinstance(stored, list):
            stored = sorted(stored)
        if stored != v:
            raise ValueError(f"Connect readback differs for {sku} {k}")
    return additions, nutrition_supported


def apply_job(args):
    logger = setup_service_logger()
    token = args.session_file.read_text().strip()
    args.session_file.unlink()
    db = connect(args.database)
    try:
        job = get_job(db, args.source_job)
    finally:
        db.close()
    if not job or (job["supplier_slug"], job["job_type"], job["status"]) != ("fredys", "scrape_only", "succeeded"):
        raise ValueError("Expected a successful Fredy's read-only job")
    source = extract_worker_run_summary(Path(job["log_path"]).read_text())
    paths = source["output_paths"]
    products = load_products_from_jsonl(Path(paths["raw_jsonl"]))
    if source["checksum"] != compute_products_checksum(products):
        raise ValueError("The raw catalogue no longer belongs to the approved job")
    reference = json.loads(Path(paths["remote_products_snapshot"]).with_name("catalog_reference.json").read_text())
    audit = compare_reference(products, reference)
    if audit != source["catalog_comparison"]:
        raise ValueError("The review or reference has changed since approval")
    by_sku = {p.sku: p for p in products}
    plan = {sku: approved_values(by_sku[sku], fields) for sku, fields in audit["proposals"].items()}
    summary = SyncSummary(supplier_slug="fredys", dry_run=False, inactivation_skipped=True)
    counts = Counter()
    nutrition_supported = audit.get("scope") != "full_catalogue"
    written = {}
    with httpx.Client(base_url="https://connect.yourbarmate.com/api/", headers={"Authorization": "Bearer " + token},
                      timeout=40) as client:
        account = client.get("account/contact")
        account.raise_for_status()
        if account.json().get("name") != "Fredy's AG":
            raise ValueError("Expected a Fredy's Connect session")
        created = []
        creation_ids = audit.get("create_articles", [])
        if creation_ids:
            from adapters.fredys.catalogue import creation_payload, create_if_missing

            categories = get_product(client, "categories")["categories"]
            payloads = [creation_payload(by_sku[sku], categories) for sku in creation_ids]
        else:
            payloads = []
        for sku in plan:
            check_identity(get_product(client, "products/" + quote(sku, safe="")), sku, reference["articles"][sku][0])
        for payload in payloads:
            if create_if_missing(client, payload):
                created.append(payload["id"])
                summary.created_products += 1
        for sku, values in plan.items():
            changes, nutrition_supported = fill_product(client, sku, reference["articles"][sku][0], values,
                                                       nutrition_supported)
            if changes:
                written[sku] = list(changes)
                counts.update(changes.keys())
                summary.updated_products += 1
            else:
                summary.unchanged_products += 1
            logger.info("PROGRESS phase=syncing uploaded=%s created=%s updated=%s failed=0 total=%s",
                        summary.created_products + summary.updated_products, summary.created_products,
                        summary.updated_products, len(plan) + len(payloads))
    sync = summary.to_dict()
    sync.update(source_job=args.source_job, created_articles=created, verified_fields=dict(counts), verified_articles=written,
                nutrition_supported=nutrition_supported)
    result = dict(source, mode="sync_from_export", dry_run=False, generated_at=datetime.now(timezone.utc).isoformat(),
                  sync_summary=sync, stages={**source["stages"], "scrape": {"performed": False},
                                             "sync": {**sync, "performed": True, "uploaded_products": len(written) + len(created)}})
    write_json(Path(paths["sync_report"]), sync)
    write_json(Path(paths["run_summary"]), result)
    log_run_summary(logger, result)


def enqueue(args):
    token = sys.stdin.read().strip()
    if not token:
        raise ValueError("Supply a scoped Fredy's Connect session on stdin")
    with tempfile.NamedTemporaryFile(mode="w", prefix="fredys-session-", delete=False) as handle:
        handle.write(token)
    db = connect(args.database)
    try:
        command = [sys.executable, "-m", "adapters.fredys.apply", "--source-job", str(args.source_job),
                   "--database", str(args.database), "--session-file", handle.name]
        return queue_job(db, supplier_slug="fredys", job_type="sync_from_export",
                         requested_by="operator", env_file_ref="", command=command)
    except Exception:
        Path(handle.name).unlink(missing_ok=True)
        raise
    finally:
        db.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source-job", type=int, required=True)
    parser.add_argument("--database", type=Path, required=True)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--session-file", type=Path)
    mode.add_argument("--queue", action="store_true", help="Queue a managed Sync job with a supplier session on stdin")
    args = parser.parse_args()
    if args.queue:
        print(enqueue(args))
    else:
        apply_job(args)
