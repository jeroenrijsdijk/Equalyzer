"""
Fetching parking areas from the Dutch BGT, for the Netherlands only.

The BGT (Basisregistratie Grootschalige Topografie) draws every parking strip
as a road part (wegdeel) with function "parkeervlak". PDOK serves it as an
OGC API Features service, free and without a key:

    https://api.pdok.nl/kadaster/bgt/ogc/v1/collections/wegdeel/items

What this module takes care of:

- Tiles. The map view is asked for in tiles of about 400 x 400 m, which PDOK
  answers within a second. When PDOK still says a request is too heavy, that
  tile is asked for again in four quarters.
- Pages. A tile with more than 1000 areas comes in pages; the next one is
  followed until there are none left.
- History. Without a date filter PDOK also returns ended versions of an area
  (eind_registratie filled in), lying on top of the current one. The request
  asks for the state of today (datetime=...), and anything ended that still
  comes back is dropped here as well.
- Duplicates. An area on a tile border comes back with both tiles; its
  lokaal_id keeps one.

Everything is asked for and delivered in RD New (EPSG:28992), the BGT's own
coordinates, so nothing is transformed on the way. The HTTP call itself is
passed in as `get`, so the logic here can be tested without QGIS or a network.
"""

import json
import math
from datetime import datetime, timezone
from urllib.parse import urlencode

ITEMS_URL = "https://api.pdok.nl/kadaster/bgt/ogc/v1/collections/wegdeel/items"
RD_URI = "http://www.opengis.net/def/crs/EPSG/0/28992"
PARKING_FUNCTION = "parkeervlak"

# Roughly the area of use of RD New; outside it there is no BGT.
RD_BOUNDS = (-7000.0, 289000.0, 300000.0, 629000.0)

TILE_SIZE = 400.0          # metres
MIN_TILE_SIZE = 50.0       # smaller tiles than this are not tried
MAX_AREA_KM2 = 6.5         # at most about 2.5 x 2.5 km at once; zoom in for more
PAGE_LIMIT = 1000          # the most PDOK hands out per page
MAX_PAGES = 50             # per tile, a guard against a link that loops

SIMPLIFY_TOLERANCE = 0.01  # metres; drops points that lie on a straight line


class BgtError(Exception):
    """A request that failed. `heavy` is True when a smaller one may succeed."""

    def __init__(self, message, heavy=False):
        super().__init__(message)
        self.heavy = heavy


class Cancelled(Exception):
    """The user stopped the download."""


def clip_to_rd(extent):
    """`extent` (xmin, ymin, xmax, ymax) in RD clipped to the BGT's area, or None."""
    xmin, ymin, xmax, ymax = extent
    bx0, by0, bx1, by1 = RD_BOUNDS
    clipped = (max(xmin, bx0), max(ymin, by0), min(xmax, bx1), min(ymax, by1))
    if clipped[0] >= clipped[2] or clipped[1] >= clipped[3]:
        return None
    return clipped


def tiles(extent, size=TILE_SIZE):
    """Equal tiles of at most `size` metres covering `extent`."""
    xmin, ymin, xmax, ymax = extent
    columns = max(1, int(math.ceil((xmax - xmin) / size - 1e-9)))
    rows = max(1, int(math.ceil((ymax - ymin) / size - 1e-9)))
    width, height = (xmax - xmin) / columns, (ymax - ymin) / rows
    return [(xmin + c * width, ymin + r * height,
             xmin + (c + 1) * width, ymin + (r + 1) * height)
            for r in range(rows) for c in range(columns)]


def quarters(tile):
    xmin, ymin, xmax, ymax = tile
    xmid, ymid = (xmin + xmax) / 2.0, (ymin + ymax) / 2.0
    return [(xmin, ymin, xmid, ymid), (xmid, ymin, xmax, ymid),
            (xmin, ymid, xmid, ymax), (xmid, ymid, xmax, ymax)]


def now_utc():
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def items_url(tile, when=None, limit=PAGE_LIMIT, function=PARKING_FUNCTION):
    """The request for one tile: its parking areas as they are at `when`, in RD."""
    query = urlencode([
        ("f", "json"),
        ("functie", function),
        ("limit", int(limit)),
        ("bbox", ",".join(f"{v:.2f}" for v in tile)),
        ("bbox-crs", RD_URI),
        ("crs", RD_URI),
        ("datetime", when or now_utc()),
    ], safe=",:/")
    return f"{ITEMS_URL}?{query}"


def parse_page(text):
    """(features, url of the next page or None) from one GeoJSON page."""
    try:
        data = json.loads(text)
    except ValueError:
        raise BgtError(f"PDOK sent something that is not JSON: {text[:120]!r}")
    if not isinstance(data, dict) or data.get("type") != "FeatureCollection":
        detail = data.get("detail") or data.get("title") if isinstance(data, dict) else None
        detail = detail or str(text)[:200]
        raise BgtError(f"PDOK: {detail}", heavy="simplify" in str(detail).lower())
    next_url = None
    for link in data.get("links") or []:
        if link.get("rel") == "next" and link.get("href"):
            next_url = link["href"]
            break
    return data.get("features") or [], next_url


def is_current(feature):
    """True for the version in force now; ended versions are history."""
    return not (feature.get("properties") or {}).get("eind_registratie")


def feature_key(feature):
    properties = feature.get("properties") or {}
    return properties.get("lokaal_id") or feature.get("id")


def fetch_tile(tile, get, when=None):
    """Every feature PDOK has for one tile, following the pages."""
    url, pages, features = items_url(tile, when), 0, []
    while url:
        pages += 1
        if pages > MAX_PAGES:
            raise BgtError("PDOK keeps sending more pages; zoom in and try again.")
        page, url = parse_page(get(url))
        features.extend(page)
    return features


def fetch(extent, get, progress=None, tile_size=TILE_SIZE):
    """Current parking areas intersecting `extent`, an RD rectangle.

    get(url) -> response text; raises BgtError (heavy=True when the request
    was too big for PDOK) or any other exception on failure.
    progress(done, total) is called after each tile; returning False stops.

    Returns (features, stats). Each feature is a GeoJSON dict in RD.
    stats: tiles, split (tiles asked for again in quarters), ended
    (old versions left out).
    """
    if _km2(extent) > MAX_AREA_KM2:
        raise BgtError(
            f"The map view is about {_km2(extent):.0f} km2; fetch at most "
            f"{MAX_AREA_KM2:.1f} km2 at a time. Zoom in."
        )
    queue = tiles(extent, tile_size)
    total, done, split = len(queue), 0, 0
    found, ended = {}, set()
    when = now_utc()
    while queue:
        tile = queue.pop(0)
        try:
            page = fetch_tile(tile, get, when)
        except BgtError as e:
            if e.heavy and min(tile[2] - tile[0], tile[3] - tile[1]) / 2.0 >= MIN_TILE_SIZE:
                queue[0:0] = quarters(tile)
                total += 3
                split += 1
                continue
            raise
        for feature in page:
            key = feature_key(feature)
            if not is_current(feature):
                ended.add(key)
                continue
            found[key] = feature
        done += 1
        if progress is not None and progress(done, total) is False:
            raise Cancelled()
    ended -= set(found)            # an ended version of an area still in force is no news
    return list(found.values()), {"tiles": done, "split": split, "ended": len(ended)}


def _km2(extent):
    return (extent[2] - extent[0]) * (extent[3] - extent[1]) / 1e6


# ---------------------------------------------------------------------------
# The parts that need QGIS
# ---------------------------------------------------------------------------

from qgis.core import QgsGeometry, QgsPointXY  # noqa: E402


def geometry_of(feature, tolerance=SIMPLIFY_TOLERANCE):
    """QgsGeometry of a GeoJSON (multi)polygon, without redundant points.

    BGT outlines carry a point wherever a neighbouring object meets them:
    a plain strip easily has a hundred, nearly all on straight lines.
    Dropping those within `tolerance` leaves the shape as it is.
    Returns None for anything that is not a polygon.
    """
    data = feature.get("geometry") or {}
    kind, coordinates = data.get("type"), data.get("coordinates")
    if not coordinates:
        return None

    def ring(points):
        return [QgsPointXY(float(p[0]), float(p[1])) for p in points]

    if kind == "Polygon":
        geom = QgsGeometry.fromPolygonXY([ring(r) for r in coordinates])
    elif kind == "MultiPolygon":
        geom = QgsGeometry.fromMultiPolygonXY([[ring(r) for r in poly] for poly in coordinates])
    else:
        return None
    if tolerance:
        try:
            simpler = geom.simplify(tolerance)
            if simpler is not None and not simpler.isEmpty():
                geom = simpler
        except Exception:
            pass
    return geom


def _enum(owner, scope, name):
    """owner.scope.name, or owner.name on bindings without scoped enums."""
    holder = getattr(owner, scope, None)
    value = getattr(holder, name, None) if holder is not None else None
    return value if value is not None else getattr(owner, name, None)


def qgis_get(url):
    """GET through QGIS's own network stack, so its proxy settings apply."""
    from qgis.core import QgsBlockingNetworkRequest
    from qgis.PyQt.QtCore import QUrl
    from qgis.PyQt.QtNetwork import QNetworkRequest

    request = QNetworkRequest(QUrl(url))
    blocking = QgsBlockingNetworkRequest()
    code = blocking.get(request, True)
    reply = blocking.reply()
    try:
        body = bytes(reply.content().data()).decode("utf-8", "replace")
    except Exception:
        body = ""
    if code == _enum(QgsBlockingNetworkRequest, "ErrorCode", "NoError"):
        return body

    status = None
    try:
        status = reply.attribute(_enum(QNetworkRequest, "Attribute", "HttpStatusCodeAttribute"))
        status = int(status) if status is not None else None
    except Exception:
        status = None
    timed_out = code == _enum(QgsBlockingNetworkRequest, "ErrorCode", "TimeoutError")
    heavy = timed_out or status in (500, 502, 503, 504) or "simplify" in body.lower()
    message = blocking.errorMessage() or (body[:200] if body else "no answer")
    raise BgtError(f"PDOK did not answer: {message}", heavy=heavy)
