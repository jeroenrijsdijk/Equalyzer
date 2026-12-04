"""A stand-in for PDOK's BGT items endpoint, serving the test fixture.

Kept free of QGIS imports so both the pure tests and the plugin tests can use it.
"""

import json
import os
from urllib.parse import parse_qs, urlparse

from shapely.geometry import box, shape

DATA = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data",
                    "bgt_parkeervlakken.json")


def fixture():
    with open(DATA, encoding="utf-8") as f:
        return json.load(f)["features"]


def role(name):
    return next(f for f in fixture() if f["test_role"] == name)


class FakePdok:
    """Answers items requests from the fixture, like PDOK: whole features that
    intersect the bbox, `limit` per page, with a next link."""

    def __init__(self, error, features=None, heavy_above=None, limit=None):
        self.error = error                  # the BgtError class to raise
        self.features = fixture() if features is None else features
        self.heavy_above = heavy_above      # tiles wider than this are "too heavy"
        self.limit = limit
        self.urls = []

    def __call__(self, url):
        self.urls.append(url)
        query = parse_qs(urlparse(url).query)
        x0, y0, x1, y1 = (float(v) for v in query["bbox"][0].split(","))
        if self.heavy_above is not None and x1 - x0 > self.heavy_above:
            raise self.error("PDOK: Simplify your request and try again", heavy=True)
        tile = box(x0, y0, x1, y1)
        hits = [f for f in self.features if shape(f["geometry"]).intersects(tile)]
        start = int(query.get("offset", ["0"])[0])
        limit = self.limit or int(query["limit"][0])
        page = hits[start:start + limit]
        links = []
        if start + limit < len(hits):
            links.append({"rel": "next", "href": url.split("&offset=")[0] + f"&offset={start + limit}"})
        return json.dumps({"type": "FeatureCollection", "features": page, "links": links})


def extent_of(features, margin=5.0):
    bounds = [shape(f["geometry"]).bounds for f in features]
    return (min(b[0] for b in bounds) - margin, min(b[1] for b in bounds) - margin,
            max(b[2] for b in bounds) + margin, max(b[3] for b in bounds) + margin)
