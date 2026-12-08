import json
import unittest

import httpx

from adapters.fredys.apply import fill_product


class FredysApplyTests(unittest.TestCase):
    def test_readback_keeps_packaging_and_skips_existing_values_on_retry(self):
        item = {"id": "4206", "status": "ACTIVE", "name": "Holzofen Gastro Sauerteigbrot",
                "vessel": {"size": 410, "unit": "g"}, "bundles": [{"type": "PK", "size": 16}],
                "custom_properties": {"brand": "Fredy's"}}
        entry = {"name": item["name"], "vessel.size": "410", "vessel.unit": "g",
                 "bundles[].type": "PK", "bundles[].size": "16"}
        requests = []

        def respond(request):
            if request.method == "PATCH":
                payload = json.loads(request.content)
                self.assertEqual(set(payload), {"custom_properties"})
                self.assertEqual(payload["custom_properties"]["brand"], "Fredy's")
                requests.append(payload)
                item["custom_properties"] = payload["custom_properties"].copy()
                item["custom_properties"].pop("nutrition_facts", None)
            return httpx.Response(200, json=item)

        values = {"ingredients": "Weizenmehl", "allergens": ["A"], "nutrition_facts": "Pro 100g"}
        with httpx.Client(base_url="https://example.test", transport=httpx.MockTransport(respond)) as client:
            changed, supported = fill_product(client, "4206", entry, values, True)
            self.assertEqual(changed, {"ingredients": "Weizenmehl", "allergens": ["A"]})
            self.assertFalse(supported)
            changed, _ = fill_product(client, "4206", entry, values, supported)
            self.assertEqual(changed, {})
            item["bundles"][0]["size"] = 10
            with self.assertRaisesRegex(ValueError, "packaging changed"):
                fill_product(client, "4206", entry, values, True)
        self.assertEqual(len(requests), 1)
