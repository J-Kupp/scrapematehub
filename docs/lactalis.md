# Lactalis Professional Switzerland

The adapter reads the German public product sitemap and the linked product pages over HTTP. A complete run requires no credentials. Start it with `python scraper.py scrape-supplier lactalis`. The disabled default schedule leaves runs under operator control.

The supplier's article code is the export ID. The product information section supplies the pack weight or volume, pieces per carton, origin and dietary claims where published. Descriptions retain approximate weights and preparation notes. Images come from the main product. No customer prices are available from this catalogue.

Duplicate article codes are excluded in full and listed with both URLs in the listing diagnostics. The two confirmed collisions, 176366 and 586462, are also excluded on limited runs. Check both source pages before removing either code from the exclusion list.

Connect sync only enriches existing active articles. The numeric article code (with or without leading zeros), product name, pack measurement and any existing carton must agree. Duplicate IDs including suffixed variants, missing remote articles and packaging conflicts appear in the sync report under `review_products`. The sync reads individual Connect product details because the collection omits images and custom properties. For eligible articles, the sync fills missing images, descriptions, countries and cartons. Existing prices, ordering settings, categories and status are preserved.

For the twelve manually reviewed entries in `REVIEWED_MATCHES`, match the literal supplier SKU to the same literal Connect ID. Both records must still match the reviewed title, pack measurement and carton. Three entries also accept their specific reviewed Connect title. A missing target or changed record goes back to review. The seven undecided entries in `PENDING_REVIEW` require a separate decision.
