from pathlib import Path
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

import httpx

from adapters.lactalis import LactalisAdapter
from adapters.lactalis.transform import parse_product, product_urls
from cleaner import clean_rows
from config import get_supplier_config
from export import build_csv_rows
from ybm import sync_rows_to_ybm, sync_to_ybm

BASE = "https://www.lactalisprofessional.ch"
FIXTURES = Path(__file__).resolve().parents[1] / "adapters/lactalis/fixtures"
XML = (FIXTURES / "sitemap.xml").read_text()
DETAIL = (FIXTURES / "detail.html").read_text()
URL = BASE + "/our-products/galbani-professionale-mozzarella-di-bufala-aop-12x125g-eimer/"


class LactalisTransformTests(TestCase):
    def test_sitemap_includes_only_this_hosts_german_product_pages(self):
        injected = XML.replace("</urlset>", "<url><loc>https://example.org/our-products/foreign/</loc></url></urlset>")
        urls = product_urls(injected, BASE)
        self.assertEqual(len(urls), 2)
        self.assertIn(BASE + "/our-products/vallelata-scamorza-affumicata-180g/", urls)

    def test_source_identity_pack_image_and_description(self):
        p = parse_product(DETAIL, URL)
        self.assertEqual((p.sku, p.canonical_url, p.category_path, p.country), ("176223", URL, "Lactalis", "IT"))
        self.assertIn("12x125g", p.item_name)
        self.assertIn("Büffelmozzarella", p.description)
        self.assertIn("Secchiello-Mozzarella", p.image_url)
        rows, _ = clean_rows(build_csv_rows([p], "lactalis"), structured_item_ids={p.sku})
        self.assertEqual([rows[0][k] for k in ("Vessel size", "Vessel unit", "Bundle size", "Bundle type", "Price")],
                         ["1.5", "kg", "3", "CT", ""])

    def test_inner_multipack_is_distinct_from_outer_carton(self):
        p = parse_product(DETAIL.replace("1.5kg", "4x50g"), URL)
        self.assertEqual((p.vessel_size, p.vessel_unit, p.bundle_size), ("200", "g", "3"))


class LactalisDiscoveryTests(IsolatedAsyncioTestCase):
    async def run_adapter(self, xml, detail=DETAIL, limit=0):
        config = get_supplier_config("lactalis")
        config.scrape_settings = {"max_products": limit}
        def serve(request):
            body = ("User-agent: *\nAllow: /" if request.url.path == "/robots.txt"
                    else xml if request.url.path.endswith(".xml") else detail)
            return httpx.Response(200, text=body)
        client = httpx.AsyncClient(transport=httpx.MockTransport(serve))
        with patch("adapters.lactalis.scraper.httpx.AsyncClient", return_value=client):
            return await LactalisAdapter(config, FIXTURES).scrape()

    async def test_empty_discovery_is_reported(self):
        result = await self.run_adapter("<urlset/>")
        self.assertEqual(result.failures[0]["stage"], "discovery")
        self.assertIn("no product URLs", result.failures[0]["reason"])

    async def test_every_page_of_a_new_collision_is_reported(self):
        result = await self.run_adapter(XML)
        self.assertEqual(result.products, [])
        self.assertEqual(result.covered_product_url_count, 2)
        self.assertEqual({d["url"] for d in result.listing_diagnostics if d.get("sku") == "176223"},
                         set(product_urls(XML, BASE)))

    async def test_known_collision_in_limited_run(self):
        result = await self.run_adapter(XML, DETAIL.replace("176223", "586462"), limit=1)
        self.assertEqual(result.products, [])
        self.assertEqual(result.listing_diagnostics[-1]["reason"], "ambiguous_article_code")


class LactalisEnrichmentTests(TestCase):
    def setUp(self):
        self.p = parse_product(DETAIL.replace("176223", "123456"), URL)
        self.config = get_supplier_config("lactalis")
        self.remote = {"id": "0123456", "status": "ACTIVE", "name": self.p.item_name[:64],
                       "price": 123, "vessel": {"size": 1500, "unit": "g"},
                       "custom_properties": {"brand": "existing"}, "image": {"url": "existing"}}
        self.rows = build_csv_rows([self.p], "lactalis")

    def sync(self, remote, *, rows=False, dry=False, overrides=None, limit=None):
        with patch("ybm.require_token", return_value="test"), patch("ybm.YbmSyncClient") as factory:
            client = factory.return_value
            client.list_products.return_value = remote
            if rows:
                summary, _, _ = sync_rows_to_ybm(self.config, overrides or self.rows, dry_run=dry, limit_products=limit)
            else:
                summary, _, _ = sync_to_ybm(self.config, [self.p], dry_run=dry, limit_products=limit)
            client.create_product.assert_not_called()
            client.create_category.assert_not_called()
            client.update_category.assert_not_called()
            return summary, client.patch_product

    def test_both_entry_points_preserve_existing_fields_and_use_remote_id(self):
        for rows in (False, True):
            with self.subTest(rows=rows):
                summary, patch_product = self.sync([self.remote], rows=rows)
                self.assertEqual(summary.updated_products, 1)
                identifier, changes = patch_product.call_args.args
                self.assertEqual(identifier, "0123456")
                self.assertEqual(set(changes), {"custom_properties", "bundles"})
                self.assertEqual(changes["custom_properties"]["brand"], "existing")
                self.assertEqual(changes["bundles"], [{"type": "CT", "size": 3, "id": "0123456__bundle"}])
                updated = dict(self.remote, **changes)
                self.assertEqual(self.sync([updated], rows=rows)[0].unchanged_products, 1)

    def test_dry_run_and_ambiguities_never_write(self):
        summary, patch_product = self.sync([self.remote], dry=True)
        self.assertEqual(summary.updated_products, 1)
        patch_product.assert_not_called()
        for candidates in ([], [self.remote, dict(self.remote, id="123456-2")],
                           [dict(self.remote, vessel={"unit": "kg", "size": 3})],
                           [dict(self.remote, bundles=[{"size": 12, "type": "CT"}])],
                           [dict(self.remote, name="Other cheese")], [dict(self.remote, status="INACTIVE")]):
            with self.subTest(candidates=candidates):
                summary, patch_product = self.sync(candidates, rows=True)
                self.assertEqual(len(summary.review_products), 1)
                self.assertTrue(summary.inactivation_skipped)
                patch_product.assert_not_called()

    def test_limit_cannot_mask_a_second_source_code(self):
        other = dict(self.rows[0], **{"Item ID": "0123456"})
        summary, patch_product = self.sync([self.remote], rows=True, overrides=[other, *self.rows], limit=1)
        self.assertEqual(summary.review_products[0]["reason"], "ambiguous_article_code")
        patch_product.assert_not_called()

    def test_reviewed_target_wins_over_aliases_in_both_sync_paths(self):
        self.p = parse_product(DETAIL, URL)
        self.rows = build_csv_rows([self.p], "lactalis")
        remote = dict(self.remote, id="176223", name="Galbani Professionale Mozzarella di Bufala Campana DOP 12x125g,…",
                      bundles=[{"size": 3, "type": "CT"}])
        alias = dict(remote, id="0176223")
        for rows in (False, True):
            summary, patch_product = self.sync([alias, remote], rows=rows)
            self.assertEqual(summary.updated_products, 1)
            self.assertEqual(patch_product.call_args.args[0], "176223")
        for candidates in ([alias], [dict(remote, status="INACTIVE")], [dict(remote, bundles=[])],
                           [dict(remote, name="Galbani Professionale Mozzarella…")]):
            summary, patch_product = self.sync(candidates)
            self.assertEqual(len(summary.review_products), 1)
            patch_product.assert_not_called()
        # A change beyond the Connect title limit must invalidate the review.
        self.p.item_name = self.p.item_name.replace("Eimer", "Beutel")
        summary, patch_product = self.sync([remote])
        self.assertEqual(summary.review_products[0]["reason"], "different_product_name")
        patch_product.assert_not_called()

    def test_reviewed_pack_cannot_change_on_both_sides(self):
        row = dict(self.rows[0], **{"Item ID": "15199", "Item name": "Galbani Prosciutto Crudo Campagnolo 6kg",
                                   "Vessel size": "6", "Vessel unit": "kg", "Bundle size": "2", "Bundle type": "CT"})
        remote = dict(self.remote, id="15199", name=row["Item name"], vessel={"size": 6, "unit": "kg"},
                      bundles=[{"size": 2, "type": "CT"}])
        alias = dict(remote, id="15199-2")
        summary, _ = self.sync([remote, alias], rows=True, overrides=[row], dry=True)
        self.assertEqual(summary.updated_products, 1)
        for changed_row, changed_remote in (
            (dict(row, **{"Vessel size": "7"}), dict(remote, vessel={"size": 7, "unit": "kg"})),
            (dict(row, **{"Bundle size": "3"}), dict(remote, bundles=[{"size": 3, "type": "CT"}])),
        ):
            summary, patch_product = self.sync([changed_remote, alias], rows=True, overrides=[changed_row])
            self.assertEqual(len(summary.review_products), 1)
            patch_product.assert_not_called()

    def test_pending_seven_remain_open_even_if_connect_changes(self):
        for sku in ("036364", "121094", "167231", "175979", "176263", "243012", "246263"):
            row = dict(self.rows[0], **{"Item ID": sku})
            summary, patch_product = self.sync([dict(self.remote, id=sku)], rows=True, overrides=[row])
            self.assertEqual(summary.review_products[0]["reason"], "pending_manual_review")
            patch_product.assert_not_called()
