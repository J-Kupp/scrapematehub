import asyncio
import logging
import random
from collections import Counter
from urllib.robotparser import RobotFileParser

import httpx
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from adapters.base import SupplierAdapter
from adapters.fredys.transform import listing_links, parse_product
from core.contracts import SupplierScrapeResult

USER_AGENT = "ScrapeMateHub/1.0 (+https://yourbarmate.com)"


class FredysAdapter(SupplierAdapter):
    async def scrape(self, *, force_refresh=False):
        logger = logging.getLogger("supplier_service.fredys")
        base = self.config.base_url.rstrip("/")
        root = base + "/de/bestellung/sortiment"
        settings = self.config.scrape_settings
        limit = max(0, int(settings.get("max_products", 0)))
        pages = max(0, int(settings.get("max_pages", 0)))
        slots = asyncio.Semaphore(max(1, min(3, int(settings.get("concurrency", 2)))))
        low = max(.25, float(settings.get("min_delay_seconds", .25)))
        high = max(low, float(settings.get("max_delay_seconds", .55)))
        targets, products, failures, diagnostics = {}, [], [], []
        robots = RobotFileParser()
        async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT}, timeout=30) as client:
            @retry(retry=retry_if_exception_type((httpx.TransportError, RuntimeError)),
                   stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=8), reraise=True)
            async def fetch(url):
                if url != base + "/robots.txt" and not robots.can_fetch(USER_AGENT, url):
                    raise ValueError(f"Disallowed by robots.txt: {url}")
                await asyncio.sleep(random.uniform(low, high))
                response = await client.get(url)
                if url == base + "/robots.txt" and response.status_code in (404, 410):
                    return ""
                if response.status_code == 429 or response.status_code >= 500:
                    raise RuntimeError(f"HTTP {response.status_code} for {url}")
                response.raise_for_status()
                return response.text

            logger.info("PROGRESS phase=discovering found=0 pages=0 expected=0")
            robots.parse((await fetch(base + "/robots.txt")).splitlines())
            categories, direct = listing_links(await fetch(root), root)
            targets.update(dict.fromkeys(direct, "Sortiment"))
            for i, (url, category) in enumerate(sorted(categories.items())[:pages or None], 1):
                _, links = listing_links(await fetch(url), url)
                if not links:
                    raise ValueError(f"No product links on category {url}")
                for link in links:
                    targets.setdefault(link, category)
                diagnostics.append({"page_url": url, "product_url_count": str(len(links))})
                logger.info("PROGRESS phase=discovering found=%s pages=%s expected=0", len(targets), i)
            if not targets:
                raise ValueError("Fredy's assortment contains no product URLs")
            urls = sorted(targets)[:limit or None]
            total = len(urls)
            processed = 0
            logger.info("PROGRESS phase=processing found=%s processed=0 scraped=0 total=%s", total, total)

            async def process(url):
                nonlocal processed
                async with slots:
                    try:
                        products.append(parse_product(await fetch(url), url, targets[url]))
                    except (ValueError, RuntimeError, httpx.HTTPError) as exc:
                        failures.append({"stage": "detail", "url": url, "reason": str(exc)})
                    processed += 1
                    logger.info("PROGRESS phase=processing found=%s processed=%s scraped=%s total=%s",
                                total, processed, len(products), total)

            await asyncio.gather(*(process(url) for url in urls))
        if failures:
            raise RuntimeError(f"Incomplete Fredy's assortment: {len(failures)} failures, first: {failures[0]}")
        duplicates = [sku for sku, count in Counter(p.sku for p in products).items() if count > 1]
        if duplicates:
            raise ValueError(f"Duplicate Fredy's article numbers: {sorted(duplicates)}")
        return SupplierScrapeResult(
            products=sorted(products, key=lambda p: p.sku), failures=failures,
            discovered_product_urls=set(urls), listing_diagnostics=diagnostics,
            covered_product_url_count=processed, raw_record_count=processed,
            interpreted_record_count=len(products),
        )
