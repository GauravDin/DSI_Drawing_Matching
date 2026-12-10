import os
from pathlib import Path
from tempfile import TemporaryDirectory
import time
import unittest

from fastapi.testclient import TestClient
import pymupdf

from api import create_app
from pdf_evidence import index_pdf, parse_dimension
from decimal import Decimal
from recipe import Dimension, node_key, read_dsi, route_dimensions


ROOT = Path(__file__).parent
DSI = b"""! Harness name information
CUSTOMER:::::PART42:03:
% Harness branch configuration
J 10_M::x0y0z0:P 42 F::x120y0z0:555::
% Harness main node components
J 10_M::::CONNECTOR:
P 42 F::::CONNECTOR:
"""


def synthetic_drawing(duplicate=False):
    with pymupdf.open() as doc:
        page = doc.new_page(width=240, height=180)
        page.insert_text((15, 24), "PART42/03")
        page.insert_text((15, 40), "ALL DIMENSIONS IN MM", fontsize=7)
        for name, x in (("J 10_M", 30), ("P 42 F", 150)):
            page.insert_text((x - 10, 72), name, fontsize=7)
            page.draw_line((x, 76), (x, 100))
            page.draw_rect((x - 4, 96, x + 4, 104))
            page.draw_line((x, 100), (x, 125))
        page.draw_line((30, 100), (150, 100))
        page.draw_line((30, 125), (150, 125))
        page.insert_text((81, 123), "120 mm", fontsize=8)
        if duplicate:
            page.insert_text((170, 152), "J 10_M", fontsize=7)
        return doc.tobytes()


def open_recipe(client, dsi, drawing):
    response = client.post("/api/recipes", files={"dsi": ("harness.dsi", dsi), "drawing": ("drawing.pdf", drawing)})
    assert response.status_code == 202, response.text
    result = response.json()
    url = "/api/recipes/" + result["id"]
    deadline = time.monotonic() + 65
    while result["state"] == "processing" and time.monotonic() < deadline:
        time.sleep(.1)
        result = client.get(url).json()
    assert result["state"] == "ready", result
    return url, result


class RecipeTests(unittest.TestCase):
    def test_cover_and_conflicting_dimensions(self):
        dimensions = {key: Dimension(key, Decimal(value), value, (0, 0), "PDF text")
                      for key, value in (("a", "40"), ("b", "60"), ("c", "100"), ("d", "101"))}
        nodes = ("A", "J", "B")
        spans = {("A", "J"): ["a"], ("J", "B"): ["b"], ("A", "B"): ["c"]}
        self.assertEqual(route_dimensions(nodes, spans, dimensions, {})[:3], (Decimal(100), "Verified", ("c",)))
        spans["A", "B"].append("d")
        self.assertEqual(route_dimensions(nodes, spans, dimensions, {})[:2], (None, "Conflicting dimensions"))
        self.assertEqual(route_dimensions(nodes, {("A", "J"): ["a"]}, dimensions, {})[-1], (("J", "B"),))

    def test_nominal_and_suffixes(self):
        self.assertEqual(node_key("C 35_1 F"), "C35_1F")
        self.assertEqual(parse_dimension("12 cm ±0.1")["value_mm"], "120")
        self.assertEqual(parse_dimension("155 +2/-1", "mm")["tolerance"], "+2/-1")
        self.assertIsNone(parse_dimension("10")["value_mm"])
        self.assertIsNone(parse_dimension("10-20-30"))
        with self.assertRaisesRegex(ValueError, "line 2"):
            read_dsi(b"! Harness name information\nINVALID")

    def test_automatic_structure_and_duplicate_label(self):
        with TemporaryDirectory() as state, TestClient(create_app(state, ocr=False)) as client:
            _, result = open_recipe(client, DSI, synthetic_drawing())
            self.assertEqual(result["pairs"][0]["length"], "120")
            self.assertEqual(result["pairs"][0]["spans"][0]["verified_by"], "Automatic")
            self.assertTrue(all(c["placement"]["verified_by"] == "Automatic" for c in result["connectors"]))
            _, duplicate = open_recipe(client, DSI, synthetic_drawing(duplicate=True))
            self.assertIsNone(duplicate["connectors"][0]["placement"])
            self.assertIsNone(duplicate["pairs"][0]["length"])

    def test_local_variant_review(self):
        with pymupdf.open(stream=synthetic_drawing(duplicate=True), filetype="pdf") as doc:
            page = doc[0]
            page.insert_text((145, 25), "PART99/03", fontsize=9)
            page.insert_text((20, 60), "PART4", fontsize=7)
            page.insert_text((170, 140), "PART9", fontsize=7)
            drawing = doc.tobytes()
        with TemporaryDirectory() as state, TestClient(create_app(state, ocr=False)) as client:
            url, result = open_recipe(client, DSI, drawing)
            connector = result["connectors"][0]
            first, second = [result["evidence"][key] for key in connector["candidates"]]
            self.assertEqual((first["variant"], second["variant"]), ("applicable", "other"))
            review = {"action": "connector", "connector": connector["key"], "confirmed": True,
                      "endpoint": [.125, .555]}
            refused = client.patch(url + "/review", json={**review, "candidate": second["id"]})
            self.assertEqual(refused.status_code, 422)
            accepted = client.patch(url + "/review", json={**review, "candidate": first["id"]})
            self.assertEqual(accepted.status_code, 200)
            placement = client.get(url).json()["connectors"][0]["placement"]
            self.assertEqual(placement["endpoint"], review["endpoint"])
            self.assertEqual(placement["verified_by"], "Reviewer")

    def test_supplied_pdf_from_fresh_review(self):
        dsi = (ROOT / "XZ500503.00_New.dsi").read_bytes()
        drawing = (ROOT / "FA drawing.pdf").read_bytes()
        # Ground truth from the original PDF, independently of the former DWG
        # handle mappings. Points refer to the rotated inspection crop.
        def point(x, y):
            return ((2198 - y) / 3.5 / 841.92004, (815 + x) / 3.5 / 1190.52002)

        def box(a, b, c, d):
            x1, y1 = point(a, b)
            x2, y2 = point(c, d)
            return [min(x1, x2), min(y1, y2), max(x1, x2), max(y1, y2)]

        with TemporaryDirectory() as state, TestClient(create_app(state, ocr=False)) as client:
            url, recipe = open_recipe(client, dsi, drawing)
            self.assertEqual(recipe["harness"], {"part": "XZ500503", "revision": "00",
                                                 "customer": "1801AZ103220N-04", "branches": 160})
            self.assertTrue(recipe["identity"]["found"])
            self.assertTrue(recipe["identity"]["multiple"])
            self.assertEqual((len(recipe["connectors"]), len(recipe["pairs"])), (29, 406))
            self.assertEqual(len({pair["id"] for pair in recipe["pairs"]}), 406)
            self.assertTrue(any("160HP" in pair["conditions"] for pair in recipe["pairs"]))
            self.assertEqual(client.get(url + "/drawing").content, drawing)
            self.assertFalse(any(pair["length"] for pair in recipe["pairs"]))

            def review(action, text, bounds, **fields):
                response = client.patch(url + "/review", json={"action": action, "text": text, "page": 1,
                                                               "box": box(*bounds), "confirmed": True, **fields})
                self.assertEqual(response.status_code, 200, response.text)
                return response.json()

            for key, label, bounds in [
                ("C269", "C 269", (632, 38, 675, 79)),
                ("C353", "C 353", (129, 216, 179, 237)),
                ("C845", "C 845", (15, 9, 63, 34)),
            ]:
                review("connector", label, bounds, connector=key)
            junction, right = "SEGMENTEXTREMITY.9", "N37227"
            first = review("dimension", "70", (330, 230, 356, 245), start="C353", end=junction, unit="mm",
                           trace=[point(279, 230), point(441, 215)])
            self.assertGreater(len(first["changed"]), 1)
            review("dimension", "155", (157, 107, 185, 125), start=junction, end="C845", unit="mm",
                   trace=[point(441, 215), point(114, 66)])
            review("dimension", "133", (573, 230, 601, 245), start=junction, end=right, unit="mm",
                   trace=[point(441, 215), point(745, 216)])
            final = review("dimension", "77", (656, 159, 678, 182), start="C269", end=right, unit="mm",
                           trace=[point(620, 91), point(745, 216)])
            verified = {pair["id"]: pair["length"] for pair in final["pairs"] if pair["length"]}
            self.assertEqual(verified, {"C353~C845": "225", "C269~C353": "280", "C269~C845": "365"})
            self.assertIsNotNone(next(p for p in final["pairs"] if p["id"] == "C269~C353")["spans"][0]["trace"])
            self.assertTrue(all(item["verified_by"] == "Reviewer"
                                for pair in final["pairs"] for item in pair["spans"]))
            _, reopened = open_recipe(client, dsi, drawing)
            self.assertEqual({p["id"]: p["length"] for p in reopened["pairs"] if p["length"]}, verified)
            with TestClient(create_app(state, ocr=False)) as restarted:
                for _ in range(100):
                    result = restarted.get(url).json()
                    if result["state"] == "ready":
                        break
                    time.sleep(.1)
                self.assertEqual({p["id"]: p["length"] for p in result["pairs"] if p["length"]}, verified)
            with pymupdf.open(stream=drawing, filetype="pdf") as altered:
                altered.set_metadata({**altered.metadata, "subject": "Updated drawing"})
                changed_url, changed = open_recipe(client, dsi, altered.tobytes())
            self.assertNotEqual(changed_url, url)
            self.assertFalse(any(p["length"] for p in changed["pairs"]))

    @unittest.skipUnless(os.getenv("TEST_PDF_OCR"), "Set TEST_PDF_OCR=1 to verify local Tesseract extraction.")
    def test_supplied_pdf_ocr(self):
        harness = read_dsi((ROOT / "XZ500503.00_New.dsi").read_bytes())
        index = index_pdf((ROOT / "FA drawing.pdf").read_bytes(), harness)
        connectors = [e for e in index.evidence.values() if e["kind"] == "connector"]
        self.assertEqual({e["key"] for e in connectors}, set(harness.connectors) - {"C50"})
        self.assertTrue(any(e["kind"] == "housing" and e["key"] == "C50" and e["text"] == "13101150"
                            for e in index.evidence.values()))
        for key, position in {"C1": (.275, .303), "C2": (.46, .678), "C845": (.737, .206),
                              "C35_1": (.483, .981), "C429M": (.253, .704)}.items():
            matches = [e for e in connectors if e["key"] == key]
            self.assertEqual(len(matches), 1, key)
            x0, y0, x1, y1 = matches[0]["box"]
            self.assertLess(abs((x0 + x1) / 2 - position[0]), .015, key)
            self.assertLess(abs((y0 + y1) / 2 - position[1]), .015, key)
        for key in ("C110", "C12", "C44"):
            matches = [e for e in connectors if e["key"] == key]
            self.assertEqual({e["variant"] for e in matches}, {"other", "applicable"}, key)
            self.assertTrue(all(e["variant_box"] for e in matches), key)
        self.assertFalse(index.anchors)


if __name__ == "__main__":
    unittest.main()
