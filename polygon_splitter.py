"""
Equalyzer - split polygons into equal areas, equal parts, or parking bays.

QGIS plugin, runs on QGIS 3.16+ (Qt5) and QGIS 4 (Qt6).

Layout of this file
-------------------
  compatibility layer   QGIS 3 / QGIS 4 differences, all in one place
  helpers               feature picking, metric work frame, output fields
  map tools             LineDrawTool, PointSelectTool
  SplitPreviewDialog    equal-parts and equal-area modes
  BayPlanDialog         parking-bay mode
  _SplitEngine          the splitting itself
  PolygonSplitter       the plugin: toolbar actions, the apply path,
                        squaring the corners of selected polygons and
                        putting fetched BGT parking areas into a layer

The exact equal-parts slicer lives in equal_parts.py, the parking-bay
planning in parking.py and the BGT download in bgt.py; all three have
pure-Python cores that are tested without QGIS (see tests/).

Originally written by Abel Koszeghy (MIT). See metadata.txt for the changelog.
"""

from qgis.PyQt.QtCore import Qt, QVariant, QSettings, QCoreApplication
from qgis.PyQt.QtWidgets import (
    QMessageBox, QDialog, QVBoxLayout,
    QHBoxLayout, QLabel, QPushButton, QDoubleSpinBox, QSpinBox,
    QGroupBox, QFormLayout, QDialogButtonBox, QFrame,
    QComboBox, QProgressDialog, QWidget
)
from qgis.PyQt.QtGui import QIcon, QColor, QKeySequence

# QAction lives in QtWidgets on Qt5 and in QtGui on Qt6.
try:
    from qgis.PyQt.QtWidgets import QAction
except ImportError:
    from qgis.PyQt.QtGui import QAction

try:
    from qgis.PyQt.QtCore import QMetaType
except ImportError:          # pragma: no cover - Qt5 builds without QMetaType
    QMetaType = None
from qgis.core import (
    QgsProject, QgsVectorLayer, QgsGeometry, QgsWkbTypes,
    QgsFeature, QgsUnitTypes, QgsDistanceArea,
    QgsVectorLayerSimpleLabeling, QgsPalLayerSettings,
    QgsTextFormat, QgsRectangle, QgsPointXY, QgsSnappingConfig,
    QgsPoint, QgsTolerance, QgsMapLayer, QgsCoordinateTransform,
    QgsCoordinateReferenceSystem, QgsMessageLog, Qgis,
    QgsVectorFileWriter, QgsField, QgsFeatureRequest, QgsPointLocator,
    QgsVectorLayerUtils
)
from qgis.gui import QgsMapToolEmitPoint, QgsRubberBand, QgsSnapIndicator
try:
    from qgis.gui import QgsGui
except ImportError:          # pragma: no cover - very old QGIS
    QgsGui = None
from qgis.utils import iface

from . import bgt
from .equal_parts import split_into_equal_parts
from .parking import (
    plan_strip, split_rows, fan_cut, axis_angle_degrees,
    DEFAULT_BAY_LENGTH, DEFAULT_BAY_WIDTH,
    DEFAULT_MIN_BAY_LENGTH, DEFAULT_MIN_BAY_WIDTH,
    PARALLEL, PERPENDICULAR,
)
import math
import os
import traceback
import tempfile
import uuid


# ---------------------------------------------------------------------------
# QGIS 3 / QGIS 4 compatibility layer
#
# QGIS 4 runs on Qt6, where PyQt enums are strictly scoped: Qt.red no longer
# exists, only Qt.GlobalColor.red.  The scoped spelling also works on Qt5, so
# everywhere else in this file enums are simply written in their scoped form.
#
# Only the handful of cases that need a real runtime decision live here.  When
# support for QGIS < 3.38 is eventually dropped, this whole block can go.
# ---------------------------------------------------------------------------

QGIS_VERSION_INT = Qgis.QGIS_VERSION_INT


def _resolve_enum(*candidates):
    """Return the first spelling of an enum value that this QGIS provides.

    Each candidate is (owner, holder_name_or_None, member_name).  QGIS 3.30+
    moved many enums into the Qgis namespace and renamed their members
    (QgsUnitTypes.AreaSquareMeters -> Qgis.AreaUnit.SquareMeters), keeping the
    old names as aliases.  Asking instead of assuming keeps one code path.
    """
    for owner, holder_name, member in candidates:
        holder = owner if holder_name is None else getattr(owner, holder_name, None)
        if holder is not None and hasattr(holder, member):
            return getattr(holder, member)
    raise AttributeError(f"No known spelling for {candidates[0]}")


def _area_unit(new_member, legacy_member):
    return _resolve_enum(
        (Qgis, "AreaUnit", new_member),
        (QgsUnitTypes, "AreaUnit", legacy_member),
        (QgsUnitTypes, None, legacy_member),
    )


def _distance_unit(new_member, legacy_member):
    return _resolve_enum(
        (Qgis, "DistanceUnit", new_member),
        (QgsUnitTypes, "DistanceUnit", legacy_member),
        (QgsUnitTypes, None, legacy_member),
    )


AREA_SQUARE_METERS = _area_unit("SquareMeters", "AreaSquareMeters")
AREA_SQUARE_FEET = _area_unit("SquareFeet", "AreaSquareFeet")
AREA_SQUARE_DEGREES = _area_unit("SquareDegrees", "AreaSquareDegrees")
DISTANCE_METERS = _distance_unit("Meters", "DistanceMeters")
DISTANCE_FEET = _distance_unit("Feet", "DistanceFeet")
DISTANCE_DEGREES = _distance_unit("Degrees", "DistanceDegrees")

# Geometry / WKB / layer types: Qgis.* names since 3.30, legacy names before.
WKB_POLYGON = _resolve_enum(
    (Qgis, "WkbType", "Polygon"),
    (QgsWkbTypes, "Type", "Polygon"),
    (QgsWkbTypes, None, "Polygon"),
)
WKB_MULTIPOLYGON = _resolve_enum(
    (Qgis, "WkbType", "MultiPolygon"),
    (QgsWkbTypes, "Type", "MultiPolygon"),
    (QgsWkbTypes, None, "MultiPolygon"),
)
WKB_GEOMETRYCOLLECTION = _resolve_enum(
    (Qgis, "WkbType", "GeometryCollection"),
    (QgsWkbTypes, "Type", "GeometryCollection"),
    (QgsWkbTypes, None, "GeometryCollection"),
)
GEOM_LINE = _resolve_enum(
    (Qgis, "GeometryType", "Line"),
    (QgsWkbTypes, "GeometryType", "LineGeometry"),
    (QgsWkbTypes, None, "LineGeometry"),
)
GEOM_POLYGON = _resolve_enum(
    (Qgis, "GeometryType", "Polygon"),
    (QgsWkbTypes, "GeometryType", "PolygonGeometry"),
    (QgsWkbTypes, None, "PolygonGeometry"),
)
LAYER_VECTOR = _resolve_enum(
    (Qgis, "LayerType", "Vector"),
    (QgsMapLayer, "LayerType", "VectorLayer"),
    (QgsMapLayer, None, "VectorLayer"),
)

# Diagnostics go to the "Equalyzer" tab of the Log Messages panel. Off by
# default; switch on from the QGIS Python console with
#     QSettings().setValue("Equalyzer/debug", True)
# and reload the plugin.
def _debug_enabled():
    try:
        value = QSettings().value("Equalyzer/debug", False)
        return str(value).lower() in ("true", "1", "yes")
    except Exception:
        return False


DEBUG = _debug_enabled()


_dbg_counters = {}


def dbg_limited(key, limit, message):
    """Log at most `limit` messages per key, so hot loops cannot flood the log."""
    count = _dbg_counters.get(key, 0)
    if count < limit:
        _dbg_counters[key] = count + 1
        dbg(message)
    elif count == limit:
        _dbg_counters[key] = count + 1
        dbg(f"({key}: further messages suppressed)")


def dbg(message):
    if DEBUG:
        try:
            QgsMessageLog.logMessage(str(message), "Equalyzer", Qgis.MessageLevel.Info)
        except Exception:
            pass


# (QMetaType.Type member, QVariant member) per logical field type
_FIELD_TYPE_NAMES = {
    "longlong": ("LongLong", "LongLong"),
    "int": ("Int", "Int"),
    "double": ("Double", "Double"),
    "string": ("QString", "String"),
}


def compat_field(name, type_key):
    """Build a QgsField without depending on QVariant.Type (gone in Qt6).

    QGIS >= 3.38 accepts QMetaType.Type; older releases only accept
    QVariant.Type, which PyQt5 still provides.
    """
    meta_name, variant_name = _FIELD_TYPE_NAMES[type_key]
    if QMetaType is not None and QGIS_VERSION_INT >= 33800:
        return QgsField(name, getattr(QMetaType.Type, meta_name))
    return QgsField(name, getattr(QVariant, variant_name))


def is_text_field(field):
    """True for a string field, under QVariant (QGIS 3) and QMetaType (QGIS 4)."""
    try:
        kind = field.type()
    except Exception:
        return False
    candidates = [getattr(QVariant, "String", None)]
    if QMetaType is not None:
        candidates.append(getattr(getattr(QMetaType, "Type", QMetaType), "QString", None))
    return any(c is not None and kind == c for c in candidates)


def compat_snapping_enums():
    """Return (snapping_mode, vertex_type, tolerance_unit) for this QGIS.

    The Qgis.* spellings exist since 3.26 and are the only ones left in
    QGIS 4; the QgsSnappingConfig.*/QgsTolerance.* ones cover 3.16 - 3.24.
    """
    mode = _resolve_enum(
        (Qgis, "SnappingMode", "AdvancedConfiguration"),
        (QgsSnappingConfig, "SnappingMode", "AdvancedConfiguration"),
        (QgsSnappingConfig, None, "AdvancedConfiguration"),
    )
    vertex = _resolve_enum(
        (Qgis, "SnappingType", "Vertex"),
        (QgsSnappingConfig, "SnappingType", "Vertex"),
        (QgsSnappingConfig, None, "Vertex"),
    )
    unit = _resolve_enum(
        (Qgis, "MapToolUnit", "Pixels"),
        (QgsTolerance, "UnitType", "Pixels"),
        (QgsTolerance, None, "Pixels"),
    )
    return mode, vertex, unit


def area_label(value, unit, abbreviation):
    """Area as label text: two decimals for m² and ft², four for larger units."""
    decimals = 2 if unit in (AREA_SQUARE_METERS, AREA_SQUARE_FEET) else 4
    return f"{value:.{decimals}f} {abbreviation}"


def crs_area_unit_for(layer):
    """Area unit matching the layer's map units, for planar measurements."""
    unit = layer.crs().mapUnits()
    if unit == DISTANCE_FEET:
        return AREA_SQUARE_FEET
    if unit == DISTANCE_DEGREES:
        return AREA_SQUARE_DEGREES
    return AREA_SQUARE_METERS


def plugin_version():
    """Version string from metadata.txt, so it is stated in one place only."""
    try:
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "metadata.txt")
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                if line.startswith("version="):
                    return line.split("=", 1)[1].strip()
    except Exception:
        pass
    return "unknown"


def pick_feature_under_line(layer, points):
    """The polygon a two-point line runs through the most.

    Longest intersection wins, because that survives a line drawn from outside
    the polygon to outside it. Ties go to the smaller polygon, which is the
    more specific one where features overlap.
    """
    if not points or len(points) < 2:
        return None

    line = QgsGeometry.fromPolylineXY(list(points))
    search = line.boundingBox()
    search.grow(max(search.width(), search.height(), 1.0) * 1e-6)
    request = QgsFeatureRequest().setFilterRect(search)

    best = None
    best_key = None
    for feature in layer.getFeatures(request):
        geom = feature.geometry()
        if geom is None or geom.isEmpty() or geom.type() != GEOM_POLYGON:
            continue
        try:
            shared = line.intersection(geom)
            length = 0.0 if shared is None or shared.isEmpty() else shared.length()
            if length <= 0.0 and not geom.intersects(line):
                continue
        except Exception:
            continue
        key = (-length, geom.area())
        if best_key is None or key < best_key:
            best, best_key = feature, key

    if best is not None:
        return best

    start = QgsGeometry.fromPointXY(points[0])
    for feature in layer.getFeatures(QgsFeatureRequest().setFilterRect(start.boundingBox())):
        geom = feature.geometry()
        if geom is not None and geom.type() == GEOM_POLYGON and geom.contains(start):
            return feature
    return None


PLUGIN_FIELD_NAMES = ("source_fid", "part_id", "area_val", "area_txt")


def _ellipsoidal_distance_area(crs):
    """QgsDistanceArea that measures on an ellipsoid whenever one can be found.

    Tries the project's ellipsoid, then the CRS's own, then WGS84.
    """
    da = QgsDistanceArea()
    da.setSourceCrs(crs, QgsProject.instance().transformContext())
    for name in (QgsProject.instance().ellipsoid(), crs.ellipsoidAcronym(), "WGS84"):
        if not name or name.upper() == "NONE":
            continue
        try:
            da.setEllipsoid(name)
        except Exception:
            continue
        if da.willUseEllipsoid():
            break
    return da


def locally_metric(layer, sample_geom=None):
    """True when the layer's coordinates are ground metres around the data.

    Geographic CRSs are not, nor are CRSs in feet. Web Mercator claims metres
    but stretches them by 1/cos(latitude), 1.6 times in the Netherlands, so
    the planar length of a short segment is compared with its length on the
    ellipsoid. Within half a percent counts as metric: RD New and UTM pass.
    """
    crs = layer.crs()
    if crs.isGeographic() or crs.mapUnits() != DISTANCE_METERS:
        return False
    try:
        rect = sample_geom.boundingBox() if sample_geom is not None else layer.extent()
        centre = rect.center()
        step = max(rect.width(), rect.height()) / 10.0 or 10.0
        a = QgsPointXY(centre.x(), centre.y())
        b = QgsPointXY(centre.x() + step, centre.y() + step)
        da = _ellipsoidal_distance_area(crs)
        if not da.willUseEllipsoid():
            return True
        ground = da.measureLine(a, b)
        if ground <= 0.0:
            return True
        return abs(math.hypot(step, step) / ground - 1.0) < 0.005
    except Exception as e:
        dbg(f"locally_metric check failed, assuming metric: {e!r}")
        return True


SQUARE_SHORTCUT = "Q"            # as in JOSM; only taken when QGIS has not used it
SQUARE_TOLERANCE = 15.0          # degrees, the default of QGIS's own Orthogonalize


def first_geometry(features):
    """First non-empty geometry of a feature list, or None."""
    for feature in features or []:
        geometry = feature.geometry()
        if geometry is not None and not geometry.isEmpty():
            return geometry
    return None


def make_distance_area(layer, sample_geom=None):
    """Area calculator for a layer, honouring the project's ellipsoid setting.

    When the project measures planar ("None") but the layer's coordinates are
    not ground metres, an ellipsoid is forced anyway; otherwise areas would
    come out in square degrees, or inflated 2.6 times for Web Mercator in the
    Netherlands. The source CRS must be set before the ellipsoid, or the
    ellipsoidal transform is built against the wrong CRS.
    """
    ellipsoid = QgsProject.instance().ellipsoid()
    if (not ellipsoid or ellipsoid.upper() == "NONE") and not locally_metric(layer, sample_geom):
        return _ellipsoidal_distance_area(layer.crs())

    da = QgsDistanceArea()
    da.setSourceCrs(layer.crs(), QgsProject.instance().transformContext())
    if ellipsoid:
        try:
            da.setEllipsoid(ellipsoid)
        except Exception as e:
            dbg(f"setEllipsoid({ellipsoid}) failed: {e!r}")
    return da


def build_output_fields(source_layer):
    """Equalyzer's own fields plus a copy of every field of the source layer.

    Returns (fields, mapping) where mapping pairs a source field index with the
    name it got in the output, since a source field may need renaming to avoid
    clashing with one of Equalyzer's own.
    """
    fields = [
        compat_field("source_fid", "longlong"),
        compat_field("part_id", "int"),
        compat_field("area_val", "double"),
        compat_field("area_txt", "string"),
    ]
    taken = set(PLUGIN_FIELD_NAMES)
    mapping = []
    try:
        keys = set(source_layer.primaryKeyAttributes())
    except Exception:
        keys = set()
    for index, field in enumerate(source_layer.fields()):
        if index in keys:
            continue            # e.g. a GeoPackage fid; source_fid already holds it
        copy = QgsField(field)
        name = field.name()
        if name in taken:
            name = f"src_{name}"
            suffix = 2
            while name in taken:
                name = f"src_{field.name()}_{suffix}"
                suffix += 1
            copy.setName(name)
        taken.add(copy.name())
        mapping.append((index, copy.name()))
        fields.append(copy)
    return fields, mapping


def find_split_parts_layer(source_layer, field_names):
    """An existing Split Parts layer this run can be appended to, if any.

    Tied to the source layer, because the output carries that layer's fields.
    """
    for candidate in QgsProject.instance().mapLayers().values():
        try:
            if candidate.customProperty("equalyzer/split_parts") != "1":
                continue
            if candidate.customProperty("equalyzer/source_layer") != source_layer.id():
                continue
            if candidate.crs().authid() != source_layer.crs().authid():
                continue
            if [f.name() for f in candidate.fields()] != field_names:
                continue
            if not candidate.isValid():
                continue
            return candidate
        except Exception:
            continue
    return None


def metric_work_transforms(layer, sample_geom):
    """Transforms to and from a metric frame, or (None, None, None).

    Angles and distances only mean something in coordinates that are ground
    metres. In a geographic CRS a degree of longitude is 62% of a degree of
    latitude at 52 degrees north, so right angles in the coordinates are not
    right angles on the ground; Web Mercator and CRSs in feet get lengths
    wrong. For such layers the work is done in the UTM zone of the data and
    transformed back afterwards. Layers that are already metric (RD New, UTM)
    are used as they are.
    """
    if sample_geom is None or sample_geom.isEmpty() or locally_metric(layer, sample_geom):
        return None, None, None
    crs = layer.crs()
    try:
        context = QgsProject.instance().transformContext()
        wgs84 = QgsCoordinateReferenceSystem("EPSG:4326")
        centre = sample_geom.centroid().asPoint()
        if crs != wgs84:
            centre = QgsCoordinateTransform(crs, wgs84, context).transform(centre)
        lon, lat = centre.x(), centre.y()
        if abs(lat) > 84.0:
            return None, None, None          # outside UTM; keep the layer frame
        zone = max(1, min(60, int((lon + 180.0) / 6.0) + 1))
        epsg = (32600 if lat >= 0 else 32700) + zone
        work = QgsCoordinateReferenceSystem(f"EPSG:{epsg}")
        if not work.isValid():
            return None, None, None
        return (QgsCoordinateTransform(crs, work, context),
                QgsCoordinateTransform(work, crs, context),
                work)
    except Exception as e:
        dbg(f"metric_work_transforms failed: {e!r}")
        return None, None, None


def to_work_crs(geom, transform):
    """Copy of geom in the work frame (or an unchanged copy without one)."""
    copy = QgsGeometry(geom)
    if transform is not None:
        try:
            copy.transform(transform)
        except Exception as e:
            dbg(f"transform to work CRS failed: {e!r}")
    return copy


def metric_length_measure(layer):
    """Callable (a, b) -> length in metres between two points in layer CRS.

    Used for strip sizes when no metric work frame could be set up.
    """
    da = _ellipsoidal_distance_area(layer.crs())

    def measure(point_a, point_b):
        value = da.measureLine(point_a, point_b)
        try:
            unit = da.lengthUnits()
            if unit != DISTANCE_METERS:
                value *= QgsUnitTypes.fromUnitToUnitFactor(unit, DISTANCE_METERS)
        except Exception:
            pass
        return value

    return measure


def compat_write_vector(layer, path, driver="GeoJSON", encoding="UTF-8"):
    """Write a layer to file. Returns (error_code, message).

    writeAsVectorFormatV3() is available since QGIS 3.20; the pre-3.20
    signature is kept as a fallback.
    """
    if hasattr(QgsVectorFileWriter, "writeAsVectorFormatV3"):
        options = QgsVectorFileWriter.SaveVectorOptions()
        options.driverName = driver
        options.fileEncoding = encoding
        result = QgsVectorFileWriter.writeAsVectorFormatV3(
            layer, path, QgsProject.instance().transformContext(), options
        )
    else:  # pragma: no cover - QGIS < 3.20
        result = QgsVectorFileWriter.writeAsVectorFormat(
            layer, path, encoding, layer.crs(), driver
        )

    if isinstance(result, tuple):
        return result[0], result[1] if len(result) > 1 else ""
    return result, ""


# ---------------------------------------------------------------------------
# Map Tools
# ---------------------------------------------------------------------------

class _OneShotTool(QgsMapToolEmitPoint):
    """Map tool that captures something once and then gets out of the way.

    It hands the canvas back to the tool that was active before, so that after
    drawing a direction line the user is straight back in, say, the Add
    Polygon Feature tool they were digitising with.
    """

    def __init__(self, canvas, callback):
        super().__init__(canvas)
        self.canvas = canvas
        self.callback = callback
        previous = canvas.mapTool()
        self.previous_tool = None if previous is None or previous == self else previous

    def _release(self):
        """Give the canvas back to the previous tool, or to none."""
        try:
            if self.canvas.mapTool() != self:
                return
            if self.previous_tool is not None:
                self.canvas.setMapTool(self.previous_tool)
            else:
                self.canvas.unsetMapTool(self)
        except Exception:                      # previous tool already deleted
            try:
                self.canvas.unsetMapTool(self)
            except Exception:
                pass

    def _finish(self, value):
        self._release()
        self.callback(value)


class LineDrawTool(_OneShotTool):
    """Click two points to define a direction line (snaps to vertices).

    Snapping is switched on for this tool only: the canvas snapping settings
    are put back when the tool is deactivated, so the user's own digitising
    snapping is left as it was.
    """

    def __init__(self, canvas, callback):
        super().__init__(canvas, callback)
        self.points = []
        self.rubber_band = QgsRubberBand(canvas, GEOM_LINE)
        self.rubber_band.setColor(QColor(Qt.GlobalColor.red))
        self.rubber_band.setWidth(2)

        self.snapping_utils = canvas.snappingUtils()
        self._previous_snapping = QgsSnappingConfig(self.snapping_utils.config())
        self.snap_indicator = QgsSnapIndicator(canvas)
        iface.messageBar().pushInfo(
            "Equalyzer",
            "Click two points to define the cut direction (snaps to vertices). "
            "Right-click or Escape to abort."
        )

    def activate(self):
        super().activate()
        config = QgsSnappingConfig()
        try:
            snap_mode, snap_vertex, snap_unit = compat_snapping_enums()
            config.setMode(snap_mode)
            config.setEnabled(True)
            for tree_layer in QgsProject.instance().layerTreeRoot().findLayers():
                layer = tree_layer.layer()
                if tree_layer.isVisible() and layer is not None and layer.type() == LAYER_VECTOR:
                    config.setIndividualLayerSettings(
                        layer,
                        QgsSnappingConfig.IndividualLayerSettings(True, snap_vertex, 10, snap_unit)
                    )
            self.snapping_utils.setConfig(config)
        except Exception as e:
            # Snapping is a convenience, not a requirement: never block the tool.
            QgsMessageLog.logMessage(
                f"Snapping setup skipped: {e}", "Equalyzer", Qgis.MessageLevel.Warning
            )

    def deactivate(self):
        try:
            self.snapping_utils.setConfig(self._previous_snapping)
        except Exception:
            pass
        try:
            self.snap_indicator.setMatch(QgsPointLocator.Match())
        except Exception:
            pass
        self.rubber_band.reset(GEOM_LINE)
        super().deactivate()

    def canvasMoveEvent(self, event):
        map_pos = self.toMapCoordinates(event.pos())
        match = self.snapping_utils.snapToMap(map_pos)
        self.snap_indicator.setMatch(match)
        if len(self.points) == 1:
            self.rubber_band.reset(GEOM_LINE)
            self.rubber_band.addPoint(self.points[0])
            self.rubber_band.addPoint(match.point() if match.isValid() else map_pos)

    def canvasReleaseEvent(self, event):
        try:
            if event.button() == Qt.MouseButton.RightButton:
                self._abort()
                return
            map_pos = self.toMapCoordinates(event.pos())
            match = self.snapping_utils.snapToMap(map_pos)
            point = match.point() if match.isValid() else map_pos
            self.points.append(point)
            if len(self.points) == 1:
                iface.messageBar().pushInfo("Equalyzer", "Click second point for direction line.")
            elif len(self.points) == 2:
                self._finish(list(self.points))
        except Exception as e:
            iface.messageBar().pushCritical(
                "Equalyzer",
                f"Direction line capture failed: {e}"
            )
            self._abort()

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self._abort()

    def _abort(self):
        self.points = []
        self._finish(None)


class PointSelectTool(_OneShotTool):
    """Click a point to choose the side the numbering starts from."""

    def __init__(self, canvas, callback):
        super().__init__(canvas, callback)
        iface.messageBar().pushInfo(
            "Equalyzer",
            "Click inside a polygon to choose the starting side. "
            "Right-click or Escape to abort."
        )

    def canvasReleaseEvent(self, event):
        if event.button() == Qt.MouseButton.RightButton:
            self._finish(None)
            return
        self._finish(self.toMapCoordinates(event.pos()))

    def keyPressEvent(self, event):
        if event.key() == Qt.Key.Key_Escape:
            self._finish(None)


# ---------------------------------------------------------------------------
# Preview Dialog
# ---------------------------------------------------------------------------

class SplitPreviewDialog(QDialog):
    """
    Dialog that lets the user configure split parameters, draw a direction
    line, optionally pick a starting side, preview the result as rubber bands,
    and then apply or cancel.
    """

    def __init__(self, parent, mode, layer, polygon_features, da,
                 project_unit, unit_abbrev, crs_area_unit,
                 register_preview_band=None, unregister_preview_band=None):
        super().__init__(parent)
        self.mode = mode
        self.layer = layer
        self.polygon_features = polygon_features
        self.da = da
        self.project_unit = project_unit
        self.unit_abbrev = unit_abbrev
        self.crs_area_unit = crs_area_unit
        self.settings = QSettings()
        self.precision_value = self._load_precision_setting()

        # State
        self.direction_points = None   # [QgsPointXY, QgsPointXY] in layer CRS
        self.start_point = None        # QgsPointXY in layer CRS (or None)
        self.auto_picked = False       # polygon came from the direction line
        self.preview_bands = []        # list of QgsRubberBand
        self.preview_parts_by_feature = None
        self.active_tool = None        # currently active interactive map tool
        self._defer_close_cleanup = False
        self.register_preview_band = register_preview_band
        self.unregister_preview_band = unregister_preview_band

        self._build_ui()
        self._update_status()

    # ------------------------------------------------------------------
    # Persistent settings
    # ------------------------------------------------------------------

    def _settings_int(self, key, default):
        try:
            value = self.settings.value(key, default)
            if value is None:
                return int(default)
            return int(value)
        except Exception:
            return int(default)

    def _load_precision_setting(self):
        return max(1, min(5, self._settings_int("Equalyzer/precision", 3)))

    def _save_precision_setting(self):
        try:
            self.settings.setValue("Equalyzer/precision", int(self.precision_spin.value()))
        except Exception:
            pass

    def _restore_dialog_geometry(self):
        try:
            geometry = self.settings.value("Equalyzer/dialogGeometry")
            if geometry:
                self.restoreGeometry(geometry)
        except Exception:
            pass

    def _save_dialog_geometry(self):
        try:
            self.settings.setValue("Equalyzer/dialogGeometry", self.saveGeometry())
        except Exception:
            pass

    def _on_precision_changed(self, value):
        self.precision_value = int(value)
        self._save_precision_setting()
        self._clear_preview()

    # ------------------------------------------------------------------
    # UI construction
    # ------------------------------------------------------------------

    def _build_ui(self):
        self.setWindowTitle("Equalyzer – Configure Split")
        self.setMinimumWidth(420)
        main_layout = QVBoxLayout(self)

        # ---- Info label ----
        self.info_label = QLabel()
        self.info_label.setWordWrap(True)
        main_layout.addWidget(self.info_label)
        self._refresh_info_label()

        sep = QFrame()
        sep.setFrameShape(QFrame.Shape.HLine)
        sep.setFrameShadow(QFrame.Shadow.Sunken)
        main_layout.addWidget(sep)

        # ---- Parameter group ----
        param_group = QGroupBox("Split Parameters")
        param_layout = QFormLayout(param_group)

        if self.mode == "area":
            self.area_spin = QDoubleSpinBox()
            self.area_spin.setRange(0.01, 1e12)
            self.area_spin.setDecimals(2)
            self.area_spin.setValue(1000.0)
            self.area_spin.setSuffix(f"  {self.unit_abbrev}")
            self.area_spin.setSingleStep(100.0)
            self.area_spin.valueChanged.connect(self._clear_preview)
            param_layout.addRow("Target area per part:", self.area_spin)
        else:
            self.parts_spin = QSpinBox()
            self.parts_spin.setRange(2, 10000)
            self.parts_spin.setValue(2)
            self.parts_spin.valueChanged.connect(self._clear_preview)
            param_layout.addRow("Number of parts:", self.parts_spin)

        self.precision_spin = QSpinBox()
        self.precision_spin.setRange(1, 5)
        self.precision_spin.setValue(self.precision_value)
        self.precision_spin.setSingleStep(1)
        self.precision_spin.setToolTip(
            "Controls the connected concave splitter resolution.\n"
            "1 = faster/coarser, 3 = default, 5 = slower/finer and usually more even areas."
        )
        self.precision_spin.valueChanged.connect(self._on_precision_changed)
        param_layout.addRow("Precision:", self.precision_spin)

        main_layout.addWidget(param_group)

        # ---- Direction group ----
        dir_group = QGroupBox("Cut Direction")
        dir_layout = QVBoxLayout(dir_group)

        self.dir_status_label = QLabel("No direction line drawn yet.")
        self.dir_status_label.setWordWrap(True)
        dir_layout.addWidget(self.dir_status_label)

        draw_btn = QPushButton("✏  Draw Direction Line…")
        draw_btn.setToolTip(
            "Click two points on the map to define the direction of the cuts.\n"
            "Cuts will be made parallel to this line."
        )
        draw_btn.clicked.connect(self._draw_direction)
        dir_layout.addWidget(draw_btn)

        main_layout.addWidget(dir_group)

        # ---- Starting side group ----
        side_group = QGroupBox("Starting Side")
        side_layout = QVBoxLayout(side_group)

        self.side_status_label = QLabel(
            "No starting side selected (will use default: left/bottom side)."
        )
        self.side_status_label.setWordWrap(True)
        side_layout.addWidget(self.side_status_label)

        side_btn_layout = QHBoxLayout()
        self.pick_side_btn = QPushButton("📍  Pick Starting Side…")
        self.pick_side_btn.setToolTip(
            "Click inside a polygon to indicate which side to start cutting from."
        )
        self.pick_side_btn.clicked.connect(self._pick_start_side)
        side_btn_layout.addWidget(self.pick_side_btn)

        clear_side_btn = QPushButton("✖  Clear")
        clear_side_btn.setFixedWidth(70)
        clear_side_btn.clicked.connect(self._clear_start_side)
        side_btn_layout.addWidget(clear_side_btn)
        side_layout.addLayout(side_btn_layout)

        main_layout.addWidget(side_group)

        # ---- Preview group ----
        prev_group = QGroupBox("Preview")
        prev_layout = QVBoxLayout(prev_group)

        self.preview_status_label = QLabel("Press 'Preview' to see the split result on the map.")
        self.preview_status_label.setWordWrap(True)
        prev_layout.addWidget(self.preview_status_label)

        prev_btn_layout = QHBoxLayout()
        self.preview_btn = QPushButton("👁  Preview")
        self.preview_btn.setEnabled(False)
        self.preview_btn.clicked.connect(self._run_preview)
        prev_btn_layout.addWidget(self.preview_btn)

        clear_prev_btn = QPushButton("✖  Clear Preview")
        clear_prev_btn.clicked.connect(self._clear_preview)
        prev_btn_layout.addWidget(clear_prev_btn)
        prev_layout.addLayout(prev_btn_layout)

        main_layout.addWidget(prev_group)

        # ---- Buttons ----
        sep2 = QFrame()
        sep2.setFrameShape(QFrame.Shape.HLine)
        sep2.setFrameShadow(QFrame.Shadow.Sunken)
        main_layout.addWidget(sep2)

        btn_box = QDialogButtonBox()
        self.apply_btn = btn_box.addButton("Apply", QDialogButtonBox.ButtonRole.AcceptRole)
        self.apply_btn.setEnabled(False)
        btn_box.addButton("Cancel", QDialogButtonBox.ButtonRole.RejectRole)
        btn_box.accepted.connect(self.accept)
        btn_box.rejected.connect(self._on_cancel)
        main_layout.addWidget(btn_box)

        self._restore_dialog_geometry()

    # ------------------------------------------------------------------
    # Helpers
    # ------------------------------------------------------------------

    def _to_display_area(self, area_sq_m_or_crs):
        """Convert area from da.measureArea() result to project display units."""
        if self.da.willUseEllipsoid():
            # da returns sq metres when using ellipsoid
            return QgsUnitTypes.fromUnitToUnitFactor(
                AREA_SQUARE_METERS, self.project_unit
            ) * area_sq_m_or_crs
        else:
            return QgsUnitTypes.fromUnitToUnitFactor(
                self.crs_area_unit, self.project_unit
            ) * area_sq_m_or_crs

    def _line_length(self, p1, p2):
        """Return Euclidean length between two QgsPointXY points."""
        return math.hypot(p2.x() - p1.x(), p2.y() - p1.y())

    def _normalize_line_angle(self, angle_deg):
        """Normalize line orientation angle to [0, 180)."""
        angle = angle_deg % 180.0
        return angle + 180.0 if angle < 0 else angle

    def _refresh_info_label(self):
        """Show what will be split, or how to choose it."""
        if not self.polygon_features:
            self.info_label.setText(
                "<b>No polygon selected.</b> Draw the direction line across the "
                "polygon you want to split and it will be picked automatically."
            )
            return
        total_area = sum(
            self.da.measureArea(f.geometry().makeValid())
            for f in self.polygon_features
        )
        total_area_display = self._to_display_area(total_area)
        picked = " (picked from the direction line)" if self.auto_picked else ""
        self.info_label.setText(
            f"<b>{len(self.polygon_features)}</b> polygon(s) selected{picked} — "
            f"total area: <b>{total_area_display:.4f} {self.unit_abbrev}</b>"
        )

    def _pick_feature_under_line(self):
        return pick_feature_under_line(self.layer, self.direction_points)

    def _auto_select_from_direction(self):
        """Pick and select a polygon when the user did not select one."""
        feature = None
        try:
            feature = self._pick_feature_under_line()
        except Exception as e:
            dbg(f"auto-pick failed: {e!r}")

        if feature is None:
            if self.polygon_features:
                return          # redrawn beside the polygon: keep the earlier pick
            QMessageBox.warning(
                self, "No polygon found",
                "The direction line does not cross a polygon in the active layer.\n\n"
                "Draw it across the polygon you want to split, or select the "
                "polygon yourself before opening Equalyzer."
            )
            return

        if self.polygon_features and self.polygon_features[0].id() == feature.id():
            return
        if self.polygon_features:
            self.start_point = None     # it belonged to the previous polygon
            self._clear_preview()
        self.polygon_features = [feature]
        self.auto_picked = True
        try:
            self.layer.selectByIds([feature.id()])
        except Exception as e:
            dbg(f"selectByIds failed: {e!r}")
        dbg(f"auto-picked feature fid={feature.id()} from the direction line")
        self._refresh_info_label()

    def _update_status(self):
        if self.direction_points:
            p1, p2 = self.direction_points
            direction_angle = math.degrees(math.atan2(
                p2.y() - p1.y(), p2.x() - p1.x()
            ))
            cut_angle = self._normalize_line_angle(direction_angle)
            self.dir_status_label.setText(
                "✔ Direction line set — "
                f"drawn: {direction_angle:.1f}°, "
                f"cuts: {cut_angle:.1f}° (parallel)"
            )
            has_polygon = bool(self.polygon_features)
            self.preview_btn.setEnabled(has_polygon)
            self.apply_btn.setEnabled(has_polygon)
        else:
            self.dir_status_label.setText("No direction line drawn yet.")
            self.preview_btn.setEnabled(False)
            self.apply_btn.setEnabled(False)

        if self.start_point:
            self.side_status_label.setText(
                f"✔ Starting side set at ({self.start_point.x():.2f}, {self.start_point.y():.2f})"
            )
        else:
            self.side_status_label.setText(
                "No starting side selected (will use default: left/bottom side)."
            )

    # ------------------------------------------------------------------
    # Interactive map actions
    # ------------------------------------------------------------------

    def _restore_dialog_focus(self):
        """Ensure dialog is visible and focused after interactive map tools."""
        self.show()
        self.showNormal()
        self.raise_()
        self.activateWindow()
        self.setFocus()

    def _on_tool_deactivated(self, tool):
        """Fallback restoration when a map tool deactivates without callback."""
        if self.active_tool is tool:
            self.active_tool = None
            self._restore_dialog_focus()
            self._update_status()

    def _on_direction_captured(self, points):
        """Callback from LineDrawTool; stores points in layer CRS and restores UI."""
        try:
            if points and len(points) == 2:
                # Transform from map CRS to layer CRS if needed
                map_crs = iface.mapCanvas().mapSettings().destinationCrs()
                layer_crs = self.layer.crs()
                if map_crs != layer_crs:
                    transform = QgsCoordinateTransform(
                        map_crs, layer_crs, QgsProject.instance()
                    )
                    direction_points = [
                        transform.transform(points[0]),
                        transform.transform(points[1])
                    ]
                else:
                    direction_points = points

                # Guard against degenerate/too-short line
                if self._line_length(direction_points[0], direction_points[1]) < 1e-9:
                    self.direction_points = None
                    QMessageBox.warning(
                        self,
                        "Invalid Direction Line",
                        "The selected direction line is too short.\n"
                        "Please click two distinct points."
                    )
                else:
                    self.direction_points = direction_points
            else:
                self.direction_points = None
        except Exception as e:
            self.direction_points = None
            QMessageBox.critical(
                self,
                "Equalyzer Error",
                f"Failed to capture direction line: {e}"
            )
        finally:
            # Pick from the line when nothing was selected, and pick again when
            # the line is redrawn over another polygon.
            if self.direction_points and (not self.polygon_features or self.auto_picked):
                self._auto_select_from_direction()
            self.active_tool = None
            self._restore_dialog_focus()
            self._update_status()

    def _on_start_side_captured(self, point):
        """Callback from PointSelectTool; stores validated start point and restores UI."""
        try:
            if point is not None:
                map_crs = iface.mapCanvas().mapSettings().destinationCrs()
                layer_crs = self.layer.crs()
                if map_crs != layer_crs:
                    transform = QgsCoordinateTransform(
                        map_crs, layer_crs, QgsProject.instance()
                    )
                    point = transform.transform(point)
                # Validate: must be inside one of the selected polygons
                clicked_geom = QgsGeometry.fromPointXY(point)
                if not self.polygon_features:
                    QMessageBox.warning(
                        self, "No polygon yet",
                        "Draw the direction line first, so Equalyzer knows which "
                        "polygon you mean."
                    )
                    self.start_point = None
                elif any(f.geometry().contains(clicked_geom) for f in self.polygon_features):
                    self.start_point = point
                else:
                    QMessageBox.warning(
                        self, "Invalid Point",
                        "The clicked point is not inside any selected polygon.\n"
                        "Please click inside a polygon."
                    )
                    self.start_point = None
            else:
                self.start_point = None
        except Exception as e:
            self.start_point = None
            QMessageBox.critical(
                self,
                "Equalyzer Error",
                f"Failed to pick starting side: {e}"
            )
        finally:
            self.active_tool = None
            self._restore_dialog_focus()
            self._update_status()

    def _draw_direction(self):
        self._clear_preview()
        self.hide()

        tool = LineDrawTool(iface.mapCanvas(), self._on_direction_captured)
        tool.deactivated.connect(lambda: self._on_tool_deactivated(tool))
        self.active_tool = tool
        iface.mapCanvas().setMapTool(tool)

    def _pick_start_side(self):
        self._clear_preview()
        self.hide()

        tool = PointSelectTool(iface.mapCanvas(), self._on_start_side_captured)
        tool.deactivated.connect(lambda: self._on_tool_deactivated(tool))
        self.active_tool = tool
        iface.mapCanvas().setMapTool(tool)

    def _clear_start_side(self):
        self.start_point = None
        self._update_status()

    # ------------------------------------------------------------------
    # Preview
    # ------------------------------------------------------------------

    def _remove_preview_bands(self):
        scene = iface.mapCanvas().scene()
        for band in self.preview_bands:
            try:
                band.reset()
            except Exception:
                pass
            try:
                scene.removeItem(band)
            except Exception:
                pass
            if self.unregister_preview_band:
                try:
                    self.unregister_preview_band(band)
                except Exception:
                    pass
            try:
                band.deleteLater()
            except Exception:
                pass
        self.preview_bands.clear()

    def _clear_preview(self):
        self._remove_preview_bands()
        self.preview_parts_by_feature = None
        self.preview_status_label.setText(
            "Press 'Preview' to see the split result on the map."
        )
        self._update_status()

    def _run_preview(self):
        self._clear_preview()
        if not self.direction_points:
            return

        splitter = _SplitEngine(
            layer=self.layer,
            polygon_features=self.polygon_features,
            da=self.da,
            project_unit=self.project_unit,
            unit_abbrev=self.unit_abbrev,
            crs_area_unit=self.crs_area_unit,
            direction_points=self.direction_points,
            start_point=self.start_point,
            mode=self.mode,
            target_value=(
                self.area_spin.value() if self.mode == "area"
                else self.parts_spin.value()
            ),
            precision=self.precision_spin.value()
        )

        try:
            parts_by_feature = splitter.compute_parts_by_feature()
        except Exception as e:
            QMessageBox.warning(self, "Preview Error", str(e))
            return

        all_parts = []
        for _, parts in parts_by_feature:
            all_parts.extend(parts)

        if not all_parts:
            self.preview_parts_by_feature = None
            self.preview_status_label.setText("No parts produced — check your parameters.")
            return

        self.preview_parts_by_feature = parts_by_feature

        canvas = iface.mapCanvas()
        map_crs = canvas.mapSettings().destinationCrs()
        layer_crs = self.layer.crs()
        need_transform = (map_crs != layer_crs)
        if need_transform:
            transform = QgsCoordinateTransform(
                layer_crs, map_crs, QgsProject.instance()
            )

        # Colour palette (cycles)
        colours = [
            QColor(255, 100, 100, 160),
            QColor(100, 180, 255, 160),
            QColor(100, 255, 150, 160),
            QColor(255, 220, 80, 160),
            QColor(220, 100, 255, 160),
            QColor(255, 160, 60, 160),
            QColor(60, 220, 220, 160),
        ]

        total_parts = len(all_parts)
        area_texts = []
        for i, part_geom in enumerate(all_parts):
            band = QgsRubberBand(canvas, GEOM_POLYGON)
            setattr(band, "_equalyzer_preview_band", True)
            colour = colours[i % len(colours)]
            band.setColor(colour)
            band.setFillColor(colour)
            band.setWidth(1)

            display_geom = QgsGeometry(part_geom)
            if need_transform:
                display_geom.transform(transform)
            band.setToGeometry(display_geom, None)
            self.preview_bands.append(band)
            if self.register_preview_band:
                try:
                    self.register_preview_band(band)
                except Exception:
                    pass

            area_raw = self.da.measureArea(part_geom)
            area_disp = self._to_display_area(area_raw)
            area_texts.append(f"Part {i+1}: {area_disp:.4f} {self.unit_abbrev}")

        summary = f"Preview: {total_parts} part(s)\n" + "\n".join(area_texts[:20])
        if total_parts > 20:
            summary += f"\n… and {total_parts - 20} more"
        fallback_messages = getattr(splitter, "fallback_messages", [])
        if fallback_messages:
            summary += "\n\nNotes:\n" + "\n".join(fallback_messages[:3])
        self.preview_status_label.setText(summary)
        self.apply_btn.setEnabled(True)

    # ------------------------------------------------------------------
    # Result accessors
    # ------------------------------------------------------------------

    def get_parameters(self):
        """Return a dict of all configured parameters."""
        return {
            "direction_points": self.direction_points,
            "start_point": self.start_point,
            "preview_parts_by_feature": self.preview_parts_by_feature,
            "target_value": (
                self.area_spin.value() if self.mode == "area"
                else self.parts_spin.value()
            ),
            "precision": self.precision_spin.value()
        }

    def _on_cancel(self):
        self._save_precision_setting()
        self._save_dialog_geometry()
        self._clear_preview()
        self.reject()

    def accept(self):
        # Keep accept path minimal to avoid modal-close deadlocks on some setups.
        self._save_precision_setting()
        self._save_dialog_geometry()
        self._defer_close_cleanup = True
        super().accept()

    def closeEvent(self, event):
        if self.active_tool is not None:
            self.active_tool._release()
        self.active_tool = None
        self._save_precision_setting()
        self._save_dialog_geometry()
        # Do not perform scene mutations on accept-close path (can deadlock).
        if not self._defer_close_cleanup:
            self._remove_preview_bands()
        super().closeEvent(event)


class BayPlanDialog(QDialog):
    """Confirm how a selection of parking strips will be cut into bays.

    Nothing is drawn or typed: every strip is measured with its own oriented
    bounding box, the short side decides whether the bays lie head to tail or
    side by side, and the number of bays follows from the length.
    """

    def __init__(self, parent, layer, polygon_features, da, unit_abbrev, measure=None):
        super().__init__(parent)
        self.layer = layer
        self.polygon_features = polygon_features
        self.da = da
        self.unit_abbrev = unit_abbrev
        self.measure = measure
        self.settings = QSettings()

        self.to_work, self.from_work, _work = metric_work_transforms(
            layer, first_geometry(polygon_features))
        self.plans = []
        self.fallback_direction = None

        self._build_ui()
        self._recalculate()

    # ------------------------------------------------------------------

    def _spin(self, key, default, suffix):
        box = QDoubleSpinBox()
        box.setRange(0.5, 50.0)
        box.setDecimals(2)
        box.setSingleStep(0.1)
        box.setSuffix(f"  {suffix}")
        try:
            box.setValue(float(self.settings.value(key, default)))
        except Exception:
            box.setValue(default)
        box.valueChanged.connect(self._recalculate)
        return box

    def _build_ui(self):
        self.setWindowTitle("Equalyzer – Parking bays")
        self.setMinimumWidth(480)
        layout = QVBoxLayout(self)

        size_group = QGroupBox("Bay size")
        size_form = QFormLayout(size_group)
        self.length_spin = self._spin("Equalyzer/bayLength", DEFAULT_BAY_LENGTH, "m")
        self.width_spin = self._spin("Equalyzer/bayWidth", DEFAULT_BAY_WIDTH, "m")
        self.min_length_spin = self._spin(
            "Equalyzer/minBayLength", DEFAULT_MIN_BAY_LENGTH, "m")
        self.min_width_spin = self._spin(
            "Equalyzer/minBayWidth", DEFAULT_MIN_BAY_WIDTH, "m")
        size_form.addRow("Bay length (along the car):", self.length_spin)
        size_form.addRow("Shortest acceptable length:", self.min_length_spin)
        size_form.addRow("Bay width (across the car):", self.width_spin)
        size_form.addRow("Narrowest acceptable width:", self.min_width_spin)

        self.orientation_combo = QComboBox()
        self.orientation_combo.addItem("Automatic (from the strip depth)", None)
        self.orientation_combo.addItem("Parallel parking (langs)", PARALLEL)
        self.orientation_combo.addItem("Perpendicular parking (haaks)", PERPENDICULAR)
        self.orientation_combo.currentIndexChanged.connect(self._recalculate)
        size_form.addRow("Orientation:", self.orientation_combo)
        layout.addWidget(size_group)

        output_group = QGroupBox("What to do with the result")
        output_form = QFormLayout(output_group)
        self.output_combo = QComboBox()
        self.output_combo.addItem("Collect the bays in the Split Parts layer", "collect")
        self.output_combo.addItem(
            "Replace the original in this layer with the bays", "replace")
        stored = self.settings.value("Equalyzer/bayOutput", "collect")
        index = self.output_combo.findData(stored)
        self.output_combo.setCurrentIndex(index if index >= 0 else 0)
        output_form.addRow(self.output_combo)
        layout.addWidget(output_group)

        self.summary_label = QLabel()
        self.summary_label.setWordWrap(True)
        self.summary_label.setTextFormat(Qt.TextFormat.RichText)
        layout.addWidget(self.summary_label)

        buttons = QDialogButtonBox()
        self.create_btn = buttons.addButton("Create bays", QDialogButtonBox.ButtonRole.AcceptRole)
        cancel_btn = buttons.addButton("Cancel", QDialogButtonBox.ButtonRole.RejectRole)
        self.create_btn.clicked.connect(self.accept)
        cancel_btn.clicked.connect(self.reject)
        layout.addWidget(buttons)

    # ------------------------------------------------------------------

    def _recalculate(self):
        bay_length = self.length_spin.value()
        bay_width = self.width_spin.value()
        min_length = self.min_length_spin.value()
        min_width = self.min_width_spin.value()
        orientation = self.orientation_combo.currentData()

        self.plans = []
        self.fallback_direction = None
        for feature in self.polygon_features:
            geom = feature.geometry()
            if geom is None or geom.isEmpty():
                self.plans.append((feature, None))
                continue
            strip = None
            try:
                strip = plan_strip(
                    to_work_crs(geom, self.to_work),
                    None if self.to_work is not None else self.measure,
                    bay_length=bay_length, bay_width=bay_width, orientation=orientation,
                    min_bay_length=min_length, min_bay_width=min_width,
                )
            except Exception as e:
                dbg(f"plan_strip failed for fid={feature.id()}: {e!r}")
            if strip is None:
                self.plans.append((feature, None))
                continue
            if self.fallback_direction is None:
                cut_points = strip.cut_points
                if self.from_work is not None:
                    try:
                        cut_points = [self.from_work.transform(p) for p in cut_points]
                    except Exception:
                        pass
                self.fallback_direction = cut_points
            self.plans.append((feature, strip.plan))

        self._render_summary()

    def _render_summary(self):
        lines = []
        total_bays = 0
        usable = 0
        warnings = []
        for feature, plan in self.plans[:12]:
            if plan is None:
                lines.append(f"<b>{feature.id()}</b>: could not be measured")
                continue
            lines.append(f"<b>{feature.id()}</b>: {plan.describe(self.unit_abbrev)}")
        for feature, plan in self.plans:
            if plan is None or not plan.ok:
                continue
            usable += 1
            total_bays += plan.count
            for warning in plan.warnings:
                warnings.append(f"{feature.id()}: {warning}")

        extra = len(self.plans) - 12
        if extra > 0:
            lines.append(f"… and {extra} more strip(s)")

        header = (f"<b>{usable}</b> of {len(self.plans)} strip(s) give "
                  f"<b>{total_bays}</b> bays in total.")
        body = header + "<br><br>" + "<br>".join(lines)
        if warnings:
            shown = "<br>".join(warnings[:6])
            more = "" if len(warnings) <= 6 else f"<br>… and {len(warnings) - 6} more"
            body += f"<br><br><b>Check:</b><br>{shown}{more}"
        self.summary_label.setText(body)
        self.create_btn.setEnabled(usable > 0)

    # ------------------------------------------------------------------

    def get_parameters(self):
        """Parameters in the shape the shared apply path expects."""
        self.settings.setValue("Equalyzer/bayLength", self.length_spin.value())
        self.settings.setValue("Equalyzer/bayWidth", self.width_spin.value())
        self.settings.setValue("Equalyzer/minBayLength", self.min_length_spin.value())
        self.settings.setValue("Equalyzer/minBayWidth", self.min_width_spin.value())
        choice = self.output_combo.currentData()
        self.settings.setValue("Equalyzer/bayOutput", choice)
        return {
            # Only used as a starting value; the engine takes the direction
            # from each strip's own axis.
            "direction_points": self.fallback_direction,
            "start_point": None,
            "preview_parts_by_feature": None,
            "target_value": 0,
            "precision": 3,
            "replace_in_source": choice == "replace",
            "bay_settings": {
                "bay_length": self.length_spin.value(),
                "bay_width": self.width_spin.value(),
                "min_bay_length": self.min_length_spin.value(),
                "min_bay_width": self.min_width_spin.value(),
                "orientation": self.orientation_combo.currentData(),
                "auto_direction": True,
                "measure": self.measure,
            },
        }


# ---------------------------------------------------------------------------
# Split Engine
# ---------------------------------------------------------------------------

class _SplitEngine:
    """
    Pure computation class — no UI.  Given all parameters, computes the
    split geometries.
    """

    def __init__(self, layer, polygon_features, da, project_unit, unit_abbrev,
                 crs_area_unit, direction_points, start_point, mode, target_value,
                 precision=3, bay_settings=None):
        self.layer = layer
        self.polygon_features = polygon_features
        self.da = da
        self.project_unit = project_unit
        self.unit_abbrev = unit_abbrev
        self.crs_area_unit = crs_area_unit
        self.direction_points = direction_points   # [pt_a, pt_b] in layer CRS
        self.start_point = start_point             # QgsPointXY in layer CRS or None
        self.mode = mode
        self.target_value = target_value           # area value or num_parts
        try:
            self.precision = max(1, min(5, int(precision)))
        except Exception:
            self.precision = 3
        self.fallback_messages = []
        self._current_total_area = 0.0
        self.bay_settings = dict(bay_settings or {})
        # In parking-bay mode every strip gets the direction of its own axis,
        # so a whole selection can be cut in one go.
        self.auto_direction = bool(
            self.bay_settings.get("auto_direction", mode == "bays")
        )
        self.bay_plans = {}          # fid -> BayPlan, for reporting
        self._last_strip = None      # StripPlan of the strip measured last

        # Derived: angles from the user-drawn direction line in layer CRS
        pt_a, pt_b = direction_points
        dx = pt_b.x() - pt_a.x()
        dy = pt_b.y() - pt_a.y()
        if math.hypot(dx, dy) < 1e-9:
            raise ValueError("Direction line is too short. Please draw two distinct points.")

        # User-drawn line is the cut direction reference; cuts are parallel to it.
        self.direction_line_angle_deg = math.degrees(math.atan2(dy, dx))
        self.cut_line_angle_deg = self.direction_line_angle_deg

        # Work frame for layers whose coordinates are not ground metres. The
        # cut direction has to be expressed in that frame too: an angle
        # measured in degrees is not the same angle in metres.
        self.to_work, self.from_work, work_crs = metric_work_transforms(
            layer, first_geometry(polygon_features))
        self.work_da = None
        self.work_cut_angle_deg = None
        if work_crs is not None:
            self.work_da = QgsDistanceArea()
            self.work_da.setSourceCrs(work_crs, QgsProject.instance().transformContext())
            try:
                a = self.to_work.transform(QgsPointXY(pt_a.x(), pt_a.y()))
                b = self.to_work.transform(QgsPointXY(pt_b.x(), pt_b.y()))
                self.work_cut_angle_deg = math.degrees(math.atan2(b.y() - a.y(), b.x() - a.x()))
                dbg(f"working in {work_crs.authid()} because {layer.crs().authid()} "
                    "coordinates are not ground metres")
            except Exception as e:
                # Without the direction in the work frame the cuts would come
                # out skewed there; stay in the layer frame instead.
                dbg(f"could not express the direction in the work frame: {e!r}")
                self.to_work = self.from_work = self.work_da = None

    # ------------------------------------------------------------------
    # Public
    # ------------------------------------------------------------------

    def compute_parts_by_feature(self):
        """Return list of tuples: (source_feature, [QgsGeometry parts])."""
        parts_by_feature = []
        _dbg_counters.clear()
        dbg(f"compute_parts_by_feature: {len(self.polygon_features)} feature(s), "
            f"mode={self.mode}, target_value={self.target_value}, "
            f"cut_angle={getattr(self, 'cut_line_angle_deg', None)}")
        for feature in self.polygon_features:
            fid = feature.id()
            source_geom = feature.geometry()
            if source_geom is None:
                dbg(f"  fid={fid}: SKIPPED - no geometry")
                continue
            geom = QgsGeometry(source_geom)
            if geom.isEmpty():
                dbg(f"  fid={fid}: SKIPPED - empty geometry")
                continue
            dbg(f"  fid={fid}: wkbType={geom.wkbType()}")
            try:
                if not geom.isGeosValid():
                    dbg(f"  fid={fid}: geometry invalid, running makeValid()")
                    geom = geom.makeValid()
            except Exception as e:
                dbg(f"  fid={fid}: makeValid() raised {e!r}")
            if geom.isEmpty():
                dbg(f"  fid={fid}: SKIPPED - empty after makeValid()")
                continue
            try:
                if not geom.isGeosValid():
                    dbg(f"  fid={fid}: SKIPPED - still not GEOS-valid after makeValid()")
                    continue
            except Exception as e:
                dbg(f"  fid={fid}: isGeosValid() raised {e!r}")
            total_area = self.da.measureArea(geom)
            self._current_total_area = total_area
            dbg(f"  fid={fid}: total_area={total_area!r} "
                f"(ellipsoid={self.da.willUseEllipsoid()})")
            if total_area <= 0:
                dbg(f"  fid={fid}: SKIPPED - measured area <= 0")
                continue

            plan = None
            if self.auto_direction or self.mode == "bays":
                plan = self._measure_strip(feature, to_work_crs(geom, self.to_work))

            if self.mode == "bays" and plan is not None and plan.ok and plan.rows == 2:
                parts = self._split_double_row(feature, geom)
                if parts:
                    parts_by_feature.append((feature, parts))
                continue

            if self.mode == "bays" and plan is not None and plan.ok and plan.curve is not None:
                parts = self._split_along_curve(feature, plan)
                if parts:
                    parts_by_feature.append((feature, parts))
                    continue
                self._record_fallback(
                    f"Feature {fid}: could not be cut along its curve, so it was cut "
                    f"straight; check the bays at the ends."
                )

            if self.mode == "area":
                target_area = self._input_area_to_da_units(self.target_value)
                if target_area <= 0:
                    raise ValueError("Target area must be positive.")
                if target_area >= total_area * 0.999:
                    # Target area >= polygon area → return whole polygon
                    parts_by_feature.append((feature, [geom]))
                    continue
            else:
                if self.mode == "bays":
                    if plan is None or not plan.ok:
                        dbg(f"  fid={fid}: SKIPPED - no usable bay plan")
                        continue
                    num_parts = plan.count
                else:
                    num_parts = int(self.target_value)
                if num_parts <= 1:
                    parts_by_feature.append((feature, [geom]))
                    continue
                target_area = total_area / num_parts

            parts = self._cut_and_clean(fid, geom, num_parts, target_area)
            if parts:
                parts_by_feature.append((feature, parts))

        return parts_by_feature

    def _cut_and_clean(self, fid, geom, num_parts, target_area):
        """Split one polygon and drop numerical dust; the parts in layer CRS."""
        sweep_from_low = self._should_sweep_from_low(geom)

        dbg(f"  fid={fid}: target_area={target_area!r}, sweep_from_low={sweep_from_low}")
        if self.mode in ("count", "bays"):
            parts = self._split_in_work_frame(geom, num_parts, sweep_from_low)
        else:
            parts = self._split_geom_connected_area(geom, target_area, sweep_from_low)
        dbg(f"  fid={fid}: splitter returned {len(parts or [])} part(s)")
        return self._tidy_parts(fid, parts)

    def _tidy_parts(self, fid, parts):
        """Clean the parts, take multiparts apart and drop numerical dust."""
        parts = [self._clean_geometry(p) for p in parts if p is not None and not p.isEmpty()]
        dbg(f"  fid={fid}: {len(parts)} part(s) after cleaning")
        parts = self._decompose_multiparts(parts)
        dbg(f"  fid={fid}: {len(parts)} part(s) after multipart decomposition")
        areas = [self.da.measureArea(p) for p in parts]
        parts = [p for p, a in zip(parts, areas) if a > self._tiny_area()]
        dbg(f"  fid={fid}: {len(parts)} part(s) after the dust filter "
            f"(> {self._tiny_area():.6g}); "
            f"areas={[round(a, 6) for a in areas[:10]]}")
        return parts

    def _split_along_curve(self, feature, plan):
        """Bays of a curved strip, dividers square to the kerb all along it.

        The strip was measured along its two long sides (parking.fan_bays);
        the bays are cut in the frame it was measured in and brought back to
        the layer. Returns [] when that does not work out, so the caller can
        cut straight instead.
        """
        fid = feature.id()
        strip = self._last_strip
        try:
            bays = fan_cut(strip.shape if strip is not None else None, plan.count)
        except Exception as e:
            dbg(f"  fid={fid}: fan_cut raised {e!r}")
            bays = None
        if not bays:
            return []
        dbg(f"  fid={fid}: cut along the curve into {len(bays)} bay(s)")
        return self._tidy_parts(fid, [to_work_crs(bay, self.from_work) for bay in bays])

    def _split_double_row(self, feature, geom):
        """Bays of a double row: halve it along the kerb, then plan each half.

        Each half is measured on its own, so its own slanted ends and its own
        length decide its bays; the two rows need not hold the same number.
        """
        fid = feature.id()
        strip = self._last_strip
        halves = None
        if strip is not None:
            try:
                halves = split_rows(to_work_crs(geom, self.to_work), strip.shape)
            except Exception as e:
                dbg(f"  fid={fid}: split_rows raised {e!r}")
        if not halves:
            self._record_fallback(
                f"Feature {fid}: the double row could not be halved, so it was skipped."
            )
            return []

        parts = []
        for number, half_work in enumerate(halves, 1):
            half = to_work_crs(half_work, self.from_work)
            plan = self._measure_strip(feature, half_work)
            if plan is None or not plan.ok:
                self._record_fallback(
                    f"Feature {fid}: row {number} has no usable bay plan, so it was "
                    f"kept whole."
                )
                parts.append(half)
                continue
            area = self.da.measureArea(half)
            self._current_total_area = area
            if plan.count <= 1 or area <= 0:
                parts.append(half)
                continue
            parts.extend(self._cut_and_clean(fid, half, plan.count, area / plan.count))
        return parts

    def _use_strip_direction(self, cut_points):
        """Cut this strip along `cut_points`, which are in the frame the strip
        was measured in: the work frame when there is one, else the layer."""
        pt_a, pt_b = cut_points
        dx = pt_b.x() - pt_a.x()
        dy = pt_b.y() - pt_a.y()
        if math.hypot(dx, dy) < 1e-12:
            return False
        angle = math.degrees(math.atan2(dy, dx))
        if self.to_work is not None:
            self.work_cut_angle_deg = angle
        else:
            self.direction_line_angle_deg = angle
            self.cut_line_angle_deg = angle
        return True

    def _measure_strip(self, feature, geom):
        """Set this feature's cut direction and, in bay mode, plan its bays."""
        fid = feature.id()
        strip = None
        self._last_strip = None
        try:
            measure = None if self.to_work is not None else self.bay_settings.get("measure")
            strip = plan_strip(
                geom, measure,
                bay_length=self.bay_settings.get("bay_length", DEFAULT_BAY_LENGTH),
                bay_width=self.bay_settings.get("bay_width", DEFAULT_BAY_WIDTH),
                orientation=self.bay_settings.get("orientation"),
                min_bay_length=self.bay_settings.get("min_bay_length", DEFAULT_MIN_BAY_LENGTH),
                min_bay_width=self.bay_settings.get("min_bay_width", DEFAULT_MIN_BAY_WIDTH),
            )
        except Exception as e:
            dbg(f"  fid={fid}: plan_strip raised {e!r}")

        if strip is None:
            self._record_fallback(
                f"Feature {fid}: could not measure the strip; the drawn "
                "direction was used instead."
            )
            return None

        self._last_strip = strip
        shape = strip.shape
        dbg(f"  fid={fid}: strip {shape.length:.2f} x {shape.depth:.2f} m, "
            f"fit={shape.fit if shape.fit is None else round(shape.fit, 3)}, "
            f"ends {shape.slant:.1f}deg from square, "
            f"cut direction {axis_angle_degrees(strip.cut_points):.2f}deg")
        if self.auto_direction and not self._use_strip_direction(strip.cut_points):
            self._record_fallback(
                f"Feature {fid}: strip is too small to take a direction from."
            )

        if self.mode != "bays":
            return None

        plan = strip.plan
        self.bay_plans[fid] = plan
        dbg(f"  fid={fid}: {plan.describe()}")
        for warning in plan.warnings:
            self._record_fallback(f"Feature {fid}: {warning}")
        return plan

    def _tiny_area(self):
        """Numerical-dust threshold, relative to the polygon being split.

        Never use an absolute value here: measureArea() returns square metres
        on the ellipsoid but square CRS units otherwise, and in a geographic
        CRS one square degree is some 10^10 square metres.
        """
        return max(self._current_total_area, 0.0) * 1e-9

    def _split_in_work_frame(self, geom, num_parts, sweep_from_low):
        """Split in a metric frame, then bring the parts back to the layer CRS.

        While this runs, self.da measures planar metres in the work frame, so
        every area test inside the splitting code stays in one unit system.
        """
        if self.to_work is None:
            return self._split_equal_parts(geom, num_parts, sweep_from_low)

        work_geom = to_work_crs(geom, self.to_work)
        saved = (self.da, self._current_total_area, self.cut_line_angle_deg)
        if self.work_da is not None:
            self.da = self.work_da
        if self.work_cut_angle_deg is not None:
            self.cut_line_angle_deg = self.work_cut_angle_deg
        self._current_total_area = work_geom.area()
        try:
            parts = self._split_equal_parts(work_geom, num_parts, sweep_from_low)
        finally:
            self.da, self._current_total_area, self.cut_line_angle_deg = saved

        return [to_work_crs(part, self.from_work) for part in parts]

    def _split_equal_parts(self, geom, num_parts, sweep_from_low):
        """Count mode: exact parallel slices of equal area.

        The cumulative-area profile gives the cut positions in closed form, so
        the parts are equal to within rounding.  The connected partitioner is
        only used when exact slices would fall apart into separate pieces,
        which happens on polygons that are concave across the cut direction.
        """
        try:
            result = split_into_equal_parts(
                geom, num_parts, self.cut_line_angle_deg,
                self.da.measureArea, sweep_from_low=sweep_from_low,
            )
        except Exception as e:
            dbg(f"    exact slicing raised {e!r}")
            self._record_fallback(
                f"Exact slicing was not possible ({e}); the connected "
                "partitioner was used, so the areas are approximate."
            )
            return self._split_geom_connected_count(geom, num_parts, sweep_from_low)

        dbg(f"    exact slicing: {result.summary()}")

        if result.disconnected:
            self._record_fallback(
                f"{len(result.disconnected)} of {num_parts} parts would consist of "
                "several separate pieces in this cut direction, so the connected "
                "partitioner was used and the areas are approximate. Rotating the "
                "direction line often avoids this."
            )
            return self._split_geom_connected_count(geom, num_parts, sweep_from_low)

        if result.max_deviation > 1e-4:
            self._record_fallback(
                f"Largest deviation from the equal share: "
                f"{result.max_deviation * 100.0:.3f}%."
            )
        return result.parts

    def _input_area_to_da_units(self, value):
        """Convert user-entered area (in project display units) to da.measureArea() units."""
        if self.da.willUseEllipsoid():
            # da.measureArea returns sq metres
            return QgsUnitTypes.fromUnitToUnitFactor(
                self.project_unit, AREA_SQUARE_METERS
            ) * value
        else:
            return QgsUnitTypes.fromUnitToUnitFactor(
                self.project_unit, self.crs_area_unit
            ) * value

    def _should_sweep_from_low(self, geom):
        """
        Determine whether to sweep from the low end (yMin in rotated space)
        or the high end (yMax in rotated space).

        The drawn line defines the cut direction.
        Cuts are parallel to the drawn line.

        If a start_point was provided, we project it onto the sweep axis in
        rotated space and start from whichever end it is closer to.

        Default (no start_point): sweep from low (left/bottom).
        """
        if self.start_point is None:
            return True  # default: sweep from low end

        center = geom.boundingBox().center()
        # Rotate the start_point into the polygon's rotated frame
        # QgsGeometry.rotate uses clockwise-positive degrees. To align cut lines
        # with X axis, rotate by +cut_line_angle.
        rot_angle = self.cut_line_angle_deg
        rot_start = self._rotate_point(self.start_point, center, rot_angle)

        # Get the rotated bounding box
        rotated_geom = QgsGeometry(geom)
        rotated_geom.rotate(rot_angle, center)
        bbox = rotated_geom.boundingBox()

        mid_y = (bbox.yMinimum() + bbox.yMaximum()) / 2.0
        # If the rotated start point is below the midline → sweep from low
        return rot_start.y() <= mid_y

    def _rotate_point(self, point, center, angle_deg):
        """Rotate point using QGIS geometry rotation semantics."""
        g = QgsGeometry.fromPointXY(point)
        g.rotate(angle_deg, center)
        return g.asPoint()

    def _split_geom(self, geom, target_area, sweep_from_low):
        """
        Split geom into parts of approximately target_area each.

        Cut lines are parallel to the user-drawn direction line.
        We rotate the geometry so cut lines are horizontal,
        then sweep vertically (binary search on Y).

        sweep_from_low=True  → start from yMinimum, cut upward
        sweep_from_low=False → start from yMaximum, cut downward
        """
        parts = []
        remaining = QgsGeometry(geom)
        center = geom.boundingBox().center()
        # QgsGeometry.rotate is clockwise-positive.
        # Rotate by +cut angle so desired cut direction becomes horizontal.
        rot_angle = self.cut_line_angle_deg

        max_iterations = 500  # safety cap
        iteration = 0
        tried_sweep_flip = False

        while iteration < max_iterations:
            iteration += 1
            remaining_area = self.da.measureArea(remaining)
            if remaining_area < target_area * 0.01:
                break

            # Stop rule differs by mode.
            # - count mode: keep practical 1.5× threshold for last piece
            # - area mode: use tighter threshold to avoid stopping too early
            if self.mode in ("count", "bays"):
                if remaining_area <= target_area * 1.5:
                    parts.append(remaining)
                    remaining = QgsGeometry()
                    break
            else:
                if remaining_area <= target_area * 1.05:
                    parts.append(remaining)
                    remaining = QgsGeometry()
                    break

            # Rotate remaining geometry
            rotated = QgsGeometry(remaining)
            rotated.rotate(rot_angle, center)
            bbox = rotated.boundingBox()

            # Binary search for the Y cut position
            best_y = self._binary_search_y(
                rotated, bbox, target_area, sweep_from_low, n_iter=50
            )

            # Build the clip rectangle in rotated space
            if sweep_from_low:
                clip_rect = QgsRectangle(
                    bbox.xMinimum() - 1, bbox.yMinimum() - 1,
                    bbox.xMaximum() + 1, best_y
                )
            else:
                clip_rect = QgsRectangle(
                    bbox.xMinimum() - 1, best_y,
                    bbox.xMaximum() + 1, bbox.yMaximum() + 1
                )

            clip_geom = QgsGeometry.fromRect(clip_rect)
            # Rotate clip back to original space
            clip_geom.rotate(-rot_angle, center)

            # Intersect and difference
            new_part = remaining.intersection(clip_geom)
            new_part = self._clean_geometry(new_part)
            leftover = remaining.difference(clip_geom)
            leftover = self._clean_geometry(leftover)

            new_part_area = self.da.measureArea(new_part)
            if new_part.isEmpty() or new_part_area < target_area * 0.01:
                # Direction-dependent robustness: one retry with opposite sweep.
                if self.mode == "area" and not tried_sweep_flip:
                    sweep_from_low = not sweep_from_low
                    tried_sweep_flip = True
                    continue
                # Something went wrong; keep the remainder as-is
                parts.append(remaining)
                remaining = QgsGeometry()
                break

            parts.append(new_part)
            remaining = leftover

            if remaining.isEmpty():
                break

        # Handle any leftover
        if not remaining.isEmpty():
            leftover_area = self.da.measureArea(remaining)
            if leftover_area > self._tiny_area():
                if parts and leftover_area < target_area * 0.5:
                    # Merge tiny leftover into last part
                    parts[-1] = parts[-1].combine(remaining)
                else:
                    parts.append(remaining)

        return parts

    def _record_fallback(self, message):
        if message not in self.fallback_messages:
            self.fallback_messages.append(message)

    def _strict_area_tolerance(self, target_area, total_area=None):
        try:
            scale = max(abs(float(target_area)), 1.0)
        except Exception:
            scale = 1.0
        return max(scale * 1e-12, 1e-6)

    def _split_geom_strict_area(self, geom, target_area, sweep_from_low):
        """Split by repeated exact straight cuts without strip fragmentation."""
        if geom is None or geom.isEmpty():
            return []

        total_area = self.da.measureArea(geom)
        if total_area <= 0 or target_area <= 0:
            return []
        if target_area >= total_area * 0.999:
            return [geom]

        tol = self._strict_area_tolerance(target_area, total_area)
        parts = []
        remaining = QgsGeometry(geom)
        guard = 0
        max_parts = 10000

        while guard < max_parts:
            remaining_area = self.da.measureArea(remaining)
            if remaining_area <= tol:
                break
            if remaining_area <= target_area + tol:
                parts.append(remaining)
                break

            split = self._strict_split_one_part(
                remaining, target_area, sweep_from_low, remaining_area
            )
            if split is None:
                return None

            new_part, remaining = split
            if new_part is None or new_part.isEmpty() or remaining is None or remaining.isEmpty():
                return None

            parts.append(new_part)
            guard += 1

        if guard >= max_parts:
            return None

        return parts if parts else [geom]

    def _split_geom_strict_count(self, geom, num_parts, sweep_from_low):
        """Split into equal-count parts by exact straight cuts."""
        if geom is None or geom.isEmpty():
            return []
        if num_parts <= 1:
            return [geom]

        total_area = self.da.measureArea(geom)
        if total_area <= 0:
            return []

        target_area = total_area / float(num_parts)
        tol = self._strict_area_tolerance(target_area, total_area)
        parts = []
        remaining = QgsGeometry(geom)

        for _idx in range(num_parts - 1):
            remaining_area = self.da.measureArea(remaining)
            if remaining_area <= target_area + tol:
                return None

            split = self._strict_split_one_part(
                remaining, target_area, sweep_from_low, remaining_area
            )
            if split is None:
                return None

            new_part, remaining = split
            if new_part is None or new_part.isEmpty() or remaining is None or remaining.isEmpty():
                return None
            parts.append(new_part)

        if remaining is None or remaining.isEmpty():
            return None
        parts.append(remaining)
        return parts if len(parts) == num_parts else None

    def _strict_split_one_part(self, geom, target_area, sweep_from_low, total_area=None):
        """Find one exact cut and return (target_side, remainder), or None."""
        if geom is None or geom.isEmpty() or target_area <= 0:
            return None

        measured_total = total_area if total_area is not None else self.da.measureArea(geom)
        if measured_total <= target_area:
            return None

        center = geom.boundingBox().center()
        rot_angle = self.cut_line_angle_deg
        rotated = QgsGeometry(geom)
        rotated.rotate(rot_angle, center)
        bbox = rotated.boundingBox()
        if bbox.yMaximum() - bbox.yMinimum() <= 1e-12:
            return None

        low = bbox.yMinimum()
        high = bbox.yMaximum()
        tol = self._strict_area_tolerance(target_area, measured_total)
        n_iter = 70 + (self.precision * 20)
        best = None
        best_err = None

        for _ in range(n_iter):
            mid = (low + high) / 2.0
            evaluated = self._evaluate_strict_cut_at_y(
                geom, center, rot_angle, bbox, mid, sweep_from_low
            )

            if evaluated is None:
                side_area = self._temporary_clip_area_at_y(
                    geom, center, rot_angle, bbox, mid, sweep_from_low
                )
                strict_ok = False
                target_side = None
                remainder = None
            else:
                target_side, remainder, side_area, strict_ok = evaluated

            if side_area is None:
                return None

            if strict_ok:
                err = abs(side_area - target_area)
                if best is None or err < best_err:
                    best = (target_side, remainder)
                    best_err = err

            if side_area < target_area:
                if sweep_from_low:
                    low = mid
                else:
                    high = mid
            else:
                if sweep_from_low:
                    high = mid
                else:
                    low = mid

        if best is None or best_err is None or best_err > tol:
            return None

        part, remainder = best
        if abs(self.da.measureArea(part) - target_area) > tol:
            return None
        if remainder is None or remainder.isEmpty() or self.da.measureArea(remainder) <= tol:
            return None

        return QgsGeometry(part), QgsGeometry(remainder)

    def _evaluate_strict_cut_at_y(self, geom, center, rot_angle, bbox, y, sweep_from_low):
        pieces = self._split_geometry_by_rotated_y_line(geom, center, rot_angle, bbox, y)
        if not pieces or len(pieces) < 2:
            return None

        target_group = []
        other_group = []
        for piece in pieces:
            if piece is None or piece.isEmpty():
                continue
            cy = self._rotated_geom_center_y(piece, center, rot_angle)
            if sweep_from_low:
                goes_to_target = cy <= y
            else:
                goes_to_target = cy >= y
            if goes_to_target:
                target_group.append(piece)
            else:
                other_group.append(piece)

        if not target_group or not other_group:
            return None

        side_area = sum(self.da.measureArea(g) for g in target_group)
        strict_ok = (
            len(target_group) == 1 and
            len(other_group) == 1 and
            self._is_strict_split_piece(target_group[0]) and
            self._is_strict_split_piece(other_group[0])
        )

        target_side = QgsGeometry(target_group[0]) if strict_ok else None
        remainder = QgsGeometry(other_group[0]) if strict_ok else None
        return target_side, remainder, side_area, strict_ok

    def _split_geometry_by_rotated_y_line(self, geom, center, rot_angle, bbox, y):
        width = max(1e-9, bbox.xMaximum() - bbox.xMinimum())
        height = max(1e-9, bbox.yMaximum() - bbox.yMinimum())
        margin = max(width, height, 1.0) * 4.0

        p1_rot = QgsPointXY(bbox.xMinimum() - margin, y)
        p2_rot = QgsPointXY(bbox.xMaximum() + margin, y)
        p1 = self._rotate_point(p1_rot, center, -rot_angle)
        p2 = self._rotate_point(p2_rot, center, -rot_angle)

        split_geom = QgsGeometry(geom)
        result = self._call_split_geometry(split_geom, p1, p2)
        if result is None:
            return []

        if not isinstance(result, tuple) or len(result) < 2:
            return []
        if not self._split_result_is_success(result[0]):
            return []

        new_geoms = result[1] or []
        pieces = [QgsGeometry(split_geom)]
        for new_geom in new_geoms:
            try:
                pieces.append(QgsGeometry(new_geom))
            except Exception:
                pass

        min_area = self.da.measureArea(geom) * 1e-12
        return [
            p for p in pieces
            if p is not None and not p.isEmpty() and self.da.measureArea(p) > min_area
        ]

    def _call_split_geometry(self, geom, p1, p2):
        """Call splitGeometry across QGIS 3/4 point overload differences."""
        attempts = []
        try:
            attempts.append([QgsPoint(p1.x(), p1.y()), QgsPoint(p2.x(), p2.y())])
        except Exception:
            pass
        try:
            attempts.append([QgsPointXY(p1), QgsPointXY(p2)])
        except Exception:
            try:
                attempts.append([QgsPointXY(p1.x(), p1.y()), QgsPointXY(p2.x(), p2.y())])
            except Exception:
                pass

        errors = []
        for split_line in attempts:
            kind = type(split_line[0]).__name__ if split_line else "empty"
            for args in ((split_line, False), (split_line, False, True)):
                try:
                    return geom.splitGeometry(*args)
                except Exception as e:
                    errors.append(f"{kind}/{len(args)} args: {e!r}")
        dbg_limited("splitGeometry", 3,
                    "splitGeometry failed for every overload: " + " | ".join(errors))
        return None

    def _split_result_is_success(self, result_code):
        try:
            if result_code == Qgis.GeometryOperationResult.Success:
                return True
        except Exception:
            pass
        try:
            return int(result_code) == 0
        except Exception:
            return str(result_code).endswith("Success")

    def _rotated_geom_center_y(self, geom, center, rot_angle):
        rotated = QgsGeometry(geom)
        rotated.rotate(rot_angle, center)
        return rotated.boundingBox().center().y()

    def _is_strict_split_piece(self, geom):
        if geom is None or geom.isEmpty():
            return False
        flat = QgsWkbTypes.flatType(geom.wkbType())
        if flat == WKB_POLYGON:
            return self.da.measureArea(geom) > self._tiny_area()
        if flat == WKB_MULTIPOLYGON:
            try:
                return len(geom.asMultiPolygon()) == 1 and self.da.measureArea(geom) > self._tiny_area()
            except Exception:
                return False
        return False

    def _temporary_clip_area_at_y(self, geom, center, rot_angle, bbox, y, sweep_from_low):
        if sweep_from_low:
            rect = QgsRectangle(
                bbox.xMinimum() - 1.0, bbox.yMinimum() - 1.0,
                bbox.xMaximum() + 1.0, y
            )
        else:
            rect = QgsRectangle(
                bbox.xMinimum() - 1.0, y,
                bbox.xMaximum() + 1.0, bbox.yMaximum() + 1.0
            )
        try:
            clip_geom = QgsGeometry.fromRect(rect)
            clip_geom.rotate(-rot_angle, center)
            clipped = geom.intersection(clip_geom)
            return self.da.measureArea(clipped) if clipped and not clipped.isEmpty() else 0.0
        except Exception:
            return None

    def _split_geom_connected_area(self, geom, target_area, sweep_from_low):
        """Target-area mode.

        This mode is deliberately different from count mode.  If the user asks
        for 40 000 m² pieces from a 135 000 m² polygon, the expected result is
        roughly 40 000 + 40 000 + 40 000 + 15 000 m².

        The preferred path repeatedly makes exact straight cuts using
        QgsGeometry.splitGeometry(), which preserves the original boundary
        except at real cut intersections.  If those cuts cannot keep both sides
        as single connected polygons, this falls back to the connected graph
        partition with explicit target weights:
          [target, target, ..., final remainder].
        """
        if geom is None or geom.isEmpty():
            return []

        total_area = self.da.measureArea(geom)
        if total_area <= 0 or target_area <= 0:
            return []
        if target_area >= total_area * 0.999:
            return [geom]

        strict = self._split_geom_strict_area(geom, target_area, sweep_from_low)
        dbg(f"    strict area split -> {None if strict is None else len(strict)}")
        if strict is not None:
            return strict

        self._record_fallback(
            "Strict straight-cut splitting was not possible for at least one polygon; "
            "the connected fallback was used and may add short boundary segments."
        )

        full_count = int(math.floor(total_area / target_area))
        remainder = total_area - (full_count * target_area)

        if full_count <= 0:
            return [geom]

        # Avoid creating a nearly-zero final remainder.  In that case the small
        # surplus is intentionally absorbed into the last full target part.
        min_remainder = max(target_area * 0.03, total_area * 1e-7)
        target_areas = [float(target_area)] * full_count
        if remainder > min_remainder:
            target_areas.append(float(remainder))
        else:
            target_areas[-1] += float(remainder)

        if len(target_areas) <= 1:
            return [geom]

        weighted = self._split_geom_connected_weighted(geom, target_areas, sweep_from_low)
        if weighted and len(weighted) == len(target_areas):
            return weighted

        # Last resort: keep the old target-area sweep, but collapse numerical
        # dust into adjacent parts so target-area mode never emits pointless
        # tiny intermediate features.
        fallback = self._split_geom(geom, target_area, sweep_from_low)
        return self._cleanup_area_mode_fallback(fallback, target_area, total_area)

    def _cleanup_area_mode_fallback(self, parts, target_area, total_area):
        clean = []
        tiny_limit = max(target_area * 0.20, total_area * 1e-7)
        for part in parts:
            if part is None or part.isEmpty():
                continue
            singles = self._decompose_multiparts([self._clean_geometry(part)])
            for g in singles:
                if g is None or g.isEmpty():
                    continue
                area = self.da.measureArea(g)
                if area <= tiny_limit and clean:
                    clean[-1] = self._clean_geometry(clean[-1].combine(g))
                else:
                    clean.append(g)
        if len(clean) >= 2 and self.da.measureArea(clean[-1]) <= tiny_limit:
            clean[-2] = self._clean_geometry(clean[-2].combine(clean[-1]))
            clean = clean[:-1]
        return clean

    def _split_geom_connected_weighted(self, geom, target_areas, sweep_from_low):
        """Split a polygon into connected parts with per-region target areas."""
        if geom is None or geom.isEmpty():
            return []
        if not target_areas:
            return []
        if len(target_areas) == 1:
            return [geom]

        total_area = self.da.measureArea(geom)
        if total_area <= 0:
            return []

        # Normalise targets to exactly the measured area.  This prevents the
        # weighted quality score from chasing a rounding discrepancy.
        target_sum = sum(float(v) for v in target_areas)
        if target_sum <= 0:
            return []
        scale = total_area / target_sum
        targets = [float(v) * scale for v in target_areas]
        num_parts = len(targets)
        smallest_target = max(min(targets), 1e-9)

        center = geom.boundingBox().center()
        rot_angle = self.cut_line_angle_deg
        rotated = QgsGeometry(geom)
        rotated.rotate(rot_angle, center)
        rotated = self._clean_geometry(rotated)
        if rotated.isEmpty():
            return []

        candidates = []
        max_candidates = max(4, min(16, 4 + self.precision * 3))
        for step_factor in self._precision_step_factors():
            # Use the smallest target as the graph scale so the final remainder
            # can still be represented by enough cells.
            nodes, adjacency = self._build_strip_fragment_graph(rotated, smallest_target, step_factor)
            if not nodes or len(nodes) < num_parts:
                continue
            for seed_offset in self._precision_seed_offsets():
                parts_try = self._partition_nodes_into_weighted_regions(
                    nodes, adjacency, targets, sweep_from_low, seed_offset
                )
                if len(parts_try) != num_parts:
                    continue
                quality = self._weighted_partition_quality(parts_try, targets)
                candidates.append((quality, parts_try))
                candidates.sort(key=lambda item: item[0])
                if len(candidates) > max_candidates:
                    candidates = candidates[:max_candidates]

        if not candidates:
            return []

        best_candidate = None
        for quality, parts_try in candidates:
            polished = self._polish_adjacent_parts_weighted(parts_try, targets, sweep_from_low)
            polished_quality = self._weighted_partition_quality(polished, targets)
            candidate = (polished_quality, polished)
            if best_candidate is None or candidate[0] < best_candidate[0]:
                best_candidate = candidate

        parts_rot = best_candidate[1]
        out_parts = []
        for g in parts_rot:
            if g is None or g.isEmpty():
                continue
            back = QgsGeometry(g)
            back.rotate(-rot_angle, center)
            back = self._clean_geometry(back)
            single_parts = self._decompose_multiparts([back])
            if len(single_parts) != 1:
                if single_parts:
                    back = max(single_parts, key=lambda gg: self.da.measureArea(gg))
                else:
                    continue
            else:
                back = single_parts[0]
            out_parts.append(back)

        return out_parts

    def _split_geom_connected_count(self, geom, num_parts, sweep_from_low):
        """Split a polygon into exactly num_parts connected parts using a graph
        partition built from thin strip fragments in the rotated frame."""
        if geom is None or geom.isEmpty() or num_parts <= 1:
            return [geom] if geom and not geom.isEmpty() else []

        total_area = self.da.measureArea(geom)
        if total_area <= 0:
            return []
        target_area = total_area / float(num_parts)

        strict = self._split_geom_strict_count(geom, num_parts, sweep_from_low)
        dbg(f"    strict count split -> {None if strict is None else len(strict)}")
        if strict is not None:
            return strict

        self._record_fallback(
            "Strict straight-cut splitting was not possible for at least one polygon; "
            "the connected fallback was used and may add short boundary segments."
        )

        center = geom.boundingBox().center()
        rot_angle = self.cut_line_angle_deg
        rotated = QgsGeometry(geom)
        rotated.rotate(rot_angle, center)
        rotated = self._clean_geometry(rotated)
        if rotated.isEmpty():
            return []

        # Try several strip resolutions and keep a short list of the best
        # exact-count connected candidates.  Finer is not always better on
        # narrow-neck concave polygons, so quality must be measured instead
        # of assumed.  The best candidates are then polished by exact pairwise
        # re-splitting of neighbouring regions.
        candidates = []
        max_candidates = max(3, min(12, 3 + self.precision * 2))
        for step_factor in self._precision_step_factors():
            nodes, adjacency = self._build_strip_fragment_graph(rotated, target_area, step_factor)
            if not nodes or len(nodes) < num_parts:
                continue
            for seed_offset in self._precision_seed_offsets():
                parts_try = self._partition_nodes_into_regions(
                    nodes, adjacency, num_parts, sweep_from_low, seed_offset
                )
                if len(parts_try) != num_parts:
                    continue
                quality = self._partition_quality(parts_try, target_area)
                candidates.append((quality, parts_try))
                candidates.sort(key=lambda item: item[0])
                if len(candidates) > max_candidates:
                    candidates = candidates[:max_candidates]

        if not candidates:
            # Last resort: legacy splitter.
            return self._split_geom(geom, target_area, sweep_from_low)

        best_candidate = None
        for quality, parts_try in candidates:
            polished = self._polish_adjacent_parts_exact(parts_try, target_area, sweep_from_low)
            polished_quality = self._partition_quality(polished, target_area)
            candidate = (polished_quality, polished)
            if best_candidate is None or candidate[0] < best_candidate[0]:
                best_candidate = candidate

        parts_rot = best_candidate[1]

        out_parts = []
        for g in parts_rot:
            back = QgsGeometry(g)
            back.rotate(-rot_angle, center)
            back = self._clean_geometry(back)
            single_parts = self._decompose_multiparts([back])
            if len(single_parts) != 1:
                # if numerical artifacts create a multipart, keep the largest
                if single_parts:
                    back = max(single_parts, key=lambda gg: self.da.measureArea(gg))
                else:
                    continue
            else:
                back = single_parts[0]
            out_parts.append(back)

        return out_parts

    def _polish_adjacent_parts_exact(self, parts, target_area, sweep_from_low):
        """Improve area balance by re-splitting adjacent connected regions.

        The graph partition guarantees connectivity but its area precision is
        limited by whole strip-fragment moves.  This polishing pass takes each
        neighbouring pair, unions it, and uses a binary-search horizontal cut
        in the already-rotated coordinate frame to give one side an exact
        target area.  The pair is accepted only if both resulting pieces remain
        single connected polygons and the area error decreases.
        """
        if not parts or len(parts) < 2:
            return parts

        parts = [QgsGeometry(p) for p in parts if p is not None and not p.isEmpty()]
        if len(parts) < 2:
            return parts

        # Keep a stable sweep order.  This is important because only adjacent
        # pieces are pair-polished.
        parts = self._sort_rotated_parts_by_sweep(parts, sweep_from_low)

        passes = 1 + (self.precision * 2)
        if self.precision >= 4:
            passes += 4
        if self.precision >= 5:
            passes += 6

        min_improvement = target_area * 1e-5
        for pass_idx in range(passes):
            changed = False
            # Alternate directions: forward makes the lower/earlier side exact;
            # backward makes the upper/later side exact.  This prevents all
            # accumulated error being pushed into only the final part.
            if pass_idx % 2 == 0:
                indices = range(0, len(parts) - 1)
                target_first = True
            else:
                indices = range(len(parts) - 2, -1, -1)
                target_first = False

            for i in indices:
                a = parts[i]
                b = parts[i + 1]
                if a is None or b is None or a.isEmpty() or b.isEmpty():
                    continue

                before = (
                    abs(self.da.measureArea(a) - target_area) +
                    abs(self.da.measureArea(b) - target_area)
                )
                if before <= min_improvement:
                    continue

                if target_first:
                    split = self._resplit_pair_targeting_side(a, b, target_area)
                    if split is None:
                        continue
                    new_a, new_b = split
                else:
                    split = self._resplit_pair_targeting_side(b, a, target_area)
                    if split is None:
                        continue
                    new_b, new_a = split

                after = (
                    abs(self.da.measureArea(new_a) - target_area) +
                    abs(self.da.measureArea(new_b) - target_area)
                )
                if after + min_improvement < before:
                    parts[i] = new_a
                    parts[i + 1] = new_b
                    changed = True

            if not changed:
                break

        return parts

    def _sort_rotated_parts_by_sweep(self, parts, sweep_from_low):
        def cy(geom):
            try:
                return geom.centroid().asPoint().y()
            except Exception:
                return geom.boundingBox().center().y()
        return sorted(parts, key=cy, reverse=not sweep_from_low)

    def _resplit_pair_targeting_side(self, target_side_geom, other_side_geom, target_area):
        """Return (new_target_side, new_other_side), or None if the pair cannot
        be safely re-split without creating a multipart/disconnected piece."""
        pair_union = self._clean_geometry(target_side_geom.combine(other_side_geom))
        if pair_union is None or pair_union.isEmpty():
            return None
        if not self._is_single_connected_polygon(pair_union):
            return None

        total = self.da.measureArea(pair_union)
        if total <= 0 or target_area <= 0 or target_area >= total:
            return None

        try:
            target_cy = target_side_geom.centroid().asPoint().y()
            other_cy = other_side_geom.centroid().asPoint().y()
        except Exception:
            target_cy = target_side_geom.boundingBox().center().y()
            other_cy = other_side_geom.boundingBox().center().y()

        from_low = target_cy <= other_cy
        split = self._split_rotated_geom_by_horizontal_area(pair_union, target_area, from_low)
        if split is None:
            return None
        new_target, new_other = split

        if not self._is_single_connected_polygon(new_target):
            return None
        if not self._is_single_connected_polygon(new_other):
            return None
        return new_target, new_other

    def _split_rotated_geom_by_horizontal_area(self, geom, target_area, from_low):
        """Binary-search a horizontal cut in rotated coordinates.

        Returns (target_side, remainder) where target_side is the low-side or
        high-side piece according to from_low.  The best connected result found
        during the search is returned, not just the final binary-search state.
        """
        bbox = geom.boundingBox()
        low = bbox.yMinimum()
        high = bbox.yMaximum()
        if high - low <= 1e-9:
            return None

        n_iter = 55 + (self.precision * 15)
        best = None
        best_err = None

        for _ in range(n_iter):
            mid = (low + high) / 2.0
            if from_low:
                rect = QgsRectangle(
                    bbox.xMinimum() - 1.0, bbox.yMinimum() - 1.0,
                    bbox.xMaximum() + 1.0, mid
                )
            else:
                rect = QgsRectangle(
                    bbox.xMinimum() - 1.0, mid,
                    bbox.xMaximum() + 1.0, bbox.yMaximum() + 1.0
                )

            clip = QgsGeometry.fromRect(rect)
            side = self._clean_geometry(geom.intersection(clip))
            rem = self._clean_geometry(geom.difference(clip))
            side_area = self.da.measureArea(side) if side and not side.isEmpty() else 0.0

            if side is not None and rem is not None and not side.isEmpty() and not rem.isEmpty():
                if self._is_single_connected_polygon(side) and self._is_single_connected_polygon(rem):
                    err = abs(side_area - target_area)
                    if best is None or err < best_err:
                        best = (side, rem)
                        best_err = err

            # Monotonic area update is valid even when the temporary geometry is
            # disconnected; connectedness is only required for accepted results.
            if side_area < target_area:
                if from_low:
                    low = mid
                else:
                    high = mid
            else:
                if from_low:
                    high = mid
                else:
                    low = mid

        if best is None:
            return None
        return best

    def _is_single_connected_polygon(self, geom):
        if geom is None or geom.isEmpty():
            return False
        try:
            cleaned = self._clean_geometry(geom)
        except Exception:
            cleaned = geom
        if cleaned is None or cleaned.isEmpty():
            return False
        parts = self._decompose_multiparts([cleaned])
        return len(parts) == 1 and not parts[0].isEmpty() and self.da.measureArea(parts[0]) > self._tiny_area()

    def _partition_quality(self, parts, target_area):
        """Lower is better. Penalise bad area balance, missing parts and multipart results."""
        if not parts:
            return (999999.0, 999999.0, 999999.0)
        deviations = []
        multipart_penalty = 0
        for part in parts:
            if part is None or part.isEmpty():
                deviations.append(999999.0)
                multipart_penalty += 1
                continue
            singles = self._decompose_multiparts([part])
            if len(singles) != 1:
                multipart_penalty += 10
            area = self.da.measureArea(part)
            deviations.append(abs(area - target_area) / max(target_area, 1e-9))
        return (multipart_penalty, max(deviations), sum(deviations))

    def _precision_step_factors(self):
        """Return strip-resolution trials for the selected precision.
        Lower values mean finer strips. More trials improve area balance but
        increase preview/apply time."""
        tables = {
            1: (1.10, 0.90, 0.75),
            2: (1.05, 0.85, 0.70, 0.55),
            3: (1.00, 0.80, 0.65, 0.50, 0.35, 0.25),
            4: (0.95, 0.75, 0.60, 0.48, 0.38, 0.30, 0.24, 0.19),
            5: (0.90, 0.72, 0.58, 0.46, 0.36, 0.28, 0.22, 0.17, 0.13, 0.10),
        }
        return tables.get(self.precision, tables[3])

    def _precision_seed_offsets(self):
        """Try several initial seed placements at higher precision.
        This often improves balance on C/L-shaped polygons where one seed
        location can trap a narrow lobe into an undersized region."""
        tables = {
            1: (0.50,),
            2: (0.40, 0.50, 0.60),
            3: (0.30, 0.40, 0.50, 0.60, 0.70),
            4: (0.25, 0.35, 0.45, 0.50, 0.55, 0.65, 0.75),
            5: (0.20, 0.28, 0.36, 0.44, 0.50, 0.56, 0.64, 0.72, 0.80),
        }
        return tables.get(self.precision, tables[3])

    def _build_strip_fragment_graph(self, rotated_geom, target_area, step_factor=1.0):
        bbox = rotated_geom.boundingBox()
        height = max(1e-9, bbox.yMaximum() - bbox.yMinimum())
        base = math.sqrt(max(target_area, 1e-9))

        min_divisor = 80.0 + (float(self.precision) * 60.0)
        step = max(height / min_divisor, min(height / 12.0, (base / 8.0) * step_factor))
        if step <= 0:
            step = height / 50.0
        if step <= 0:
            step = 1.0

        y_levels = set([bbox.yMinimum(), bbox.yMaximum()])
        for y in self._collect_polygon_y_values(rotated_geom):
            if bbox.yMinimum() <= y <= bbox.yMaximum():
                y_levels.add(float(y))

        y = bbox.yMinimum()
        guard = 0
        while y < bbox.yMaximum() - 1e-9 and guard < 5000:
            y_levels.add(float(y))
            y += step
            guard += 1
        y_levels.add(bbox.yMaximum())
        ys = sorted(y_levels)

        nodes = {}
        strips = []
        node_id = 1
        min_area = target_area * 1e-8

        for sidx in range(len(ys) - 1):
            y0 = ys[sidx]
            y1 = ys[sidx + 1]
            if y1 - y0 <= 1e-9:
                continue
            rect = QgsRectangle(bbox.xMinimum() - 1.0, y0, bbox.xMaximum() + 1.0, y1)
            strip_geom = rotated_geom.intersection(QgsGeometry.fromRect(rect))
            strip_geom = self._clean_geometry(strip_geom)
            frag_ids = []
            for frag in self._decompose_multiparts([strip_geom]):
                frag = self._clean_geometry(frag)
                area = self.da.measureArea(frag)
                if frag.isEmpty() or area <= min_area:
                    continue
                c = frag.centroid().asPoint()
                nodes[node_id] = {
                    'geom': frag,
                    'area': area,
                    'cy': c.y(),
                    'cx': c.x(),
                    'strip': len(strips),
                }
                frag_ids.append(node_id)
                node_id += 1
            strips.append(frag_ids)

        adjacency = {i: set() for i in nodes.keys()}
        # Connect fragments in neighbouring strips without using QgsGeometry.boundary(),
        # which is not available in older QGIS Python APIs.  For horizontal strip
        # fragments, shared connectedness is well represented by:
        #   1) positive X-range overlap, and
        #   2) near-zero geometry distance.
        # This avoids false adjacency across gaps while staying compatible with
        # QGIS 3.16+.
        bbox_width = max(1e-9, bbox.xMaximum() - bbox.xMinimum())
        bbox_height = max(1e-9, bbox.yMaximum() - bbox.yMinimum())
        tol = max(bbox_width, bbox_height) * 1e-9
        if tol <= 0:
            tol = 1e-8

        for sidx in range(len(strips) - 1):
            for a in strips[sidx]:
                ga = nodes[a]['geom']
                ba = ga.boundingBox()
                for b in strips[sidx + 1]:
                    gb = nodes[b]['geom']
                    bb = gb.boundingBox()
                    x_overlap = min(ba.xMaximum(), bb.xMaximum()) - max(ba.xMinimum(), bb.xMinimum())
                    if x_overlap <= tol:
                        continue
                    try:
                        if ga.distance(gb) <= max(tol, 1e-8):
                            adjacency[a].add(b)
                            adjacency[b].add(a)
                    except Exception:
                        # Fallback to a conservative QGIS predicate check.
                        try:
                            if ga.touches(gb) or ga.intersects(gb):
                                adjacency[a].add(b)
                                adjacency[b].add(a)
                        except Exception:
                            pass

        return nodes, adjacency

    def _collect_polygon_y_values(self, geom):
        vals = []
        if geom is None or geom.isEmpty():
            return vals
        try:
            flat = QgsWkbTypes.flatType(geom.wkbType())
            polys = []
            if flat == WKB_POLYGON:
                polys = [geom.asPolygon()]
            elif flat == WKB_MULTIPOLYGON:
                polys = geom.asMultiPolygon()
            for poly in polys:
                for ring in poly:
                    for pt in ring:
                        vals.append(pt.y())
        except Exception:
            pass
        return vals

    def _node_sort_key(self, node_data, sweep_from_low):
        if sweep_from_low:
            return (node_data['strip'], node_data['cy'], node_data['cx'])
        return (-node_data['strip'], -node_data['cy'], node_data['cx'])

    def _pick_seed_nodes(self, nodes, num_parts, sweep_from_low, seed_offset=0.5):
        ordered = sorted(nodes.keys(), key=lambda i: self._node_sort_key(nodes[i], sweep_from_low))
        total_area = sum(nodes[i]['area'] for i in ordered)
        if total_area <= 0:
            return ordered[:num_parts]

        seeds = []
        cum = 0.0
        seed_offset = max(0.05, min(0.95, float(seed_offset)))
        thresholds = [((idx + seed_offset) / float(num_parts)) * total_area for idx in range(num_parts)]
        tidx = 0
        for node_id in ordered:
            cum += nodes[node_id]['area']
            while tidx < len(thresholds) and cum >= thresholds[tidx]:
                if node_id not in seeds:
                    seeds.append(node_id)
                tidx += 1
        # Fill any missing seeds with unchosen nodes in order.
        for node_id in ordered:
            if len(seeds) >= num_parts:
                break
            if node_id not in seeds:
                seeds.append(node_id)
        return seeds[:num_parts]

    def _pick_weighted_seed_nodes(self, nodes, targets, sweep_from_low, seed_offset=0.5):
        ordered = sorted(nodes.keys(), key=lambda i: self._node_sort_key(nodes[i], sweep_from_low))
        total_area = sum(nodes[i]['area'] for i in ordered)
        if total_area <= 0:
            return ordered[:len(targets)]

        target_sum = sum(float(t) for t in targets)
        if target_sum <= 0:
            return ordered[:len(targets)]

        seed_offset = max(0.05, min(0.95, float(seed_offset)))
        thresholds = []
        acc = 0.0
        for target in targets:
            thresholds.append(((acc + (seed_offset * float(target))) / target_sum) * total_area)
            acc += float(target)

        seeds = []
        cum = 0.0
        tidx = 0
        for node_id in ordered:
            cum += nodes[node_id]['area']
            while tidx < len(thresholds) and cum >= thresholds[tidx]:
                if node_id not in seeds:
                    seeds.append(node_id)
                tidx += 1

        for node_id in ordered:
            if len(seeds) >= len(targets):
                break
            if node_id not in seeds:
                seeds.append(node_id)
        return seeds[:len(targets)]

    def _partition_nodes_into_weighted_regions(self, nodes, adjacency, targets, sweep_from_low, seed_offset=0.5):
        all_ids = set(nodes.keys())
        num_parts = len(targets)
        if len(all_ids) < num_parts:
            return []

        seed_ids = self._pick_weighted_seed_nodes(nodes, targets, sweep_from_low, seed_offset)
        if len(seed_ids) != num_parts:
            return []

        region_nodes = [set([sid]) for sid in seed_ids]
        region_areas = [nodes[sid]['area'] for sid in seed_ids]
        unassigned = set(all_ids) - set(seed_ids)

        guard = 0
        while unassigned and guard < len(all_ids) * 30:
            guard += 1
            progressed = False

            # Grow the most under-filled region first.
            region_order = sorted(
                range(num_parts),
                key=lambda rid: (region_areas[rid] / max(targets[rid], 1e-9), rid)
            )
            for rid in region_order:
                frontier = self._region_frontier(region_nodes[rid], adjacency, unassigned)
                if not frontier:
                    continue
                nid = self._best_frontier_node(nodes, frontier, region_areas[rid], targets[rid], sweep_from_low)
                if nid is None:
                    continue
                region_nodes[rid].add(nid)
                region_areas[rid] += nodes[nid]['area']
                unassigned.remove(nid)
                progressed = True
                if not unassigned:
                    break

            if not progressed:
                forced = self._force_attach_unassigned_weighted(
                    nodes, adjacency, region_nodes, region_areas, unassigned, targets, sweep_from_low
                )
                if not forced:
                    break

        self._rebalance_regions_weighted(nodes, adjacency, region_nodes, region_areas, targets)

        geoms = []
        for rnodes in region_nodes:
            g = self._union_node_geometries(nodes, rnodes)
            if g is None or g.isEmpty():
                return []
            single = self._decompose_multiparts([g])
            if len(single) != 1:
                return []
            geoms.append(single[0])
        return geoms

    def _force_attach_unassigned_weighted(self, nodes, adjacency, region_nodes, region_areas,
                                          unassigned, targets, sweep_from_low):
        best = None
        for rid, rnodes in enumerate(region_nodes):
            frontier = self._region_frontier(rnodes, adjacency, unassigned)
            if not frontier:
                continue
            nid = self._best_frontier_node(nodes, frontier, region_areas[rid], targets[rid], sweep_from_low)
            if nid is None:
                continue
            cand = (abs((region_areas[rid] + nodes[nid]['area']) - targets[rid]) / max(targets[rid], 1e-9), rid, nid)
            if best is None or cand < best:
                best = cand
        if best is None:
            return False
        _, rid, nid = best
        region_nodes[rid].add(nid)
        region_areas[rid] += nodes[nid]['area']
        unassigned.remove(nid)
        return True

    def _rebalance_regions_weighted(self, nodes, adjacency, region_nodes, region_areas, targets):
        improved = True
        iteration = 0
        max_iterations = 250 + (self.precision * 250)
        while improved and iteration < max_iterations:
            iteration += 1
            improved = False

            receivers = sorted(
                range(len(region_nodes)),
                key=lambda rid: ((region_areas[rid] - targets[rid]) / max(targets[rid], 1e-9), rid)
            )
            donors = list(reversed(receivers))

            for recv in receivers:
                for donor in donors:
                    if donor == recv:
                        continue
                    if region_areas[donor] <= targets[donor] * 0.98:
                        continue
                    if region_areas[recv] >= targets[recv] * 1.02:
                        continue
                    move = self._find_best_boundary_move_weighted(
                        nodes, adjacency, region_nodes, region_areas, donor, recv, targets
                    )
                    if move is None:
                        continue
                    nid = move
                    region_nodes[donor].remove(nid)
                    region_nodes[recv].add(nid)
                    region_areas[donor] -= nodes[nid]['area']
                    region_areas[recv] += nodes[nid]['area']
                    improved = True
                    break
                if improved:
                    break

    def _find_best_boundary_move_weighted(self, nodes, adjacency, region_nodes, region_areas,
                                          donor, recv, targets):
        donor_nodes = region_nodes[donor]
        recv_nodes = region_nodes[recv]
        if len(donor_nodes) <= 1:
            return None

        before = (
            abs(region_areas[donor] - targets[donor]) / max(targets[donor], 1e-9) +
            abs(region_areas[recv] - targets[recv]) / max(targets[recv], 1e-9)
        )

        candidates = []
        for nid in donor_nodes:
            if not any(nb in recv_nodes for nb in adjacency.get(nid, set())):
                continue
            donor_after = donor_nodes - {nid}
            if not self._node_set_is_connected(donor_after, adjacency):
                continue

            d_area = region_areas[donor] - nodes[nid]['area']
            r_area = region_areas[recv] + nodes[nid]['area']
            after = (
                abs(d_area - targets[donor]) / max(targets[donor], 1e-9) +
                abs(r_area - targets[recv]) / max(targets[recv], 1e-9)
            )
            if after + 1e-9 < before:
                candidates.append((after, nodes[nid]['area'], nid))
        if not candidates:
            return None
        candidates.sort()
        return candidates[0][2]

    def _weighted_partition_quality(self, parts, targets):
        if not parts or len(parts) != len(targets):
            return (999999.0, 999999.0, 999999.0)
        deviations = []
        multipart_penalty = 0
        for part, target in zip(parts, targets):
            if part is None or part.isEmpty():
                deviations.append(999999.0)
                multipart_penalty += 1
                continue
            singles = self._decompose_multiparts([part])
            if len(singles) != 1:
                multipart_penalty += 10
            area = self.da.measureArea(part)
            deviations.append(abs(area - target) / max(target, 1e-9))
        return (multipart_penalty, max(deviations), sum(deviations))

    def _polish_adjacent_parts_weighted(self, parts, targets, sweep_from_low):
        if not parts or len(parts) < 2 or len(parts) != len(targets):
            return parts

        paired = [(QgsGeometry(p), float(t)) for p, t in zip(parts, targets)
                  if p is not None and not p.isEmpty()]
        if len(paired) < 2:
            return [p for p, _ in paired]

        def cy(pair):
            geom, _target = pair
            try:
                return geom.centroid().asPoint().y()
            except Exception:
                return geom.boundingBox().center().y()

        paired = sorted(paired, key=cy, reverse=not sweep_from_low)
        parts = [p for p, _ in paired]
        targets = [t for _p, t in paired]

        passes = 1 + (self.precision * 2)
        if self.precision >= 4:
            passes += 5
        if self.precision >= 5:
            passes += 8

        min_improvement = 1e-5
        for pass_idx in range(passes):
            changed = False
            indices = range(0, len(parts) - 1) if pass_idx % 2 == 0 else range(len(parts) - 2, -1, -1)

            for i in indices:
                a = parts[i]
                b = parts[i + 1]
                ta = targets[i]
                tb = targets[i + 1]
                if a is None or b is None or a.isEmpty() or b.isEmpty():
                    continue

                before = (
                    abs(self.da.measureArea(a) - ta) / max(ta, 1e-9) +
                    abs(self.da.measureArea(b) - tb) / max(tb, 1e-9)
                )

                if pass_idx % 2 == 0:
                    split = self._resplit_pair_targeting_side(a, b, ta)
                    if split is None:
                        continue
                    new_a, new_b = split
                else:
                    split = self._resplit_pair_targeting_side(b, a, tb)
                    if split is None:
                        continue
                    new_b, new_a = split

                after = (
                    abs(self.da.measureArea(new_a) - ta) / max(ta, 1e-9) +
                    abs(self.da.measureArea(new_b) - tb) / max(tb, 1e-9)
                )
                if after + min_improvement < before:
                    parts[i] = new_a
                    parts[i + 1] = new_b
                    changed = True

            if not changed:
                break

        return parts

    def _partition_nodes_into_regions(self, nodes, adjacency, num_parts, sweep_from_low, seed_offset=0.5):
        all_ids = set(nodes.keys())
        if len(all_ids) < num_parts:
            return []

        seed_ids = self._pick_seed_nodes(nodes, num_parts, sweep_from_low, seed_offset)
        if len(seed_ids) != num_parts:
            return []

        region_nodes = [set([sid]) for sid in seed_ids]
        region_areas = [nodes[sid]['area'] for sid in seed_ids]
        unassigned = set(all_ids) - set(seed_ids)
        target_area = sum(nodes[i]['area'] for i in all_ids) / float(num_parts)

        guard = 0
        while unassigned and guard < len(all_ids) * 20:
            guard += 1
            progressed = False

            region_order = sorted(
                range(num_parts),
                key=lambda rid: (region_areas[rid] / max(target_area, 1e-9), rid)
            )
            for rid in region_order:
                frontier = self._region_frontier(region_nodes[rid], adjacency, unassigned)
                if not frontier:
                    continue
                nid = self._best_frontier_node(nodes, frontier, region_areas[rid], target_area, sweep_from_low)
                if nid is None:
                    continue
                region_nodes[rid].add(nid)
                region_areas[rid] += nodes[nid]['area']
                unassigned.remove(nid)
                progressed = True
                if not unassigned:
                    break

            if not progressed:
                # Force-attach the remaining nodes to the nearest reachable region.
                forced = self._force_attach_unassigned(nodes, adjacency, region_nodes, region_areas, unassigned, target_area, sweep_from_low)
                if not forced:
                    break

        # Rebalance using boundary-node moves.
        self._rebalance_regions(nodes, adjacency, region_nodes, region_areas, target_area)

        geoms = []
        for rnodes in region_nodes:
            g = self._union_node_geometries(nodes, rnodes)
            if g is None or g.isEmpty():
                return []
            single = self._decompose_multiparts([g])
            if len(single) != 1:
                return []
            geoms.append(single[0])
        return geoms

    def _region_frontier(self, region_node_ids, adjacency, unassigned):
        frontier = set()
        for nid in region_node_ids:
            for nb in adjacency.get(nid, set()):
                if nb in unassigned:
                    frontier.add(nb)
        return frontier

    def _best_frontier_node(self, nodes, frontier, current_area, target_area, sweep_from_low):
        if not frontier:
            return None
        def score(nid):
            n = nodes[nid]
            overshoot = max(0.0, current_area + n['area'] - target_area)
            undershoot = abs((current_area + n['area']) - target_area)
            skey = self._node_sort_key(n, sweep_from_low)
            return (overshoot, undershoot, skey, n['area'])
        return min(frontier, key=score)

    def _force_attach_unassigned(self, nodes, adjacency, region_nodes, region_areas, unassigned, target_area, sweep_from_low):
        # Attach one unassigned node that is adjacent to any region if possible.
        best = None
        for rid, rnodes in enumerate(region_nodes):
            frontier = self._region_frontier(rnodes, adjacency, unassigned)
            if not frontier:
                continue
            nid = self._best_frontier_node(nodes, frontier, region_areas[rid], target_area, sweep_from_low)
            if nid is None:
                continue
            cand = (abs((region_areas[rid] + nodes[nid]['area']) - target_area), rid, nid)
            if best is None or cand < best:
                best = cand
        if best is None:
            return False
        _, rid, nid = best
        region_nodes[rid].add(nid)
        region_areas[rid] += nodes[nid]['area']
        unassigned.remove(nid)
        return True

    def _rebalance_regions(self, nodes, adjacency, region_nodes, region_areas, target_area):
        improved = True
        iteration = 0
        max_iterations = 150 + (self.precision * 170)
        while improved and iteration < max_iterations:
            iteration += 1
            improved = False
            region_order = sorted(range(len(region_nodes)), key=lambda rid: region_areas[rid])
            receivers = region_order
            donors = list(reversed(region_order))
            for recv in receivers:
                for donor in donors:
                    if donor == recv or region_areas[donor] <= region_areas[recv]:
                        continue
                    move = self._find_best_boundary_move(nodes, adjacency, region_nodes, region_areas, donor, recv, target_area)
                    if move is None:
                        continue
                    nid = move
                    region_nodes[donor].remove(nid)
                    region_nodes[recv].add(nid)
                    region_areas[donor] -= nodes[nid]['area']
                    region_areas[recv] += nodes[nid]['area']
                    improved = True
                    break
                if improved:
                    break

    def _find_best_boundary_move(self, nodes, adjacency, region_nodes, region_areas, donor, recv, target_area):
        donor_nodes = region_nodes[donor]
        recv_nodes = region_nodes[recv]
        if len(donor_nodes) <= 1:
            return None

        candidates = []
        for nid in donor_nodes:
            if not any(nb in recv_nodes for nb in adjacency.get(nid, set())):
                continue
            donor_after = donor_nodes - {nid}
            if not self._node_set_is_connected(donor_after, adjacency):
                continue
            before = abs(region_areas[donor] - target_area) + abs(region_areas[recv] - target_area)
            after = abs((region_areas[donor] - nodes[nid]['area']) - target_area) + abs((region_areas[recv] + nodes[nid]['area']) - target_area)
            if after + 1e-9 < before:
                candidates.append((after, nodes[nid]['area'], nid))
        if not candidates:
            return None
        candidates.sort()
        return candidates[0][2]

    def _node_set_is_connected(self, node_ids, adjacency):
        node_ids = set(node_ids)
        if not node_ids:
            return True
        root = next(iter(node_ids))
        stack = [root]
        seen = {root}
        while stack:
            cur = stack.pop()
            for nb in adjacency.get(cur, set()):
                if nb in node_ids and nb not in seen:
                    seen.add(nb)
                    stack.append(nb)
        return len(seen) == len(node_ids)

    def _union_node_geometries(self, nodes, node_ids):
        node_ids = list(node_ids)
        if not node_ids:
            return QgsGeometry()
        g = QgsGeometry(nodes[node_ids[0]]['geom'])
        for nid in node_ids[1:]:
            g = g.combine(nodes[nid]['geom'])
            g = self._clean_geometry(g)
        return self._clean_geometry(g)

    def _binary_search_y(self, rotated_geom, bbox, target_area,
                         sweep_from_low, n_iter=50):
        """
        Binary search for the Y coordinate that clips exactly target_area
        from the rotated geometry.

        sweep_from_low=True:  clip from yMin up to result_y
        sweep_from_low=False: clip from result_y up to yMax
        """
        low = bbox.yMinimum()
        high = bbox.yMaximum()
        best = high if sweep_from_low else low

        for _ in range(n_iter):
            mid = (low + high) / 2.0
            if sweep_from_low:
                clip_rect = QgsRectangle(
                    bbox.xMinimum() - 1, bbox.yMinimum() - 1,
                    bbox.xMaximum() + 1, mid
                )
            else:
                clip_rect = QgsRectangle(
                    bbox.xMinimum() - 1, mid,
                    bbox.xMaximum() + 1, bbox.yMaximum() + 1
                )
            clip_geom = QgsGeometry.fromRect(clip_rect)
            temp = rotated_geom.intersection(clip_geom)
            temp = self._clean_geometry(temp)
            temp_area = self.da.measureArea(temp)

            if sweep_from_low:
                # Increasing mid increases clipped area.
                if temp_area < target_area:
                    low = mid
                else:
                    high = mid
                    best = mid
            else:
                # Increasing mid decreases clipped area.
                if temp_area < target_area:
                    high = mid
                else:
                    low = mid
                    best = mid

        return best

    def _decompose_multiparts(self, geoms):
        decomposed = []
        for geom in geoms:
            if geom is None or geom.isEmpty():
                continue
            if geom.isMultipart():
                for part in geom.asMultiPolygon():
                    g = QgsGeometry.fromPolygonXY(part)
                    if not g.isEmpty():
                        decomposed.append(g)
            elif geom.wkbType() == WKB_GEOMETRYCOLLECTION:
                for subgeom in geom.constGet():
                    g = QgsGeometry(subgeom)
                    if g.type() == GEOM_POLYGON and not g.isEmpty():
                        decomposed.append(g)
            else:
                decomposed.append(geom)
        return decomposed

    def _clean_geometry(self, geom):
        if geom is None or geom.isEmpty():
            return QgsGeometry()
        wkb = geom.wkbType()
        if wkb == WKB_GEOMETRYCOLLECTION or \
                QgsWkbTypes.flatType(wkb) == WKB_GEOMETRYCOLLECTION:
            cleaned = geom.buffer(0, 0)
            if cleaned and not cleaned.isEmpty() and \
                    QgsWkbTypes.flatType(cleaned.wkbType()) != WKB_GEOMETRYCOLLECTION:
                return cleaned
            parts = []
            for subgeom in geom.constGet():
                g = QgsGeometry(subgeom)
                if g.type() == GEOM_POLYGON:
                    parts.append(g)
            if parts:
                union_geom = parts[0]
                for part in parts[1:]:
                    union_geom = union_geom.combine(part)
                return union_geom
            return QgsGeometry()
        return geom


# ---------------------------------------------------------------------------
# Main Plugin Class
# ---------------------------------------------------------------------------

class PolygonSplitter:
    def __init__(self, iface):
        self.iface = iface
        self.canvas = iface.mapCanvas()
        self.actions = []
        self.menu = "&Equalyzer"
        self.toolbar = None              # created in initGui, removed in unload
        self._preview_global_bands = set()
        self._signals_connected = False
        self._active_split_dialogs = set()

    def initGui(self):
        self.toolbar = self.iface.addToolBar("Equalyzer")
        self.toolbar.setObjectName("EqualyzerToolbar")
        icon_path = os.path.join(os.path.dirname(__file__), 'icon_area.png')
        self.equal_area_action = QAction(
            QIcon(icon_path),
            "Split into Equal Areas",
            self.iface.mainWindow()
        )
        self.equal_area_action.triggered.connect(lambda: self.start_split('area'))
        self.iface.addPluginToMenu(self.menu, self.equal_area_action)
        self.toolbar.addAction(self.equal_area_action)
        self.actions.append(self.equal_area_action)

        icon_path = os.path.join(os.path.dirname(__file__), 'icon_count.png')
        self.equal_parts_action = QAction(
            QIcon(icon_path),
            "Split into Equal Parts",
            self.iface.mainWindow()
        )
        self.equal_parts_action.triggered.connect(lambda: self.start_split('count'))
        self.iface.addPluginToMenu(self.menu, self.equal_parts_action)
        self.toolbar.addAction(self.equal_parts_action)
        self.actions.append(self.equal_parts_action)

        icon_path = os.path.join(os.path.dirname(__file__), 'icon_bays.png')
        self.bays_action = QAction(
            QIcon(icon_path),
            "Split into Parking Bays",
            self.iface.mainWindow()
        )
        self.bays_action.triggered.connect(self.start_bays)
        self.iface.addPluginToMenu(self.menu, self.bays_action)
        self.toolbar.addAction(self.bays_action)
        self.actions.append(self.bays_action)

        icon_path = os.path.join(os.path.dirname(__file__), 'icon_square.png')
        self.square_action = QAction(
            QIcon(icon_path),
            "Square Corners",
            self.iface.mainWindow()
        )
        # A stable object name lets QGIS remember a shortcut the user picks
        # under Settings > Keyboard Shortcuts.
        self.square_action.setObjectName("mEqualyzerSquareCorners")
        self.square_action.triggered.connect(self.start_square)
        self.iface.addPluginToMenu(self.menu, self.square_action)
        self.toolbar.addAction(self.square_action)
        self.actions.append(self.square_action)
        self._claim_shortcut(self.square_action, SQUARE_SHORTCUT)

        icon_path = os.path.join(os.path.dirname(__file__), 'icon_bgt.png')
        self.bgt_action = QAction(
            QIcon(icon_path),
            "Fetch BGT Parking Areas",
            self.iface.mainWindow()
        )
        self.bgt_action.setObjectName("mEqualyzerFetchBgtParking")
        self.bgt_action.setToolTip(
            "Fetch BGT Parking Areas: put the parking areas (parkeervlakken) of the "
            "Dutch BGT in the map view into the active polygon layer"
        )
        self.bgt_action.triggered.connect(self.start_bgt)
        self.iface.addPluginToMenu(self.menu, self.bgt_action)
        self.toolbar.addAction(self.bgt_action)
        self.actions.append(self.bgt_action)

        dbg(f"Equalyzer {plugin_version()} loaded from {os.path.dirname(os.path.abspath(__file__))}")

        if not self._signals_connected:
            try:
                QgsProject.instance().cleared.connect(self._clear_global_preview_bands)
            except Exception:
                pass
            try:
                QgsProject.instance().readProject.connect(self._clear_global_preview_bands)
            except Exception:
                pass
            try:
                self.iface.newProjectCreated.connect(self._clear_global_preview_bands)
            except Exception:
                pass
            try:
                self.iface.projectRead.connect(self._clear_global_preview_bands)
            except Exception:
                pass
            self._signals_connected = True

    def unload(self):
        self._clear_global_preview_bands()

        if self._signals_connected:
            try:
                QgsProject.instance().cleared.disconnect(self._clear_global_preview_bands)
            except Exception:
                pass
            try:
                QgsProject.instance().readProject.disconnect(self._clear_global_preview_bands)
            except Exception:
                pass
            try:
                self.iface.newProjectCreated.disconnect(self._clear_global_preview_bands)
            except Exception:
                pass
            try:
                self.iface.projectRead.disconnect(self._clear_global_preview_bands)
            except Exception:
                pass
            self._signals_connected = False

        for dialog in list(self._active_split_dialogs):
            try:
                dialog.reject()
            except Exception:
                pass
        self._active_split_dialogs.clear()

        tool = getattr(self, "_bay_pick_tool", None)
        if tool is not None:
            tool._release()
            self._bay_pick_tool = None

        square_action = getattr(self, "square_action", None)
        if square_action is not None:
            try:
                self.iface.unregisterMainWindowAction(square_action)
            except Exception:
                pass
            square_action.setShortcut(QKeySequence())
            self.square_action = None

        for action in self.actions:
            self.iface.removePluginMenu(self.menu, action)
            action.deleteLater()       # owned by the main window, not the toolbar
        self.actions = []
        # Removing the toolbar widget itself; deleting the Python name alone
        # left an empty toolbar behind on every plugin reload.
        if self.toolbar is not None:
            self.iface.mainWindow().removeToolBar(self.toolbar)
            self.toolbar.deleteLater()
            self.toolbar = None

    def _register_preview_band(self, band):
        if band is not None:
            self._preview_global_bands.add(band)

    def _unregister_preview_band(self, band):
        if band in self._preview_global_bands:
            self._preview_global_bands.remove(band)

    def _clear_global_preview_bands(self, *args):
        scene = iface.mapCanvas().scene()

        # First clear tracked bands.
        for band in list(self._preview_global_bands):
            try:
                band.reset()
            except Exception:
                pass
            try:
                scene.removeItem(band)
            except Exception:
                pass
            try:
                band.deleteLater()
            except Exception:
                pass
        self._preview_global_bands.clear()

        # Then clear any stale Equalyzer-marked bands left in scene.
        try:
            for item in list(scene.items()):
                if getattr(item, "_equalyzer_preview_band", False):
                    try:
                        scene.removeItem(item)
                    except Exception:
                        pass
        except Exception:
            pass

    def _log(self, message, level=Qgis.MessageLevel.Info, to_bar=False):
        """Log panel always; message bar for warnings, or for info when debugging."""
        QgsMessageLog.logMessage(message, "Equalyzer", level)
        if (to_bar and DEBUG) or level in (Qgis.MessageLevel.Warning, Qgis.MessageLevel.Critical):
            try:
                if level == Qgis.MessageLevel.Critical:
                    iface.messageBar().pushCritical("Equalyzer", message)
                elif level == Qgis.MessageLevel.Warning:
                    iface.messageBar().pushWarning("Equalyzer", message)
                else:
                    iface.messageBar().pushInfo("Equalyzer", message)
            except Exception:
                pass

    def _extract_multipolygon_parts(self, geom):
        """Return list of single-part multipolygon geometries extracted from geom."""
        if geom is None:
            return []

        g = QgsGeometry(geom)
        if g.isEmpty():
            return []

        try:
            if not g.isGeosValid():
                g = g.makeValid()
        except Exception:
            pass

        if g.isEmpty():
            return []

        flat = QgsWkbTypes.flatType(g.wkbType())
        out = []

        if flat == WKB_POLYGON:
            poly = g.asPolygon()
            if poly:
                mp = QgsGeometry.fromMultiPolygonXY([poly])
                if not mp.isEmpty():
                    out.append(mp)
        elif flat == WKB_MULTIPOLYGON:
            for poly in g.asMultiPolygon():
                if poly:
                    mp = QgsGeometry.fromMultiPolygonXY([poly])
                    if not mp.isEmpty():
                        out.append(mp)
        elif flat == WKB_GEOMETRYCOLLECTION:
            try:
                for sub in g.constGet():
                    out.extend(self._extract_multipolygon_parts(QgsGeometry(sub)))
            except Exception:
                cleaned = g.buffer(0, 0)
                if cleaned and not cleaned.isEmpty() and \
                        QgsWkbTypes.flatType(cleaned.wkbType()) != WKB_GEOMETRYCOLLECTION:
                    out.extend(self._extract_multipolygon_parts(cleaned))

        return out

    def _add_output_layer_with_fallback(self, output_layer):
        """
        Try to add in-memory layer first.
        If that fails, write a temporary GeoJSON and load it via OGR.

        Returns: (result_layer_or_None, note_or_None)
        """
        self._log("Trying to add in-memory output layer.")
        added = QgsProject.instance().addMapLayer(output_layer)
        if added is not None and added.isValid():
            self._log("In-memory output layer added successfully.")
            return added, None

        self._log(
            "Adding in-memory layer failed; attempting GeoJSON fallback.",
            Qgis.MessageLevel.Warning
        )

        tmp_path = os.path.join(
            tempfile.gettempdir(),
            f"equalyzer_split_{uuid.uuid4().hex[:10]}.geojson"
        )

        err_code, err_msg = compat_write_vector(output_layer, tmp_path, "GeoJSON")

        if err_code != QgsVectorFileWriter.WriterError.NoError:
            return None, f"Fallback GeoJSON write failed (code={err_code}): {err_msg}"

        file_layer = QgsVectorLayer(tmp_path, "Split Parts", "ogr")
        if not file_layer.isValid():
            return None, f"Fallback GeoJSON layer invalid: {tmp_path}"

        added_file = QgsProject.instance().addMapLayer(file_layer)
        if added_file is None or not added_file.isValid():
            return None, f"Fallback file layer could not be added: {tmp_path}"

        self._log(f"Fallback output layer added from temporary file: {tmp_path}", Qgis.MessageLevel.Warning)
        return added_file, f"Output added via fallback file: {tmp_path}"

    def _restore_active_layer(self, layer):
        """Put the focus back on the layer that was split.

        Adding the output layer makes it the active one, which breaks the
        rhythm of drawing a strip, splitting it, drawing the next.
        """
        try:
            if layer is not None and layer.id() in QgsProject.instance().mapLayers():
                self.iface.setActiveLayer(layer)
        except Exception as e:
            dbg(f"restoring the active layer failed: {e!r}")

    def _edit_source_layer(self, layer, work, description):
        """Run `work(layer)` as one named edit command and leave it unsaved.

        The change lands in the layer's edit buffer as a single undo step; the
        user reviews it and saves the layer when satisfied. Edit mode is
        switched on if needed. A failed edit is taken back completely.

        Returns (True, switched_on) or (False, message).
        """
        switched_on = False
        if not layer.isEditable():
            if not layer.startEditing():
                return False, f"'{layer.name()}' could not be switched to edit mode."
            switched_on = True

        layer.beginEditCommand(description)
        try:
            ok = bool(work(layer))
            reason = "the layer did not accept the change"
        except Exception as e:
            ok, reason = False, str(e)

        if ok:
            layer.endEditCommand()
            return True, switched_on

        layer.destroyEditCommand()          # undoes whatever part did happen
        if switched_on:
            layer.rollBack()
        return False, f"Editing '{layer.name()}' failed: {reason}"

    def _copyable_attributes(self, layer):
        """Field indexes worth copying: everything except the primary key.

        A GeoPackage carries its fid in the field list; copying it onto several
        new features would collide, so those are left for the provider to fill.
        """
        try:
            keys = set(layer.primaryKeyAttributes())
        except Exception:
            keys = set()
        return [i for i in range(len(layer.fields())) if i not in keys]

    def _fit_to_layer(self, geom, wkb_type):
        """The geometry in the layer's own type: single or multi, with Z or M.

        A Polygon layer rejects MultiPolygon geometries on save, and a PolygonZ
        layer rejects 2D ones.
        """
        try:
            fitted = [g for g in geom.coerceToType(wkb_type) if not g.isEmpty()]
            if fitted:
                return fitted
        except Exception as e:
            dbg(f"coerceToType failed: {e!r}")
        return [geom]

    def _replace_in_source_layer(self, layer, parts_by_feature):
        """Put the parts into the source layer and remove the originals.

        Returns (ok, message_or_switched_on, strips_replaced, parts_written).
        """
        indexes = self._copyable_attributes(layer)
        fields = layer.fields()
        wkb_type = layer.wkbType()

        new_features = []
        source_ids = []
        for feature, parts in parts_by_feature:
            pieces = []
            for part in parts:
                if part is None or part.isEmpty():
                    continue
                pieces.extend(g for g in self._extract_multipolygon_parts(part) if not g.isEmpty())
            if len(pieces) < 2:
                continue            # a strip that holds one bay stays as it is
            source_ids.append(feature.id())
            for piece in pieces:
                for geom in self._fit_to_layer(piece, wkb_type):
                    new_feature = QgsFeature(fields)
                    new_feature.setGeometry(geom)
                    for index in indexes:
                        try:
                            new_feature.setAttribute(index, feature.attribute(index))
                        except Exception:
                            pass
                    new_features.append(new_feature)

        if not new_features:
            return False, "None of the strips was divided, so nothing was replaced.", 0, 0

        def work(target):
            return target.addFeatures(new_features) and target.deleteFeatures(source_ids)

        ok, info = self._edit_source_layer(
            layer, work, f"Equalyzer: replace {len(source_ids)} polygon(s) by "
                         f"{len(new_features)} part(s)"
        )
        return ok, info, len(source_ids), len(new_features)

    def _create_temporary_output_layer(self, source_layer, parts_by_feature,
                                       da, project_unit, unit_abbrev,
                                       crs_area_unit):
        """Last-resort output path: build and add a fresh temporary memory layer."""
        crs_authid = source_layer.crs().authid()
        temp_layer = QgsVectorLayer(f"MultiPolygon?crs={crs_authid}", "Split Parts (temp)", "memory")
        temp_layer.setCrs(source_layer.crs())
        if not temp_layer.isValid():
            return None, "Fallback layer could not be created"

        provider = temp_layer.dataProvider()
        temp_fields, temp_attribute_map = build_output_fields(source_layer)
        provider.addAttributes(temp_fields)
        temp_layer.updateFields()

        if da.willUseEllipsoid():
            area_factor = QgsUnitTypes.fromUnitToUnitFactor(
                AREA_SQUARE_METERS, project_unit
            )
        else:
            area_factor = QgsUnitTypes.fromUnitToUnitFactor(crs_area_unit, project_unit)

        feats = []
        part_counter = 0

        for feature, parts in parts_by_feature:
            source_fid = feature.id()
            for part in parts:
                if part is None or part.isEmpty():
                    continue

                for multi_geom in self._extract_multipolygon_parts(part):
                    if multi_geom.isEmpty():
                        continue

                    part_counter += 1
                    area_display = da.measureArea(multi_geom) * area_factor

                    f = QgsFeature(temp_layer.fields())
                    f.setGeometry(multi_geom)
                    f.setAttribute("source_fid", int(source_fid) if source_fid is not None else -1)
                    f.setAttribute("part_id", part_counter)
                    f.setAttribute("area_val", float(area_display))
                    f.setAttribute("area_txt", area_label(area_display, project_unit, unit_abbrev))
                    for source_index, output_name in temp_attribute_map:
                        try:
                            f.setAttribute(output_name, feature.attribute(source_index))
                        except Exception:
                            pass
                    feats.append(f)

        if not feats:
            return None, "Fallback layer had no valid features to write"

        add_res = provider.addFeatures(feats)
        add_ok = bool(add_res[0]) if isinstance(add_res, tuple) else bool(add_res)
        temp_layer.updateExtents()
        if not add_ok or temp_layer.featureCount() == 0:
            return None, f"Fallback layer write failed: {provider.lastError()}"

        added = QgsProject.instance().addMapLayer(temp_layer)
        if added is None or not added.isValid():
            return None, "Fallback layer addMapLayer failed"

        return added, "Output added via fallback memory layer"

    # ------------------------------------------------------------------
    # Entry point
    # ------------------------------------------------------------------

    def _report_error(self, what, exc):
        """Show the message; put the traceback where it can be found later."""
        QgsMessageLog.logMessage(
            f"{what}: {exc}\n{traceback.format_exc()}", "Equalyzer",
            Qgis.MessageLevel.Critical
        )
        QMessageBox.critical(
            None, "Equalyzer Error",
            f"{what}:\n{exc}\n\nDetails are in the Log Messages panel, tab Equalyzer."
        )

    def start_split(self, mode):
        try:
            self._log(f"start_split called (mode={mode})", Qgis.MessageLevel.Info, to_bar=True)
            # Defensive cleanup before a new run.
            self._clear_global_preview_bands()
            self._run_split(mode)
        except Exception as e:
            self._report_error("Could not start the split", e)

    # ------------------------------------------------------------------
    # Square corners
    # ------------------------------------------------------------------

    def _shortcut_owner(self, sequence, ignore_name=""):
        """Name of whatever already uses this key sequence in QGIS, or None.

        Actions named `ignore_name` are ours, left over from an earlier load
        of the plugin, and do not count.
        """
        key = QKeySequence(sequence)
        try:
            manager = QgsGui.shortcutsManager() if QgsGui is not None else None
        except Exception:
            manager = None
        if manager is not None:
            for getter in ("actionForSequence", "shortcutForSequence"):
                try:
                    found = getattr(manager, getter)(key)
                except Exception:
                    found = None
                if found is not None and (not ignore_name or found.objectName() != ignore_name):
                    name = ""
                    try:
                        name = found.text().replace("&", "")
                    except Exception:
                        pass
                    return name or found.objectName() or "another command"
        try:
            for action in self.iface.mainWindow().findChildren(QAction):
                if action.objectName() == ignore_name and ignore_name:
                    continue
                if action.shortcut() == key:
                    return action.text().replace("&", "") or action.objectName() or "another command"
        except Exception:
            pass
        return None

    def _claim_shortcut(self, action, sequence):
        """Give `action` this shortcut, but only if nothing in QGIS uses it.

        The action is registered with QGIS's shortcut manager either way, so
        the user can set or change its shortcut under Settings > Keyboard
        Shortcuts. Returns True when the shortcut was taken.
        """
        owner = self._shortcut_owner(sequence, ignore_name=action.objectName())
        default = "" if owner else sequence
        try:
            self.iface.registerMainWindowAction(action, default)
        except Exception:
            if default:
                action.setShortcut(QKeySequence(default))
        if owner:
            note = (f"Shortcut {sequence} is already used by '{owner}'; give "
                    f"'{action.text()}' its own under Settings > Keyboard Shortcuts.")
            QgsMessageLog.logMessage(note, "Equalyzer", Qgis.MessageLevel.Info)
            action.setToolTip(f"{action.text()} (no shortcut: {sequence} is taken)")
        else:
            action.setToolTip(f"{action.text()} ({sequence})")
        return not owner

    def start_square(self):
        try:
            self._square_selection()
        except Exception as e:
            self._report_error("Could not square the polygons", e)

    def _square_selection(self):
        """Give the selected polygons of the active layer right angles.

        Uses QGIS's own orthogonalisation (the Orthogonalize algorithm):
        corners within the tolerance of a right angle or a straight line are
        adjusted, others are left as they are. Works in a metric frame when
        the layer's coordinates are not ground metres, since a right angle
        in degrees is not a right angle on the ground. The change goes into
        the edit buffer as one undoable step and is never saved here.
        """
        bar = self.iface.messageBar()
        layer = self.iface.activeLayer()
        if (layer is None or layer.type() != LAYER_VECTOR
                or layer.geometryType() != GEOM_POLYGON):
            bar.pushMessage("Equalyzer", "Make a polygon layer active and select "
                            "the polygons to square.", Qgis.MessageLevel.Warning, 5)
            return

        features = [f for f in layer.selectedFeatures()
                    if f.geometry() is not None and not f.geometry().isEmpty()]
        if not features:
            bar.pushMessage("Equalyzer", "Select the polygons to square first.",
                            Qgis.MessageLevel.Warning, 5)
            return

        try:
            tolerance = float(QSettings().value("Equalyzer/squareTolerance", SQUARE_TOLERANCE))
        except Exception:
            tolerance = SQUARE_TOLERANCE

        to_work, from_work, _work = metric_work_transforms(layer, first_geometry(features))
        wkb_type = layer.wkbType()
        changes = {}
        unchanged = 0
        for feature in features:
            work = to_work_crs(feature.geometry(), to_work)
            squared = work.orthogonalize(1e-8, 1000, tolerance)
            if squared is None or squared.isNull() or squared.isEmpty():
                dbg(f"orthogonalize gave nothing for fid={feature.id()}")
                unchanged += 1
                continue
            try:
                moved = squared.hausdorffDistance(work)
            except Exception:
                moved = 1.0
            if moved < 1e-6 * max(1.0, work.boundingBox().width(), work.boundingBox().height()):
                unchanged += 1           # already square, or corners beyond the tolerance
                continue
            fitted = self._fit_to_layer(to_work_crs(squared, from_work), wkb_type)
            if len(fitted) != 1:
                unchanged += 1
                continue
            changes[feature.id()] = fitted[0]

        if not changes:
            bar.pushMessage(
                "Equalyzer",
                f"Nothing to square: the selected polygon(s) are square already, or "
                f"their corners are more than {tolerance:g}° off a right angle.",
                Qgis.MessageLevel.Info, 5)
            return

        ok, info = self._edit_source_layer(
            layer,
            lambda target: all(target.changeGeometry(fid, geom) for fid, geom in changes.items()),
            f"Equalyzer: square {len(changes)} polygon(s)",
        )
        if not ok:
            bar.pushMessage("Equalyzer", info, Qgis.MessageLevel.Critical, 8)
            return

        layer.triggerRepaint()
        text = f"Squared {len(changes)} polygon(s)."
        if unchanged:
            text += (f" {unchanged} left as they were: square already, or corners more "
                     f"than {tolerance:g}° off a right angle.")
        text += " Ctrl+Z takes it back."
        if info:
            text += " Edit mode was switched on."
        bar.pushMessage("Equalyzer", text, Qgis.MessageLevel.Success, 5)

    def start_bgt(self):
        try:
            self._fetch_bgt()
        except Exception as e:
            self._report_error("Could not fetch the BGT parking areas", e)

    def _fetch_bgt(self):
        """Put the BGT parking areas in the map view into the active layer.

        Only areas in force now are taken, in RD and without redundant points
        (see bgt.py), transformed to the layer's CRS when it has another one.
        Fields whose name matches a BGT property (lokaal_id, functie, ...)
        are filled in when they hold text; the layer's structure is never
        changed. An area whose lokaal_id is already in the layer is skipped,
        so fetching the same view twice adds nothing; that includes bays cut
        from it earlier, since they inherit the strip's attributes.

        Everything goes into the edit buffer as one step, and the new areas
        are selected, ready for Split into Parking Bays.
        """
        bar = self.iface.messageBar()
        layer = self.iface.activeLayer()
        if (layer is None or layer.type() != LAYER_VECTOR
                or layer.geometryType() != GEOM_POLYGON):
            bar.pushMessage("Equalyzer", "Make the polygon layer active that the BGT "
                            "parking areas should go into.", Qgis.MessageLevel.Warning, 5)
            return

        canvas = self.iface.mapCanvas()
        rd = QgsCoordinateReferenceSystem("EPSG:28992")
        context = QgsProject.instance().transformContext()
        view = canvas.extent()
        view_crs = canvas.mapSettings().destinationCrs()
        if view_crs != rd:
            view = QgsCoordinateTransform(view_crs, rd, context).transformBoundingBox(view)
        box = bgt.clip_to_rd((view.xMinimum(), view.yMinimum(),
                              view.xMaximum(), view.yMaximum()))
        if box is None:
            bar.pushMessage("Equalyzer", "The BGT covers the Netherlands only, and this "
                            "map view lies outside it.", Qgis.MessageLevel.Warning, 5)
            return

        try:
            features, stats = self._download_bgt(box)
        except bgt.Cancelled:
            bar.pushMessage("Equalyzer", "Fetching the BGT parking areas was stopped; "
                            "nothing was added.", Qgis.MessageLevel.Info, 5)
            return
        except bgt.BgtError as e:
            bar.pushMessage("Equalyzer", str(e), Qgis.MessageLevel.Warning, 10)
            return
        dbg(f"BGT: {len(features)} current parking area(s), {stats}")
        if not features:
            bar.pushMessage("Equalyzer", "There are no BGT parking areas in this map view.",
                            Qgis.MessageLevel.Info, 5)
            return

        new_features, skipped = self._bgt_features_for(layer, features, rd, context)
        if not new_features:
            bar.pushMessage("Equalyzer", f"All {len(features)} BGT parking area(s) in this "
                            f"map view are already in '{layer.name()}'.",
                            Qgis.MessageLevel.Info, 5)
            return

        new_ids = []

        def work(target):
            buffer = target.editBuffer()
            before = set(buffer.addedFeatures()) if buffer is not None else set()
            ok = target.addFeatures(new_features)
            buffer = target.editBuffer()
            if buffer is not None:
                new_ids.extend(set(buffer.addedFeatures()) - before)
            return ok

        ok, info = self._edit_source_layer(
            layer, work, f"Equalyzer: {len(new_features)} BGT parking area(s)")
        if not ok:
            bar.pushMessage("Equalyzer", info, Qgis.MessageLevel.Critical, 10)
            return
        if new_ids:
            layer.selectByIds(new_ids)
        layer.triggerRepaint()

        text = (f"{len(new_features)} BGT parking area(s) added to '{layer.name()}' "
                f"and selected: split them with Split into Parking Bays, or delete "
                f"what you do not need. Ctrl+Z takes them all back.")
        if skipped:
            text += f" {skipped} were already in the layer."
        if stats.get("ended"):
            text += f" {stats['ended']} ended version(s) were left out."
        if info is True:
            text += " Edit mode was switched on."
        bar.pushMessage("Equalyzer", text, Qgis.MessageLevel.Success, 10)

    def _download_bgt(self, box):
        """bgt.fetch() with a progress dialog that can stop it."""
        parent = self.iface.mainWindow()
        progress = QProgressDialog("Fetching BGT parking areas from PDOK…", "Stop", 0, 0,
                                   parent if isinstance(parent, QWidget) else None)
        progress.setWindowTitle("Equalyzer")
        progress.setWindowModality(Qt.WindowModality.WindowModal)
        progress.setMinimumDuration(500)

        def report(done, total):
            progress.setMaximum(total)
            progress.setValue(done)
            QCoreApplication.processEvents()
            return not progress.wasCanceled()

        try:
            return bgt.fetch(box, bgt.qgis_get, report)
        finally:
            progress.close()

    def _bgt_features_for(self, layer, features, rd, context):
        """New QgsFeatures for `layer` from BGT GeoJSON features in RD.

        Returns (features, number skipped because their lokaal_id is there).
        """
        fields = layer.fields()
        copyable = set(self._copyable_attributes(layer))
        by_name, id_index = {}, None
        for index, field in enumerate(fields):
            name = field.name().lower()
            if name == "lokaal_id":
                id_index = index
            if index in copyable and is_text_field(field):
                by_name[name] = index

        present = set()
        if id_index is not None:
            request = QgsFeatureRequest()
            try:
                request.setSubsetOfAttributes([id_index])
                no_geometry = _resolve_enum(
                    (Qgis, "FeatureRequestFlag", "NoGeometry"),
                    (QgsFeatureRequest, "Flag", "NoGeometry"),
                    (QgsFeatureRequest, None, "NoGeometry"),
                )
                if no_geometry is not None:
                    request.setFlags(no_geometry)
            except Exception:
                pass
            for feature in layer.getFeatures(request):
                value = feature.attribute(id_index)
                if value:
                    present.add(str(value))

        to_layer = None
        if layer.crs() != rd:
            to_layer = QgsCoordinateTransform(rd, layer.crs(), context)

        out, skipped = [], 0
        for feature in features:
            properties = feature.get("properties") or {}
            if str(properties.get("lokaal_id") or "") in present:
                skipped += 1
                continue
            geom = bgt.geometry_of(feature)
            if geom is None or geom.isEmpty():
                continue
            if to_layer is not None:
                geom.transform(to_layer)
            attributes = {index: str(properties[name]) for name, index in by_name.items()
                          if properties.get(name) not in (None, "")}
            for piece in self._fit_to_layer(geom, layer.wkbType()):
                out.append(QgsVectorLayerUtils.createFeature(layer, piece, attributes))
        return out, skipped

    def start_bays(self):
        try:
            self._clear_global_preview_bands()
            self._run_bays()
        except Exception as e:
            self._report_error("Could not start parking-bay mode", e)

    def _run_bays(self):
        """Cut parking strips into bays.

        With a selection it works straight away. Without one, draw a line over
        the strip you mean: the line only points at the polygon, the cut
        direction still comes from the strip's own axis.
        """
        layer = self.iface.activeLayer()
        if not layer or layer.type() != LAYER_VECTOR:
            raise Exception("Please select a vector layer first.")

        polygon_features = [
            f for f in layer.selectedFeatures()
            if f.geometry() is not None and f.geometry().type() == GEOM_POLYGON
        ]

        if polygon_features:
            self._open_bay_dialog(layer, polygon_features)
            return

        self._bay_pick_layer = layer
        self._bay_pick_tool = LineDrawTool(iface.mapCanvas(), self._on_bay_line_captured)
        iface.mapCanvas().setMapTool(self._bay_pick_tool)
        try:
            iface.messageBar().pushInfo(
                "Equalyzer",
                "Draw a line across the parking strip you want to divide."
            )
        except Exception:
            pass

    def _on_bay_line_captured(self, points):
        layer = getattr(self, "_bay_pick_layer", None)
        self._bay_pick_tool = None
        self._bay_pick_layer = None

        if not points or layer is None:
            return

        # The tool returns canvas coordinates; the layer may use another CRS.
        try:
            canvas_crs = iface.mapCanvas().mapSettings().destinationCrs()
            if canvas_crs != layer.crs():
                transform = QgsCoordinateTransform(canvas_crs, layer.crs(), QgsProject.instance())
                points = [transform.transform(QgsPointXY(p)) for p in points]
        except Exception as e:
            dbg(f"could not transform the picking line to the layer CRS: {e!r}")

        feature = None
        try:
            feature = pick_feature_under_line(layer, points)
        except Exception as e:
            dbg(f"bay pick failed: {e!r}")

        if feature is None:
            QMessageBox.warning(
                None, "Equalyzer",
                "That line does not cross a polygon in the active layer.\n\n"
                "Draw it across the strip you want to divide, or select the "
                "strips yourself."
            )
            return

        try:
            layer.selectByIds([feature.id()])
        except Exception as e:
            dbg(f"selectByIds failed: {e!r}")
        self._open_bay_dialog(layer, [feature])

    def _open_bay_dialog(self, layer, polygon_features):
        measure = metric_length_measure(layer)
        sample = first_geometry(polygon_features)
        if not locally_metric(layer, sample):
            dbg("layer coordinates are not ground metres; strips are measured "
                "and cut in the matching UTM zone")

        da = make_distance_area(layer, sample)

        project_unit = QgsProject.instance().areaUnits()
        unit_abbrev = QgsUnitTypes.toAbbreviatedString(project_unit)

        dlg = BayPlanDialog(
            parent=self.iface.mainWindow(),
            layer=layer,
            polygon_features=polygon_features,
            da=da,
            unit_abbrev="m",
            measure=measure,
        )
        self._active_split_dialogs.add(dlg)
        setattr(dlg, "_equalyzer_apply_handled", False)
        dlg.accepted.connect(
            lambda d=dlg, lyr=layer, feats=polygon_features, dist=da,
                   punit=project_unit, uabbr=unit_abbrev:
            self._on_split_dialog_accepted(
                d, "bays", lyr, feats, dist, punit, uabbr, crs_area_unit_for(lyr)
            )
        )
        dlg.finished.connect(lambda _res, d=dlg: self._on_split_dialog_finished(d))
        dlg.setModal(True)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()

    def _run_split(self, mode):
        self._log(f"Entered _run_split (mode={mode})", Qgis.MessageLevel.Info, to_bar=True)
        layer = self.iface.activeLayer()
        if not layer or layer.type() != LAYER_VECTOR:
            raise Exception("Please select a vector layer first.")

        if layer.selectedFeatureCount() == 0:
            # Nothing selected: the direction line will pick the polygon it
            # runs through, and the dialog selects that feature in the layer.
            polygon_features = []
        else:
            polygon_features = [
                f for f in layer.selectedFeatures()
                if f.geometry() is not None
                and f.geometry().type() == GEOM_POLYGON
            ]
            if not polygon_features:
                raise Exception("No polygon features found in the selection.")

        # Set up distance/area measurement
        da = make_distance_area(layer, first_geometry(polygon_features))

        project_unit = QgsProject.instance().areaUnits()
        unit_abbrev = QgsUnitTypes.toAbbreviatedString(project_unit)

        crs_area_unit = crs_area_unit_for(layer)

        # Show the preview dialog
        dlg = SplitPreviewDialog(
            parent=self.iface.mainWindow(),
            mode=mode,
            layer=layer,
            polygon_features=polygon_features,
            da=da,
            project_unit=project_unit,
            unit_abbrev=unit_abbrev,
            crs_area_unit=crs_area_unit,
            register_preview_band=self._register_preview_band,
            unregister_preview_band=self._unregister_preview_band
        )
        self._active_split_dialogs.add(dlg)
        setattr(dlg, "_equalyzer_apply_handled", False)

        dlg.accepted.connect(
            lambda d=dlg, m=mode, lyr=layer,
                   dist=da, punit=project_unit, uabbr=unit_abbrev, carea=crs_area_unit:
            self._on_split_dialog_accepted(
                d, m, lyr, list(d.polygon_features), dist, punit, uabbr, carea
            )
        )
        dlg.finished.connect(lambda _res, d=dlg: self._on_split_dialog_finished(d))

        dlg.setModal(True)
        dlg.show()
        dlg.raise_()
        dlg.activateWindow()
        self._log("Split dialog opened (non-blocking mode).", Qgis.MessageLevel.Info, to_bar=True)

    def _on_split_dialog_finished(self, dlg):
        if dlg in self._active_split_dialogs:
            self._active_split_dialogs.remove(dlg)
        try:
            dlg.deleteLater()
        except Exception:
            pass

    def _on_split_dialog_accepted(self, dlg, mode, layer, polygon_features,
                                  da, project_unit, unit_abbrev, crs_area_unit):
        if getattr(dlg, "_equalyzer_apply_handled", False):
            return
        setattr(dlg, "_equalyzer_apply_handled", True)

        self._log("Apply callback entered.", Qgis.MessageLevel.Info, to_bar=True)

        try:
            params = dlg.get_parameters()
        except Exception as e:
            self._report_error("Could not read the dialog settings", e)
            return

        if not polygon_features:
            QMessageBox.warning(
                None, "Equalyzer",
                "No polygon was selected or found under the direction line."
            )
            return

        try:
            self._clear_global_preview_bands()
            self._run_split_apply_from_params(
                mode, layer, polygon_features, da,
                project_unit, unit_abbrev, crs_area_unit,
                params
            )
        except Exception as e:
            self._report_error("Applying the split failed", e)

    def _run_split_apply_from_params(self, mode, layer, polygon_features, da,
                                     project_unit, unit_abbrev, crs_area_unit,
                                     params):
        if not params["direction_points"]:
            QMessageBox.warning(None, "Equalyzer", "No direction line was drawn. Operation cancelled.")
            return

        self._log("Apply started. Computing split parts…", Qgis.MessageLevel.Info, to_bar=True)

        # Deterministic apply path: always recompute from final dialog params.
        # This avoids any dependency on preview-cache/dialog lifecycle ordering.
        pt_a, pt_b = params["direction_points"]
        direction_angle = math.degrees(math.atan2(
            pt_b.y() - pt_a.y(),
            pt_b.x() - pt_a.x()
        ))
        self._log(
            f"Apply direction diagnostics -> drawn: {direction_angle:.2f}°, "
            f"effective cut: {direction_angle:.2f}° (parallel)",
            Qgis.MessageLevel.Info
        )

        engine = _SplitEngine(
            layer=layer,
            polygon_features=polygon_features,
            da=da,
            project_unit=project_unit,
            unit_abbrev=unit_abbrev,
            crs_area_unit=crs_area_unit,
            direction_points=params["direction_points"],
            start_point=params["start_point"],
            mode=mode,
            target_value=params["target_value"],
            precision=params.get("precision", 3),
            bay_settings=params.get("bay_settings")
        )

        try:
            parts_by_feature = engine.compute_parts_by_feature()
        except Exception as e:
            QMessageBox.critical(None, "Equalyzer Error", f"Splitting failed: {e}")
            return
        method_fallback_messages = list(getattr(engine, "fallback_messages", []))

        all_parts = []
        for _, parts in parts_by_feature:
            all_parts.extend(parts)

        if not all_parts:
            QMessageBox.warning(None, "Equalyzer", "No parts were produced. Check your parameters.")
            return

        self._log(f"Split computation produced {len(all_parts)} part(s).", Qgis.MessageLevel.Info, to_bar=True)
        for note in method_fallback_messages:
            self._log(note, Qgis.MessageLevel.Info)

        if params.get("replace_in_source"):
            ok, info, replaced, written = self._replace_in_source_layer(layer, parts_by_feature)
            if not ok:
                QMessageBox.critical(None, "Equalyzer Error", info)
                return
            try:
                layer.removeSelection()
                layer.triggerRepaint()
            except Exception:
                pass
            message = (
                f"Replaced {replaced} polygon(s) in '{layer.name()}' by {written} part(s).\n\n"
                "The change is in the layer's edit buffer: Ctrl+Z takes it back, "
                "Save Layer Edits keeps it."
            )
            if info:
                message += " Edit mode was switched on for this."
            if method_fallback_messages:
                message += "\n\nNotes:\n" + "\n".join(method_fallback_messages)
            self._log(f"Replaced in source layer: {written} part(s).",
                      Qgis.MessageLevel.Info, to_bar=True)
            self._restore_active_layer(layer)
            QMessageBox.information(None, "Equalyzer", message)
            return

        # Output layer: reuse the Split Parts layer of this source layer when
        # there is one, so repeated splits collect in a single layer.
        output_fields, attribute_map = build_output_fields(layer)
        field_names = [f.name() for f in output_fields]

        output_layer = find_split_parts_layer(layer, field_names)
        reused = output_layer is not None
        existing_count = output_layer.featureCount() if reused else 0

        if not reused:
            crs_authid = layer.crs().authid()
            output_layer = QgsVectorLayer(
                f"MultiPolygon?crs={crs_authid}",
                f"Split Parts – {layer.name()}",
                "memory"
            )
            output_layer.setCrs(layer.crs())
            if not output_layer.isValid():
                QMessageBox.critical(None, "Equalyzer Error", "Failed to create output memory layer.")
                return
            output_layer.dataProvider().addAttributes(output_fields)
            output_layer.updateFields()
            output_layer.setCustomProperty("equalyzer/split_parts", "1")
            output_layer.setCustomProperty("equalyzer/source_layer", layer.id())

        provider = output_layer.dataProvider()

        if reused:
            # The layer is already in the project; nothing to add.
            result_layer = output_layer
            memory_added = True
            self._log(
                f"Appending to existing layer '{output_layer.name()}' "
                f"({existing_count} part(s) already present).",
                Qgis.MessageLevel.Info, to_bar=True
            )
        else:
            # Add layer first so Apply always has a visible target layer in project.
            result_layer = QgsProject.instance().addMapLayer(output_layer)
            memory_added = (
                result_layer is not None and result_layer.isValid() and
                output_layer.id() in QgsProject.instance().mapLayers()
            )
            if memory_added:
                self._log("Output layer inserted into project. Writing features…", Qgis.MessageLevel.Info, to_bar=True)
            else:
                self._log(
                    "Output layer could not be inserted before write; will use fallback path if needed.",
                    Qgis.MessageLevel.Warning,
                    to_bar=True
                )

        features_to_add = []
        part_counter = 0

        if da.willUseEllipsoid():
            area_factor = QgsUnitTypes.fromUnitToUnitFactor(
                AREA_SQUARE_METERS, project_unit
            )
        else:
            area_factor = QgsUnitTypes.fromUnitToUnitFactor(crs_area_unit, project_unit)

        for feature, parts in parts_by_feature:
            source_fid = feature.id()
            part_id = 0                      # numbered per source polygon
            for part in parts:
                if part is None or part.isEmpty():
                    continue

                for multi_geom in self._extract_multipolygon_parts(part):
                    if multi_geom.isEmpty():
                        continue

                    part_counter += 1
                    part_id += 1
                    area_display = da.measureArea(multi_geom) * area_factor

                    feat = QgsFeature(output_layer.fields())
                    feat.setGeometry(multi_geom)
                    feat.setAttribute("source_fid", int(source_fid) if source_fid is not None else -1)
                    feat.setAttribute("part_id", part_id)
                    feat.setAttribute("area_val", float(area_display))
                    feat.setAttribute("area_txt", area_label(area_display, project_unit, unit_abbrev))
                    for source_index, output_name in attribute_map:
                        try:
                            feat.setAttribute(output_name, feature.attribute(source_index))
                        except Exception:
                            pass
                    features_to_add.append(feat)

        self._log(f"Prepared {len(features_to_add)} feature(s) for output write.", Qgis.MessageLevel.Info, to_bar=True)

        if features_to_add:
            add_result = provider.addFeatures(features_to_add)
            if isinstance(add_result, tuple):
                add_ok = bool(add_result[0])
            else:
                add_ok = bool(add_result)
        else:
            add_ok = False
            self._log(
                "Primary output prepared 0 features; using the fallback layer.",
                Qgis.MessageLevel.Warning
            )

        output_layer.updateExtents()
        added_count = max(0, output_layer.featureCount() - existing_count)

        if not add_ok and features_to_add:
            self._log(
                f"Provider addFeatures returned failure. Provider error: {provider.lastError()}",
                Qgis.MessageLevel.Warning
            )
        elif not features_to_add:
            self._log("Skipped provider.addFeatures because feature list is empty.", Qgis.MessageLevel.Warning)

        self._log(f"Output layer feature count after write: {added_count}")

        fallback_note = None
        if added_count == 0:
            detail = provider.lastError() if provider.lastError() else "Unknown provider error"
            self._log(
                f"Primary output write produced zero features ({detail}); trying the fallback layer.",
                Qgis.MessageLevel.Warning,
                to_bar=True
            )

            # Remove empty primary layer if it was inserted.
            try:
                # Never remove a layer we were only appending to.
                if (memory_added and not reused
                        and output_layer.id() in QgsProject.instance().mapLayers()):
                    QgsProject.instance().removeMapLayer(output_layer.id())
                    memory_added = False
            except Exception:
                pass

            result_layer, fallback_note = self._create_temporary_output_layer(
                layer, parts_by_feature, da, project_unit, unit_abbrev, crs_area_unit
            )
            if result_layer is None:
                QMessageBox.warning(
                    None,
                    "Equalyzer",
                    "No valid polygon features could be written to the output layer.\n"
                    f"Provider error: {detail}"
                )
                return
            added_count = result_layer.featureCount()
            memory_added = result_layer is not None and result_layer.isValid()
            self._log(fallback_note, Qgis.MessageLevel.Warning, to_bar=True)

        if added_count > 0 and not memory_added:
            self._log(
                "Memory layer add after write failed; trying fallback loader.",
                Qgis.MessageLevel.Warning,
                to_bar=True
            )
            result_layer, fallback_note = self._add_output_layer_with_fallback(output_layer)
            if result_layer is None:
                result_layer, temp_note = self._create_temporary_output_layer(
                    layer, parts_by_feature, da, project_unit, unit_abbrev, crs_area_unit
                )
                if result_layer is None:
                    QMessageBox.critical(
                        None,
                        "Equalyzer Error",
                        "Failed to add output layer to the project.\n"
                        f"Details: {fallback_note}"
                    )
                    return
                fallback_note = temp_note
                self._log(fallback_note, Qgis.MessageLevel.Warning, to_bar=True)

        if result_layer is None:
            QMessageBox.warning(
                None, "Equalyzer",
                "The parts were computed but no output layer is available to show them."
            )
            return

        # Add area labels
        label_settings = QgsPalLayerSettings()
        label_settings.enabled = True
        label_settings.isExpression = False
        label_settings.fieldName = "area_txt"
        text_format = QgsTextFormat()
        text_format.setSize(10)
        text_format.setColor(QColor(Qt.GlobalColor.darkRed))
        label_settings.setFormat(text_format)
        result_layer.setLabeling(QgsVectorLayerSimpleLabeling(label_settings))
        result_layer.setLabelsEnabled(True)
        result_layer.triggerRepaint()

        # Count total parts
        total_parts = added_count
        result_msg = (
            f"Split {len(parts_by_feature)} polygon(s) into {total_parts} part(s).\n"
        )
        if reused:
            result_msg += (
                f"Added to '{output_layer.name()}', which now holds "
                f"{output_layer.featureCount()} part(s).\n"
            )

        if mode == "area":
            result_msg += f"Target area per part: {params['target_value']:.4f} {unit_abbrev}"
        elif mode == "bays":
            settings = params.get("bay_settings", {})
            result_msg += (
                f"Bay size: {settings.get('bay_length', DEFAULT_BAY_LENGTH):.2f} x "
                f"{settings.get('bay_width', DEFAULT_BAY_WIDTH):.2f} m, "
                "direction taken from each strip."
            )
        else:
            result_msg += f"Requested parts per polygon: {int(params['target_value'])}"

        if method_fallback_messages:
            result_msg += "\n\nNotes:\n" + "\n".join(method_fallback_messages)

        if fallback_note:
            result_msg += f"\n\n{fallback_note}"

        self._log("Apply completed. Output layer created.", Qgis.MessageLevel.Info, to_bar=True)
        self._restore_active_layer(layer)
        QMessageBox.information(None, "Equalyzer – Done", result_msg)
