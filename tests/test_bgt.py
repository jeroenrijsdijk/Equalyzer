"""Tests for bgt.py: tiles, requests, pages, history, and the parking areas
themselves, on a handful of real BGT parkeervlakken from Spijkenisse
(tests/data/bgt_parkeervlakken.json, EPSG:28992, CC0)."""

import json
import unittest
from urllib.parse import parse_qs, urlparse

from shapely.geometry import shape

import fake_qgis

fake_qgis.install()

import bgt  # noqa: E402
from fake_pdok import FakePdok as _FakePdok, extent_of, fixture, role  # noqa: E402
from parking import PARALLEL, PERPENDICULAR, plan_strip, split_rows  # noqa: E402


def FakePdok(**kwargs):
    return _FakePdok(bgt.BgtError, **kwargs)

class Requests(unittest.TestCase):

    def test_tiles_cover_the_extent_exactly(self):
        extent = (81800.0, 428690.0, 82220.0, 429130.0)
        tiles = bgt.tiles(extent, 400)
        self.assertEqual(len(tiles), 4)
        covered = sum((t[2] - t[0]) * (t[3] - t[1]) for t in tiles)
        self.assertAlmostEqual(covered, 420 * 440)
        self.assertTrue(all(t[2] - t[0] <= 400 and t[3] - t[1] <= 400 for t in tiles))

    def test_request_asks_for_current_parking_areas_in_rd(self):
        query = parse_qs(urlparse(bgt.items_url((1, 2, 3, 4), "2026-12-04T00:00:00Z")).query)
        self.assertEqual(query["functie"], ["parkeervlak"])
        self.assertEqual(query["bbox"], ["1.00,2.00,3.00,4.00"])
        self.assertEqual(query["bbox-crs"], [bgt.RD_URI])
        self.assertEqual(query["crs"], [bgt.RD_URI])
        self.assertEqual(query["datetime"], ["2026-12-04T00:00:00Z"])

    def test_outside_the_netherlands_there_is_nothing_to_ask(self):
        self.assertIsNone(bgt.clip_to_rd((400000, 300000, 410000, 310000)))
        self.assertEqual(bgt.clip_to_rd((299000, 400000, 305000, 401000)),
                         (299000, 400000, 300000.0, 401000))

    def test_pdok_complaint_is_a_heavy_error(self):
        text = json.dumps({"title": "Timeout", "detail": "Simplify your request and try again"})
        with self.assertRaises(bgt.BgtError) as caught:
            bgt.parse_page(text)
        self.assertTrue(caught.exception.heavy)


class Fetching(unittest.TestCase):

    def test_only_current_versions_come_back(self):
        features, stats = bgt.fetch(extent_of(fixture()), FakePdok())
        roles = {f["test_role"] for f in features}
        self.assertNotIn("ended_same", roles)
        self.assertNotIn("ended_gone", roles)
        self.assertEqual(len(features), 8)
        # the ended version of an area still in force is not worth mentioning
        self.assertEqual(stats["ended"], 1)

    def test_areas_on_tile_borders_come_back_once(self):
        pdok = FakePdok()
        features, stats = bgt.fetch(extent_of(fixture()), pdok, tile_size=60)
        self.assertGreater(stats["tiles"], 20)
        ids = [f["properties"]["lokaal_id"] for f in features]
        self.assertEqual(len(ids), len(set(ids)))
        self.assertEqual(len(ids), 8)

    def test_pages_are_followed(self):
        pdok = FakePdok(limit=3)
        features, _ = bgt.fetch(extent_of(fixture()), pdok, tile_size=5000)
        self.assertEqual(len(features), 8)
        self.assertEqual(len(pdok.urls), 4)          # 10 features, 3 per page

    def test_too_heavy_tiles_are_asked_for_in_quarters(self):
        pdok = FakePdok(heavy_above=150)
        features, stats = bgt.fetch(extent_of(fixture()), pdok)
        self.assertEqual(len(features), 8)
        self.assertGreater(stats["split"], 0)

    def test_other_errors_stop_at_once(self):
        def offline(url):
            raise bgt.BgtError("no network")
        with self.assertRaises(bgt.BgtError):
            bgt.fetch(extent_of(fixture()), offline)

    def test_stop_from_the_progress_dialog(self):
        with self.assertRaises(bgt.Cancelled):
            bgt.fetch(extent_of(fixture()), FakePdok(), progress=lambda done, total: False)

    def test_a_city_at_once_is_refused(self):
        with self.assertRaises(bgt.BgtError) as caught:
            bgt.fetch((80000, 420000, 90000, 430000), FakePdok())
        self.assertIn("Zoom in", str(caught.exception))


class RealShapes(unittest.TestCase):
    """What the bay logic makes of real BGT outlines."""

    def geom(self, name):
        return bgt.geometry_of(role(name))

    def test_points_on_straight_lines_are_dropped(self):
        feature = role("big")
        before = len(feature["geometry"]["coordinates"][0])
        geom = self.geom("big")
        self.assertGreater(before, 300)
        self.assertLess(len(geom.g.exterior.coords), 30)
        self.assertAlmostEqual(geom.area(), shape(feature["geometry"]).area, delta=0.5)

    def test_long_perpendicular_strip(self):
        plan = plan_strip(self.geom("big")).plan
        self.assertEqual((plan.orientation, plan.count), (PERPENDICULAR, 31))

    def test_narrow_kerb_strips_get_parallel_bays(self):
        for name in ("narrow1", "narrow2", "parallel"):
            plan = plan_strip(self.geom(name)).plan
            self.assertEqual(plan.orientation, PARALLEL, name)
            self.assertGreaterEqual(plan.actual, 4.80, name)

    def test_blocks_of_ten_metres_are_two_rows(self):
        for name in ("double1", "double2"):
            geom = self.geom(name)
            strip_plan = plan_strip(geom)
            self.assertEqual((strip_plan.plan.rows, strip_plan.plan.count), (2, 8), name)
            for half in split_rows(geom, strip_plan.shape):
                row = plan_strip(half).plan
                self.assertEqual((row.orientation, row.count), (PERPENDICULAR, 4), name)

    def test_ragged_area_is_left_to_the_user(self):
        plan = plan_strip(self.geom("irregular")).plan
        self.assertFalse(plan.ok)
        self.assertIn("not a plain double row", plan.warnings[0])


if __name__ == "__main__":
    unittest.main()
