import asyncio
import logging
import random
from collections import Counter
from urllib.robotparser import RobotFileParser

import httpx
from tenacity import retry, retry_if_exception_type, stop_after_attempt, wait_exponential

from adapters.base import SupplierAdapter
from adapters.lactalis.transform import AMBIGUOUS_CODES, parse_product, product_urls
from core.contracts import SupplierScrapeResult

USER_AGENT = "ScrapeMateHub/1.0 (+https://yourbarmate.com)"


class LactalisAdapter(SupplierAdapter):
    async def scrape(self, *, force_refresh: bool = False) -> SupplierScrapeResult:
        logger = logging.getLogger("supplier_service.lactalis")
        base = self.config.base_url.rstrip("/")
        sitemap = base + "/product_-sitemap.xml"
        settings = self.config.scrape_settings
        limit = max(0, int(settings.get("max_products", 0)))
        slots = asyncio.Semaphore(max(1, min(4, int(settings.get("concurrency", 2)))))
        low = max(.25, float(settings.get("min_delay_seconds", .25)))
        high = max(low, float(settings.get("max_delay_seconds", .55)))
        targets, parsed, failures, diagnostics = [], [], [], []
        robots = RobotFileParser()
        async with httpx.AsyncClient(headers={"User-Agent": USER_AGENT, "Accept-Language": "de-CH"}, timeout=30) as client:
            @retry(retry=retry_if_exception_type((httpx.TransportError, RuntimeError)),
                   stop=stop_after_attempt(3), wait=wait_exponential(min=1, max=8), reraise=True)
            async def fetch(url: str) -> str:
                if url != base + "/robots.txt" and not robots.can_fetch(USER_AGENT, url):
                    raise ValueError("Access disallowed by robots.txt")
                await asyncio.sleep(random.uniform(low, high))
                response = await client.get(url)
                if response.status_code == 429 or response.status_code >= 500:
                    raise RuntimeError(f"HTTP {response.status_code} for {url}")
                response.raise_for_status()
                return response.text

            logger.info("PROGRESS phase=discovering found=0 pages=0 expected=0")
            try:
                robots.parse((await fetch(base + "/robots.txt")).splitlines())
                urls = product_urls(await fetch(sitemap), base)
                targets = urls[:limit] if limit else urls
                diagnostics.append({"page_url": sitemap, "product_url_count": str(len(urls)), "source": "product_sitemap"})
                logger.info("PROGRESS phase=discovering found=%s pages=1 expected=%s", len(targets), len(urls))
            except (ValueError, SyntaxError, httpx.HTTPError, RuntimeError) as exc:
                failures.append({"stage": "discovery", "url": sitemap, "reason": str(exc)})

            processed = 0
            total = len(targets)
            logger.info("PROGRESS phase=processing found=%s processed=0 scraped=0 total=%s", total, total)

            async def process(url: str) -> None:
                nonlocal processed
                try:
                    async with slots:
                        parsed.append(parse_product(await fetch(url), url))
                except (ValueError, httpx.HTTPError, RuntimeError) as exc:
                    failures.append({"stage": "detail", "url": url, "reason": str(exc)})
                processed += 1
                logger.info("PROGRESS phase=processing found=%s processed=%s scraped=0 total=%s", total, processed, total)

            await asyncio.gather(*(process(url) for url in targets))

        counts = Counter(p.sku.lstrip("0") for p in parsed)
        products = []
        for product in sorted(parsed, key=lambda p: p.product_url):
            code = product.sku.lstrip("0")
            if code in AMBIGUOUS_CODES or counts[code] > 1:
                diagnostics.append({"url": product.product_url, "sku": product.sku, "reason": "ambiguous_article_code"})
            else:
                products.append(product)
        logger.info("PROGRESS phase=processing found=%s processed=%s scraped=%s total=%s", total, processed, len(products), total)
        return SupplierScrapeResult(products=products, failures=failures, discovered_product_urls=set(targets),
                                    listing_diagnostics=diagnostics, covered_product_url_count=processed,
                                    raw_record_count=len(parsed), interpreted_record_count=len(products))
