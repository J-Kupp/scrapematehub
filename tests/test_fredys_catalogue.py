import csv
import io
import json
import unittest

import httpx

from adapters.fredys.catalogue import create_if_missing, creation_payload
from adapters.fredys.comparison import compare_reference, make_reference
from models import NormalizedProduct


class FullCatalogueTests(unittest.TestCase):
    def test_missing_unordered_article_is_only_created_in_full_mode(self):
        header = "id,name,status,vessel.size,vessel.unit,bundles[].type,bundles[].size,ingredients,allergens,nutrition_facts"
        data = header + "\n5555,Existing,ACTIVE,70,g,CT,50,,,\n"
        product = NormalizedProduct(sku="4209", product_name="TK Gugelhöpfli Mohn", item_name="TK Gugelhöpfli Mohn",
                                    product_url="https://fredys.ch/4209", canonical_url="https://fredys.ch/4209",
                                    category_path="Süsses", vessel_size="70", vessel_unit="g",
                                    bundle_size="50", bundle_type="CT", ingredients="Mohn")
        full = make_reference(None, csv.DictReader(io.StringIO(data)), "now")
        result = compare_reference([product], full)
        self.assertEqual(result["checked"], 1)
        self.assertEqual(result["create_articles"], ["4209"])
        subset = make_reference({"5555"}, csv.DictReader(io.StringIO(data)), "now")
        self.assertNotIn("create_articles", compare_reference([product], subset))
        payload = creation_payload(product, [{"id": "cat", "name": "Süsses zur Pause & to go"}])
        rows = {}

        def handle(request):
            if request.method == "POST":
                record = json.loads(request.content)
                self.assertNotIn(record["id"], rows)
                rows[record["id"]] = record
                return httpx.Response(200, json=record)
            if request.method != "GET":
                self.fail("Unexpected update")
            return httpx.Response(200, json=rows["4209"]) if rows else httpx.Response(404)

        with httpx.Client(base_url="https://example.test/api/", transport=httpx.MockTransport(handle)) as client:
            self.assertTrue(create_if_missing(client, payload))
            self.assertFalse(create_if_missing(client, payload))
            self.assertEqual(rows["4209"]["bundles"], [{"type": "CT", "size": 50}])
            self.assertNotIn("price", rows["4209"])
