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
