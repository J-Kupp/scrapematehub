# New Supplier

This is the required procedure for adding or changing a supplier adapter. Follow it together with
[AGENTS.md](../AGENTS.md) and [Architecture](architecture.md).

## Before Writing Code

1. Confirm that the public supplier pages may be scraped and identify robots, login, rate-limit,
   pagination, sitemap, menu, and API behavior.
2. Define the expected supplier slug using lowercase ASCII and hyphens only when needed.
3. Decide how products are discovered and how a zero-result discovery will fail or fall back.
4. Identify stable product identity, detail-page fields, images, category path, and packaging evidence.

## Required Files

Create all of these in the same PR:

```text
adapters/<supplier>/__init__.py
adapters/<supplier>/scraper.py
adapters/<supplier>/transform.py
adapters/<supplier>/fixtures/<representative listing and detail samples>
tests/test_<supplier>_transform.py
```

Then register the adapter in `adapters/__init__.py` and add a disabled default entry to
`suppliers.json`. Include the expected token environment-variable name, output path, safe catalog
policy, disabled schedule, and conservative scraping settings.

## Implementation Rules

- The scraper discovers and fetches supplier truth. The transformer parses supplier-specific
  fields and returns only `NormalizedProduct` instances.
- De-duplicate product detail URLs using the supplier's stable product identifier.
- Use absolute canonical URLs and persist useful diagnostics/failures in `SupplierScrapeResult`.
- Emit both `PROGRESS` marker formats on every run. Counters must never decrease.
- Bound concurrency and add a small randomized request delay. Do not depend on a local browser,
  local cache, local config file, or files outside configured runtime roots.
- Do not place shared validation/import policy inside the adapter.
- Preserve the supplier's published vessel value and unit. The shared cleaner, not the adapter,
  applies the YourBarMate vessel-size precision contract:
  - `g`, `ml`, and `quantity`: whole numbers
  - `cl`: one decimal place
  - `dl`: two decimal places
  - `kg` and `l`: three decimal places

## Tests Required

Tests must use committed fixtures and prove:

1. A representative listing discovers at least one product URL.
2. Pagination/menu/sitemap fallback behavior works where applicable.
3. A detail fixture maps important fields correctly: SKU, name, canonical URL, category, image,
   packaging, and supplier-specific critical data.
4. Empty discovery produces an explicit failure or a tested fallback.
5. Any supplier-specific fractional or very small vessel size is covered by a fixture test. The
   expected API-ready rounding belongs to the shared cleaner test, not copied into the adapter.

Run the full suite locally:

```bash
.venv/bin/python -m unittest discover -s tests -v
```

## Dashboard Onboarding

The dashboard is for operations, not source-code authoring.

1. After code is merged and deployed, open **Connections** or **Add supplier**.
2. Confirm the adapter, transformer, fixtures/tests, and expected secret are detected.
3. Add the supplier token through **Edit supplier**. It is stored in the configured shared secrets
   backend and is not shown again.
4. Keep the schedule disabled until a Fargate scrape/dry-run validates the expected catalogue size.
5. Choose the catalog policy deliberately:
   - `delete_missing`: products missing from a complete new supplier run become inactive.
   - `keep_existing`: update matching products and add new ones, without inactivating old products.
6. Run a scrape first, review failures/corrections, then perform the first sync.

## Delivery Checklist

```text
codex/<topic> branch
-> implement adapter + fixtures + tests + default config
-> remove/update stale supplier-specific code, docs, fixtures, and config
-> .venv/bin/python tools/check_repo_hygiene.py
-> local tests
-> commit and push
-> PR and CI
-> merge to main
-> verify EC2 deploy and worker image build
-> run a limited Fargate smoke test
-> configure token/schedule in dashboard
-> perform first controlled sync
```

Never repair deployed source over SSH. If the live adapter is wrong, make a new PR and redeploy it.

### Fredy's read-only catalogue

Use **Run read-only scrape** on the Fredy's supplier page. The job reads the public Swiss
catalogue. The comparison uses raw supplier weights and compares names, article numbers,
active status and case quantities before proposing missing ingredients, allergens or nutrition.

For an optional comparison restricted to a selected assortment, prepare a reference with
`python -m adapters.fredys.comparison --connect EXPORT.csv --articles SKUS.txt --as-of TIMESTAMP --output catalog_reference.json`.
Give one SKU per line and use the Connect export timestamp. Install the reference under
`SCRAPER_STATE_ROOT/fredys/catalog_reference.json` on the control plane. It contains only the
selected SKUs, matching fields and availability of optional data. The dashboard shows the
reference date and reasons for every open case. Refresh this reference after a new Connect
export or assortment change. Without a reference the job exports the public catalogue alone.

To apply an explicitly approved Fredy's review, queue a managed Sync job on the control plane
with `python -m adapters.fredys.apply --database DB --source-job ID --queue`.
Pass a Fredy's Connect session through stdin over a protected channel, with TMPDIR set to
private runtime storage. The worker consumes and removes the transient credential, checks
the approved job log against the raw catalogue and reference, and rechecks live identities.
It only patches missing reviewed product properties. The job reports fields confirmed by
individual product reads, including whether Connect retained nutrition information.

The default Fredy's reference covers the full supplier catalogue. Omit `--articles` when
preparing it from a full Connect export. The review compares every discovered SKU and lists
missing SKUs for creation regardless of customer orders. Applying the review creates active
products with published packaging and fills missing supported properties on existing matches.
Existing packaging, prices and products outside the website assortment are preserved.
