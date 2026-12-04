"""Run the real plugin code from polygon_splitter.py against stubbed QGIS.

Covers what the pure tests cannot reach: the engine's wiring, the metric work
frame for layers whose coordinates are not ground metres, editing the source
layer, and the map tools' clean-up. Needs shapely and PyQt6 or PyQt5.
"""

import importlib.util
import math
import unittest

HAVE_QT = any(importlib.util.find_spec(name) for name in ("PyQt6", "PyQt5"))

if HAVE_QT:
    # Imported only when Qt is there; any other import error is a real failure.
    import os
    import types

    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    import fake_qgis
    from qgis_stub import (
        Canvas, Feature, Layer, Pt, QgsCoordinateReferenceSystem, QgsField, QgsGui,
        QgsProject, Qgis, Rect, click, in_crs, plugin, point_in_crs, strip, to_ground,
    )


def slanted(kerb, depth, slant, rotate=0.0, offset=(0, 0)):
    """Parallelogram strip in ground metres: ends lean `slant` degrees from square."""
    from shapely import affinity
    from shapely.geometry import Polygon
    import math
    shift = depth * math.tan(math.radians(slant))
    shape = Polygon([(0, 0), (kerb, 0), (kerb + shift, depth), (shift, depth)])
    shape = affinity.translate(affinity.rotate(shape, rotate, origin=(0, 0)), *offset)
    return fake_qgis.Geom(shape)


def engine_for(mode, features, target, layer=None, direction=None, bay_settings=None):
    layer = layer or Layer("EPSG:28992", features=features)
    da = plugin.make_distance_area(layer, plugin.first_geometry(features))
    direction = direction or [Pt(0, 0), Pt(1, 0)]
    return plugin._SplitEngine(
        layer, features, da, Qgis.AreaUnit.SquareMeters, "m²",
        plugin.crs_area_unit_for(layer), direction, None, mode, target,
        precision=3, bay_settings=bay_settings,
    )


def shapes(parts):
    return {tuple(fake_qgis.edge_angles(p)) for p in parts}


@unittest.skipUnless(HAVE_QT, "PyQt6 or PyQt5 is needed to import polygon_splitter.py")
class EngineWiring(unittest.TestCase):

    def test_count_mode_gives_equal_parts(self):
        engine = engine_for("count", [Feature(1, strip(40, 2.5, 0))], 8,
                            direction=[Pt(0, 0), Pt(0, 1)])
        out = engine.compute_parts_by_feature()
        areas = [p.area() for p in out[0][1]]
        self.assertEqual(len(areas), 8)
        self.assertLess(max(areas) - min(areas), 1e-9)

    def test_bays_batch_with_mixed_orientations(self):
        feats = [Feature(1, strip(40.0, 2.5, 20)),               # parallel -> 8
                 Feature(2, strip(17.5, 5.0, -63, (100, 0))),   # perpendicular -> 7
                 Feature(3, strip(17.86, 2.4, 137, (0, 100)))]  # parallel -> 3
        expect = {1: 8, 2: 7, 3: 3}
        engine = engine_for("bays", feats, 0)
        out = engine.compute_parts_by_feature()
        self.assertEqual(len(out), 3)
        for feature, parts in out:
            with self.subTest(fid=feature.id()):
                self.assertEqual(len(parts), expect[feature.id()])
                areas = [p.area() for p in parts]
                self.assertLess(max(areas) - min(areas), 1e-9)
                self.assertEqual(len(shapes(parts)), 1)          # all the same rectangle
        self.assertEqual(engine.bay_plans[2].orientation, "perpendicular")
        self.assertTrue(any("5.95" in m for m in engine.fallback_messages))

    def test_parallelogram_bays_follow_the_ends(self):
        feats = [Feature(1, slanted(20, 5, 30, rotate=10)),
                 Feature(2, strip(17.5, 5.0, 10, (0, 50)))]       # rectangle next to it
        engine = engine_for("bays", feats, 0)
        out = dict((f.id(), parts) for f, parts in engine.compute_parts_by_feature())
        self.assertEqual(len(out[1]), 7)
        self.assertEqual(shapes(out[1]), {(10.0, 70.0)})          # kerb 10, ends 10 + 60
        self.assertEqual(len(out[2]), 7)
        self.assertEqual(shapes(out[2]), {(10.0, 100.0)})          # still square

    def test_dust_filter_is_relative_to_the_polygon(self):
        engine = engine_for("count", [Feature(1, strip(0.004, 0.00025, 0))], 4,
                            direction=[Pt(0, 0), Pt(0, 1)])
        self.assertEqual(len(engine.compute_parts_by_feature()[0][1]), 4)

    def test_orientation_override_reaches_the_engine(self):
        engine = engine_for("bays", [Feature(1, strip(60.0, 3.5, 0))], 0,
                            bay_settings={"orientation": "perpendicular"})
        self.assertEqual(len(engine.compute_parts_by_feature()[0][1]), 24)


@unittest.skipUnless(HAVE_QT, "PyQt6 or PyQt5 is needed to import polygon_splitter.py")
class NonMetricLayers(unittest.TestCase):
    """Layers whose coordinates are not ground metres go through a work frame."""

    def setUp(self):
        QgsProject.ellipsoid_setting = "NONE"

    def test_rd_new_is_used_as_it_is(self):
        layer = Layer("EPSG:28992")
        self.assertTrue(plugin.locally_metric(layer, strip(40, 2.5, 0)))
        self.assertEqual(plugin.metric_work_transforms(layer, strip(40, 2.5, 0)), (None, None, None))

    def test_degrees_and_web_mercator_are_not_metric(self):
        for authid in ("EPSG:4326", "EPSG:3857"):
            with self.subTest(crs=authid):
                layer = Layer(authid)
                geom = in_crs(strip(40, 2.5, 30), authid)
                self.assertFalse(plugin.locally_metric(layer, geom))
                self.assertIsNotNone(plugin.metric_work_transforms(layer, geom)[0])

    def test_count_mode_in_degrees_cuts_parallel_to_the_drawn_line(self):
        # A 40 x 2.5 m strip at 67 degrees; the user draws the direction line
        # along its short side, so the parts must be rectangles on the ground.
        ground = strip(40.0, 2.5, 67)
        layer = Layer("EPSG:4326")
        feature = Feature(1, in_crs(ground, "EPSG:4326"))
        short_side = [point_in_crs(0, 0, "EPSG:4326"),
                      point_in_crs(-2.5 * 0.9205, 2.5 * 0.3907, "EPSG:4326")]  # 157 degrees
        engine = engine_for("count", [feature], 8, layer=layer, direction=short_side)
        parts = [to_ground(p, "EPSG:4326") for p in engine.compute_parts_by_feature()[0][1]]
        self.assertEqual(len(parts), 8)
        for part in parts:
            self.assertEqual(fake_qgis.edge_angles(part), [67.0, 157.0])

    def test_bays_in_degrees(self):
        ground = strip(17.5, 5.0, 30)
        layer = Layer("EPSG:4326")
        engine = engine_for("bays", [Feature(1, in_crs(ground, "EPSG:4326"))], 0, layer=layer)
        parts = [to_ground(p, "EPSG:4326") for p in engine.compute_parts_by_feature()[0][1]]
        self.assertEqual(len(parts), 7)
        self.assertEqual(shapes(parts), {(30.0, 120.0)})

    def test_parallelogram_in_degrees(self):
        # the slant has to be read on the ground, not in degrees
        layer = Layer("EPSG:4326")
        geom = in_crs(slanted(20, 5, 30, rotate=10), "EPSG:4326")
        engine = engine_for("bays", [Feature(1, geom)], 0, layer=layer)
        parts = [to_ground(p, "EPSG:4326") for p in engine.compute_parts_by_feature()[0][1]]
        self.assertEqual(len(parts), 7)
        self.assertEqual(shapes(parts), {(10.0, 70.0)})

    def test_bays_in_web_mercator(self):
        # Mercator "metres" are 1.6 times too long here: without the work frame
        # a 5 m deep strip measures 8.1 m and is recognised as neither kind.
        ground = strip(17.5, 5.0, 30)
        layer = Layer("EPSG:3857")
        engine = engine_for("bays", [Feature(1, in_crs(ground, "EPSG:3857"))], 0, layer=layer)
        parts = engine.compute_parts_by_feature()[0][1]
        self.assertEqual(len(parts), 7)
        self.assertEqual(engine.bay_plans[1].orientation, "perpendicular")

    def test_areas_are_ground_square_metres(self):
        ground = strip(17.5, 5.0, 30)
        for authid in ("EPSG:4326", "EPSG:3857", "EPSG:28992"):
            with self.subTest(crs=authid):
                layer = Layer(authid)
                geom = in_crs(ground, authid)
                da = plugin.make_distance_area(layer, geom)
                self.assertAlmostEqual(da.measureArea(geom), 87.5, places=6)

    def test_project_ellipsoid_is_honoured_for_metric_layers(self):
        QgsProject.ellipsoid_setting = "EPSG:7004"
        da = plugin.make_distance_area(Layer("EPSG:28992"), strip(10, 10, 0))
        self.assertTrue(da.willUseEllipsoid())
        QgsProject.ellipsoid_setting = "NONE"
        da = plugin.make_distance_area(Layer("EPSG:28992"), strip(10, 10, 0))
        self.assertFalse(da.willUseEllipsoid())


@unittest.skipUnless(HAVE_QT, "PyQt6 or PyQt5 is needed to import polygon_splitter.py")
class ReplaceInSourceLayer(unittest.TestCase):

    def setUp(self):
        self.splitter = plugin.PolygonSplitter(plugin.iface)

    def parts_for(self, layer, features):
        return engine_for("bays", features, 0, layer=layer).compute_parts_by_feature()

    def test_bays_replace_the_strip_and_inherit_attributes(self):
        strip_feature = Feature(7, strip(17.5, 5.0, 0), attrs=["P-zone", 42])
        layer = Layer("EPSG:28992", wkb_type=3, features=[strip_feature], editable=True)
        ok, switched_on, replaced, written = self.splitter._replace_in_source_layer(
            layer, self.parts_for(layer, [strip_feature]))
        self.assertTrue(ok)
        self.assertFalse(switched_on)
        self.assertEqual((replaced, written), (1, 7))
        self.assertNotIn(7, layer.features)
        self.assertEqual(len(layer.features), 7)
        for f in layer.features.values():
            self.assertEqual(f.geometry().g.geom_type, "Polygon")   # fitted to a Polygon layer
            self.assertEqual((f.attribute(0), f.attribute(1)), ("P-zone", 42))
        self.assertEqual(layer.log, ["begin", "add 7", "delete [7]", "end"])

    def test_never_saves_behind_the_users_back(self):
        strip_feature = Feature(7, strip(17.5, 5.0, 0), attrs=["x"])
        layer = Layer("EPSG:28992", features=[strip_feature], editable=False)
        ok, switched_on, _, _ = self.splitter._replace_in_source_layer(
            layer, self.parts_for(layer, [strip_feature]))
        self.assertTrue(ok)
        self.assertTrue(switched_on)
        self.assertTrue(layer.editable)
        self.assertNotIn("commit", layer.log)

    def test_a_refused_edit_is_taken_back_completely(self):
        strip_feature = Feature(7, strip(17.5, 5.0, 0), attrs=["x"])
        layer = Layer("EPSG:28992", features=[strip_feature], editable=True, accept_adds=False)
        ok, message, _, _ = self.splitter._replace_in_source_layer(
            layer, self.parts_for(layer, [strip_feature]))
        self.assertFalse(ok)
        self.assertIn("destroy", layer.log)
        self.assertNotIn("end", layer.log)
        self.assertEqual(list(layer.features), [7])                  # as before

    def test_a_single_bay_strip_is_left_alone(self):
        single = Feature(7, strip(5.0, 2.5, 0), attrs=["x"])
        double = Feature(8, strip(10.0, 2.5, 0, (0, 20)), attrs=["y"])
        layer = Layer("EPSG:28992", features=[single, double], editable=True)
        ok, _, replaced, written = self.splitter._replace_in_source_layer(
            layer, self.parts_for(layer, [single, double]))
        self.assertTrue(ok)
        self.assertEqual((replaced, written), (1, 2))
        self.assertIn(7, layer.features)


@unittest.skipUnless(HAVE_QT, "PyQt6 or PyQt5 is needed to import polygon_splitter.py")
class MapTools(unittest.TestCase):

    def test_line_tool_hands_back_the_previous_tool_and_snapping(self):
        previous = object()
        canvas = Canvas(previous_tool=previous)
        before = dict(canvas.snapping.cfg.state)
        received = []
        tool = plugin.LineDrawTool(canvas, received.append)
        canvas.setMapTool(tool)
        self.assertTrue(canvas.snapping.cfg.state["enabled"])        # snapping on while drawing
        tool.canvasReleaseEvent(click(Pt(0, 0)))
        tool.canvasReleaseEvent(click(Pt(3, 4)))
        self.assertEqual(len(received[0]), 2)
        self.assertIs(canvas.mapTool(), previous)
        self.assertEqual(canvas.snapping.cfg.state, before)

    def test_escape_also_restores(self):
        previous = object()
        canvas = Canvas(previous_tool=previous)
        received = []
        tool = plugin.LineDrawTool(canvas, received.append)
        canvas.setMapTool(tool)
        tool.canvasReleaseEvent(click(Pt(0, 0), right=True))
        self.assertEqual(received, [None])
        self.assertIs(canvas.mapTool(), previous)

    def test_without_a_previous_tool_the_canvas_is_left_empty(self):
        canvas = Canvas(previous_tool=None)
        tool = plugin.PointSelectTool(canvas, lambda p: None)
        canvas.setMapTool(tool)
        tool.canvasReleaseEvent(click(Pt(1, 1)))
        self.assertIsNone(canvas.mapTool())


@unittest.skipUnless(HAVE_QT, "PyQt6 or PyQt5 is needed to import polygon_splitter.py")
class Picking(unittest.TestCase):

    def test_longest_crossing_wins(self):
        a = Feature(1, strip(20, 5, 0))
        b = Feature(2, strip(20, 5, 0, (0, 6)))
        layer = Layer("EPSG:28992", features=[a, b])
        # crosses a over 5 m and only clips b's corner
        line = [Pt(10, -1), Pt(10.5, 7)]
        self.assertEqual(plugin.pick_feature_under_line(layer, line).id(), 1)

    def test_line_beside_everything_falls_back_to_the_first_click(self):
        a = Feature(1, strip(20, 5, 0))
        layer = Layer("EPSG:28992", features=[a])
        self.assertIsNone(plugin.pick_feature_under_line(layer, [Pt(30, 30), Pt(40, 40)]))
        self.assertEqual(plugin.pick_feature_under_line(layer, [Pt(2, 2), Pt(2, 2.0001)]).id(), 1)


def crooked(length=17.5, depth=5.0, rotate=0.0, lean=4.0, offset=(0, 0)):
    """A strip drawn by hand: corners a few degrees off square."""
    from shapely import affinity
    from shapely.geometry import Polygon
    shift = depth * math.tan(math.radians(lean))
    shape = Polygon([(0, 0), (length, 0), (length + shift * 0.4, depth), (shift, depth)])
    return fake_qgis.Geom(affinity.translate(affinity.rotate(shape, rotate, origin=(0, 0)), *offset))


def corners(geom):
    from qgis_stub import _corner_angles
    shape = geom.g
    if shape.geom_type == "MultiPolygon":       # a multi-polygon layer gets multi geometries
        (shape,) = shape.geoms
    return _corner_angles(shape)


class FakeIface:
    """The parts of QgisInterface that squaring corners touches."""

    def __init__(self, layer=None):
        self.layer = layer
        self.messages = []
        self.registered = []

    def activeLayer(self):
        return self.layer

    def messageBar(self):
        return types.SimpleNamespace(
            pushMessage=lambda title, text, level, duration=0: self.messages.append((level, text)))

    def mainWindow(self):
        return types.SimpleNamespace(findChildren=lambda cls: [])

    def mapCanvas(self):
        return None

    def registerMainWindowAction(self, action, default):
        self.registered.append((action.objectName(), default))
        if default:
            from qgis.PyQt.QtGui import QKeySequence
            action.setShortcut(QKeySequence(default))

    def unregisterMainWindowAction(self, action):
        self.registered = [r for r in self.registered if r[0] != action.objectName()]


@unittest.skipUnless(HAVE_QT, "PyQt6 or PyQt5 is needed to import polygon_splitter.py")
class SquareCorners(unittest.TestCase):

    def setUp(self):
        QgsProject.ellipsoid_setting = "NONE"

    def run_square(self, layer, selected):
        layer.selected = selected
        iface = FakeIface(layer)
        plugin.PolygonSplitter(iface)._square_selection()
        return iface.messages

    def assertSquare(self, geom, places=6):
        for angle in corners(geom):
            self.assertAlmostEqual(angle, 90.0, places=places)

    def test_crooked_strip_gets_right_angles(self):
        layer = Layer("EPSG:28992", wkb_type=3,
                      features=[Feature(1, crooked(rotate=23), attrs=["x"])], editable=True)
        messages = self.run_square(layer, [1])
        self.assertSquare(layer.features[1].geometry())
        self.assertEqual(layer.features[1].geometry().g.geom_type, "Polygon")
        self.assertEqual(layer.log, ["begin", "geometry 1", "end"])
        self.assertNotIn("commit", layer.log)
        self.assertEqual(messages[-1][0], Qgis.MessageLevel.Success)
        self.assertIn("Squared 1 polygon", messages[-1][1])

    def test_only_the_selection_changes(self):
        first, second = crooked(), crooked(offset=(0, 20))
        layer = Layer("EPSG:28992", features=[Feature(1, first), Feature(2, second)], editable=True)
        self.run_square(layer, [2])
        self.assertIs(layer.features[1].geometry(), first)
        self.assertSquare(layer.features[2].geometry())

    def test_parallelogram_ends_are_left_alone(self):
        shape = slanted(20, 5, 30)
        layer = Layer("EPSG:28992", features=[Feature(1, shape)], editable=True)
        messages = self.run_square(layer, [1])
        self.assertIs(layer.features[1].geometry(), shape)
        self.assertEqual(layer.log, [])
        self.assertIn("Nothing to square", messages[-1][1])

    def test_without_a_selection_nothing_happens(self):
        layer = Layer("EPSG:28992", features=[Feature(1, crooked())], editable=True)
        messages = self.run_square(layer, [])
        self.assertEqual(layer.log, [])
        self.assertEqual(messages[-1][0], Qgis.MessageLevel.Warning)

    def test_right_angles_on_the_ground_for_a_layer_in_degrees(self):
        # squaring in degrees would give right angles in degrees, which are
        # 10 to 20 degrees off on the ground at 52 degrees north
        ground = crooked(rotate=31)
        layer = Layer("EPSG:4326", features=[Feature(1, in_crs(ground, "EPSG:4326"))], editable=True)
        self.run_square(layer, [1])
        self.assertSquare(to_ground(layer.features[1].geometry(), "EPSG:4326"), places=4)

    def test_a_refused_edit_is_taken_back(self):
        shape = crooked()
        layer = Layer("EPSG:28992", features=[Feature(1, shape)], editable=True, accept_adds=False)
        messages = self.run_square(layer, [1])
        self.assertIs(layer.features[1].geometry(), shape)
        self.assertIn("destroy", layer.log)
        self.assertEqual(messages[-1][0], Qgis.MessageLevel.Critical)

    def test_edit_mode_is_switched_on_but_nothing_is_saved(self):
        layer = Layer("EPSG:28992", features=[Feature(1, crooked())], editable=False)
        messages = self.run_square(layer, [1])
        self.assertTrue(layer.editable)
        self.assertNotIn("commit", layer.log)
        self.assertIn("Edit mode was switched on", messages[-1][1])


@unittest.skipUnless(HAVE_QT, "PyQt6 or PyQt5 is needed to import polygon_splitter.py")
class SquareShortcut(unittest.TestCase):

    @classmethod
    def setUpClass(cls):
        from qgis.PyQt.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])

    def setUp(self):
        QgsGui.manager.taken.clear()

    def claim(self):
        from qgis.PyQt.QtGui import QAction
        action = QAction("Square Corners")
        action.setObjectName("mEqualyzerSquareCorners")
        iface = FakeIface()
        taken = plugin.PolygonSplitter(iface)._claim_shortcut(action, "Q")
        return taken, action, iface

    def test_q_is_taken_when_free(self):
        taken, action, iface = self.claim()
        self.assertTrue(taken)
        self.assertEqual(iface.registered, [("mEqualyzerSquareCorners", "Q")])
        self.assertEqual(action.shortcut().toString(), "Q")

    def test_q_is_left_alone_when_qgis_uses_it(self):
        QgsGui.manager.taken["Q"] = types.SimpleNamespace(
            text=lambda: "&Quick thing", objectName=lambda: "mQuick")
        taken, action, iface = self.claim()
        self.assertFalse(taken)
        self.assertEqual(iface.registered, [("mEqualyzerSquareCorners", "")])
        self.assertEqual(action.shortcut().toString(), "")
        self.assertIn("Q is taken", action.toolTip())

    def test_our_own_earlier_action_does_not_block_q(self):
        QgsGui.manager.taken["Q"] = types.SimpleNamespace(
            text=lambda: "Square Corners", objectName=lambda: "mEqualyzerSquareCorners")
        taken, _, _ = self.claim()
        self.assertTrue(taken)



@unittest.skipUnless(HAVE_QT, "PyQt6 or PyQt5 is needed to import polygon_splitter.py")
class DoubleRows(unittest.TestCase):
    """A block twice a bay length deep becomes two rows nose to nose."""

    def setUp(self):
        QgsProject.ellipsoid_setting = "NONE"

    def check(self, parts):
        self.assertEqual(len(parts), 8)
        for part in parts:
            self.assertAlmostEqual(part.area(), 10.6 * 4.9 / 4, places=3)
            # 2.65 m wide and 4.9 m deep: half the block, not a slice through it
            corners = list(part.g.minimum_rotated_rectangle.exterior.coords)
            sides = sorted(math.dist(corners[i], corners[i + 1]) for i in range(2))
            self.assertAlmostEqual(sides[0], 2.65, places=3)
            self.assertAlmostEqual(sides[1], 4.9, places=3)
        self.assertEqual(shapes(parts), {(25.0, 115.0)})

    def test_double_row_in_rd(self):
        engine = engine_for("bays", [Feature(1, strip(10.6, 9.8, 25))], 0)
        self.check(engine.compute_parts_by_feature()[0][1])

    def test_double_row_in_degrees(self):
        layer = Layer("EPSG:4326")
        geom = in_crs(strip(10.6, 9.8, 25, offset=(300, 200)), "EPSG:4326")
        engine = engine_for("bays", [Feature(1, geom)], 0, layer=layer)
        self.check([to_ground(p, "EPSG:4326") for p in engine.compute_parts_by_feature()[0][1]])

    def test_narrow_kerb_strip_in_the_engine(self):
        engine = engine_for("bays", [Feature(1, strip(48.2, 1.91, 0))], 0)
        self.assertEqual(len(engine.compute_parts_by_feature()[0][1]), 10)



def curved_strip(length=38.0, depth=4.4, bend=17.0, n=40):
    """Ground-metre strip bending `bend` degrees around a centre at (500, 300)."""
    from shapely import affinity
    from shapely.geometry import Polygon
    th = math.radians(bend)
    radius = length / th
    angles = [-th / 2 + th * i / n for i in range(n + 1)]
    outer = [((radius + depth / 2) * math.sin(t), (radius + depth / 2) * math.cos(t)) for t in angles]
    inner = [((radius - depth / 2) * math.sin(t), (radius - depth / 2) * math.cos(t))
             for t in reversed(angles)]
    return fake_qgis.Geom(affinity.translate(Polygon(outer + inner), 500, 300))


@unittest.skipUnless(HAVE_QT, "PyQt6 or PyQt5 is needed to import polygon_splitter.py")
class CurvedStripsInTheEngine(unittest.TestCase):
    """Curved strips are cut like a fan, in whatever CRS the layer has."""

    def setUp(self):
        QgsProject.ellipsoid_setting = "NONE"

    def check(self, parts, ground):
        self.assertEqual(len(parts), 15)
        for part in parts:
            self.assertAlmostEqual(part.area(), ground.area() / 15, delta=1e-3)
        for left, right in zip(parts, parts[1:]):
            (ax, ay), (bx, by) = list(left.g.intersection(right.g).coords)[:2]
            ax, ay, bx, by = ax - 500, ay - 300, bx - 500, by - 300
            self.assertLess(abs(ax * by - ay * bx) / (math.hypot(ax, ay) * math.hypot(bx, by)), 1e-4)

    def test_curved_strip_in_rd(self):
        ground = curved_strip()
        engine = engine_for("bays", [Feature(1, ground)], 0)
        self.check(engine.compute_parts_by_feature()[0][1], ground)
        self.assertIn("following the curve (17°)", engine.bay_plans[1].describe())

    def test_curved_strip_in_degrees(self):
        ground = curved_strip()
        layer = Layer("EPSG:4326")
        engine = engine_for("bays", [Feature(1, in_crs(ground, "EPSG:4326"))], 0, layer=layer)
        parts = [to_ground(p, "EPSG:4326") for p in engine.compute_parts_by_feature()[0][1]]
        self.check(parts, ground)

    def test_straight_cuts_when_the_fan_does_not_work_out(self):
        saved = plugin.fan_cut
        plugin.fan_cut = lambda shape, count: None
        try:
            engine = engine_for("bays", [Feature(1, curved_strip())], 0)
            parts = engine.compute_parts_by_feature()[0][1]
        finally:
            plugin.fan_cut = saved
        self.assertEqual(len(parts), 15)          # the honest count, cut straight
        self.assertTrue(any("cut straight" in m for m in engine.fallback_messages))


class BgtIface(FakeIface if HAVE_QT else object):
    """FakeIface with a map canvas showing `view` (xmin, ymin, xmax, ymax)."""

    def __init__(self, layer, view, view_crs="EPSG:28992"):
        super().__init__(layer)
        rect = Rect(*view)
        crs = QgsCoordinateReferenceSystem(view_crs)
        self.canvas = types.SimpleNamespace(
            extent=lambda: rect,
            mapSettings=lambda: types.SimpleNamespace(destinationCrs=lambda: crs))

    def mapCanvas(self):
        return self.canvas


@unittest.skipUnless(HAVE_QT, "PyQt6 or PyQt5 is needed to import polygon_splitter.py")
class FetchBgt(unittest.TestCase):
    """The fifth button, against a fake PDOK serving real Spijkenisse areas."""

    @classmethod
    def setUpClass(cls):
        from qgis.PyQt.QtWidgets import QApplication
        cls.app = QApplication.instance() or QApplication([])
        import fake_pdok
        cls.fake_pdok = fake_pdok
        cls.view = fake_pdok.extent_of(fake_pdok.fixture())

    def setUp(self):
        QgsProject.ellipsoid_setting = "NONE"
        self.pdok = self.fake_pdok.FakePdok(plugin.bgt.BgtError)
        self.saved_get = plugin.bgt.qgis_get
        plugin.bgt.qgis_get = self.pdok

    def tearDown(self):
        plugin.bgt.qgis_get = self.saved_get

    def layer(self, authid="EPSG:28992", **kwargs):
        from qgis.PyQt.QtCore import QMetaType
        fields = [QgsField("lokaal_id"), QgsField("functie"),
                  QgsField("aantal", QMetaType.Type.Int), QgsField("opmerking")]
        return Layer(authid, wkb_type=3, fields=fields, **kwargs)

    def fetch(self, layer, view=None, view_crs="EPSG:28992"):
        iface = BgtIface(layer, view or self.view, view_crs)
        plugin.PolygonSplitter(iface)._fetch_bgt()
        return iface.messages

    def test_current_areas_land_in_the_layer_selected(self):
        layer = self.layer()
        messages = self.fetch(layer)
        self.assertEqual(len(layer.features), 8)
        self.assertEqual(sorted(layer.selected), sorted(layer.added))
        self.assertEqual(layer.log, ["startEditing", "begin", "add 8", "end"])
        self.assertIn("8 BGT parking area(s) added", messages[-1][1])
        self.assertIn("Edit mode was switched on", messages[-1][1])

    def test_text_fields_with_a_bgt_name_are_filled(self):
        layer = self.layer()
        self.fetch(layer)
        ids = {f["properties"]["lokaal_id"] for f in self.fake_pdok.fixture()}
        for feature in layer.features.values():
            self.assertIn(feature.attribute(0), ids)
            self.assertEqual(feature.attribute(1), "parkeervlak")
            self.assertIsNone(feature.attribute(2))      # numeric field: left alone
            self.assertIsNone(feature.attribute(3))      # no BGT property of that name

    def test_fetching_again_adds_nothing(self):
        layer = self.layer()
        self.fetch(layer)
        messages = self.fetch(layer)
        self.assertEqual(len(layer.features), 8)
        self.assertIn("already in", messages[-1][1])

    def test_outlines_are_lighter_but_the_same(self):
        layer = self.layer()
        self.fetch(layer)
        big = self.fake_pdok.role("big")
        from shapely.geometry import shape
        source = shape(big["geometry"])
        mine = [f.geometry() for f in layer.features.values()
                if f.attribute(0) == big["properties"]["lokaal_id"]][0]
        self.assertLess(len(mine.g.exterior.coords), 30)
        self.assertAlmostEqual(mine.area(), source.area, delta=0.5)

    def test_layer_in_degrees_gets_them_in_degrees(self):
        layer = self.layer("EPSG:4326")
        self.fetch(layer)
        big = self.fake_pdok.role("big")
        from shapely.geometry import shape
        mine = [f.geometry() for f in layer.features.values()
                if f.attribute(0) == big["properties"]["lokaal_id"]][0]
        self.assertLess(abs(mine.boundingBox().xMinimum()), 180)
        self.assertAlmostEqual(to_ground(mine, "EPSG:4326").area(),
                               shape(big["geometry"]).area, delta=0.5)

    def test_view_in_another_crs_asks_for_the_same_area(self):
        x0, y0, x1, y1 = self.view
        a, b = point_in_crs(x0, y0, "EPSG:4326"), point_in_crs(x1, y1, "EPSG:4326")
        layer = self.layer()
        self.fetch(layer, (a.x(), a.y(), b.x(), b.y()), "EPSG:4326")
        self.assertEqual(len(layer.features), 8)

    def test_outside_the_netherlands(self):
        layer = self.layer()
        messages = self.fetch(layer, (400000, 100000, 400400, 100400))
        self.assertEqual(layer.features, {})
        self.assertIn("Netherlands only", messages[-1][1])
        self.assertEqual(self.pdok.urls, [])

    def test_no_polygon_layer(self):
        messages = self.fetch(None)
        self.assertIn("Make the polygon layer active", messages[-1][1])

    def test_refused_edit_is_rolled_back(self):
        layer = self.layer(accept_adds=False)
        messages = self.fetch(layer)
        self.assertEqual(layer.features, {})
        self.assertEqual(layer.log[-2:], ["destroy", "rollBack"])
        self.assertEqual(messages[-1][0], Qgis.MessageLevel.Critical)

    def test_pdok_trouble_is_reported_not_raised(self):
        def offline(url):
            raise plugin.bgt.BgtError("PDOK did not answer: host not found")
        plugin.bgt.qgis_get = offline
        layer = self.layer()
        messages = self.fetch(layer)
        self.assertEqual(layer.features, {})
        self.assertIn("host not found", messages[-1][1])


if __name__ == "__main__":
    unittest.main()
