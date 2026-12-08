from copy import deepcopy
from dataclasses import replace
import unittest
from pathlib import Path

from adapters.fredys.comparison import compare_reference
from adapters.fredys.transform import listing_links, parse_product

FIXTURES = Path(__file__).resolve().parents[1] / "adapters/fredys/fixtures"
URL = "https://fredys.ch/de/bestellung/sortiment/snacks"


class FredysTests(unittest.TestCase):
    def test_discovery_and_supplier_fields(self):
        cats, links = listing_links((FIXTURES / "category.html").read_text(), URL)
        self.assertIn(URL, cats)
        self.assertEqual(len(links), 1)
        html = (FIXTURES / "detail.html").read_text()
        product = parse_product(html, next(iter(links)), "Snacks")
        self.assertEqual((product.sku, product.vessel_size, product.vessel_unit, product.bundle_size),
                         ("5527", "27", "g", "200"))
        self.assertEqual(product.ingredients, "Weizenmehl (CH), Wasser")
        self.assertEqual(product.allergens, "glutenhaltiges Getreide")
        self.assertIn("Pro 100 g", product.nutritional_values)
        product = parse_product(html.replace("1250 KJ / 299 KCAL", "0 KJ / 0 KCAL"), URL, "Snacks")
        self.assertFalse(product.nutritional_values)

    def test_reference_matches_positive_weight_and_explicit_empty_fields_only(self):
        product = parse_product((FIXTURES / "detail.html").read_text(), URL, "Snacks")
        entry = {"status": "ACTIVE", "name": "Brioche Burger Bun Deluxe Mini",
                 "vessel.size": "0.027", "vessel.unit": "kg", "bundles[].size": "200",
                 "bundles[].type": "PK", "empty_fields": ["ingredients", "nutrition_facts"]}
        ref = {"as_of": "2026-12-08", "articles": {"5527": [entry], "9999": []}}
        result = compare_reference([product], ref)
        self.assertEqual(result["proposals"], {"5527": ["ingredients", "nutrition_facts"]})
        self.assertEqual(result["review"], [{"sku": "9999", "reason": "Website ohne Treffer, Connect ohne Treffer"}])
        for field, value in (("vessel_size", "0"), ("bundle_size", "2"), ("item_name", "Other")):
            with self.subTest(field=field):
                old = getattr(product, field)
                setattr(product, field, value)
                self.assertEqual(compare_reference([product], ref)["matched"], 0)
                setattr(product, field, old)

    def test_reviewed_enrichment_preserves_raw_packaging_and_respects_existing_fields(self):
        product = replace(parse_product((FIXTURES / "detail.html").read_text(), URL, "Brote"),
                          sku="4206", item_name="HB Holzofen Gastro Sauerteigbrot",
                          vessel_size="600", vessel_unit="g", bundle_size="10")
        entry = {"status": "ACTIVE", "name": "Holzofen Gastro Sauerteigbrot",
                 "vessel.size": "410", "vessel.unit": "g", "bundles[].size": "16",
                 "bundles[].type": "PK", "empty_fields": ["ingredients", "nutrition_facts", "bundles[].size"]}
        ref = {"as_of": "2026-12-08", "articles": {"4206": [entry]}}
        before = deepcopy((product, ref))
        result = compare_reference([product], ref)
        self.assertEqual(result["matched"], 1)
        self.assertEqual(result["proposals"], {"4206": ["ingredients", "nutrition_facts"]})
        self.assertEqual((product, ref), before)

        for candidates, entries in (
            ([replace(product, item_name="HB anderes Brot")], [entry]),
            ([replace(product, bundle_size="12")], [entry]),
            ([product], [dict(entry, **{"vessel.size": "390"})]),
            ([product], [dict(entry, **{"bundles[].type": "BX"})]),
            ([product], [dict(entry, status="INACTIVE")]),
            ([product, product], [entry]),
            ([product], [entry, entry]),
        ):
            with self.subTest(candidates=candidates, entries=entries):
                ref["articles"]["4206"] = entries
                result = compare_reference(candidates, ref)
                self.assertEqual(result["matched"], 0)
                self.assertEqual(result["proposals"], {})
                self.assertEqual(len(result["review"]), 1)
