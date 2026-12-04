"""Tests for parking.py. Run from the plugin folder:

    python -m unittest discover -s tests -v
"""

import math
import unittest

from shapely import affinity
from shapely.geometry import LineString, Polygon

import fake_qgis

fake_qgis.install()

from equal_parts import split_into_equal_parts  # noqa: E402
from fake_qgis import Geom, edge_angles  # noqa: E402
from parking import (  # noqa: E402
    AMBIGUOUS, PARALLEL, PERPENDICULAR, axis_angle_degrees, choose_count,
    convex_hull, end_slant, fan_bays, min_width_axis, plan_bays, plan_strip, split_rows,
    strip_axis,
)


def parallelogram(kerb, depth, slant, rotate=0.0, slant_far=None):
    """Strip with kerb sides of `kerb` m whose ends lean `slant` degrees from
    square; `slant_far` gives the far end its own slant."""
    near = depth * math.tan(math.radians(slant))
    far = near if slant_far is None else depth * math.tan(math.radians(slant_far))
    shape = Polygon([(0, 0), (kerb, 0), (kerb + far, depth), (near, depth)])
    return affinity.rotate(shape, rotate, origin=(0, 0))


def strip(length, depth, angle):
    """A length x depth rectangle rotated by angle degrees about the origin."""
    return affinity.rotate(Polygon([(0, 0), (length, 0), (length, depth), (0, depth)]),
                           angle, origin=(0, 0))


class Counting(unittest.TestCase):

    def test_prefers_roomy_bays_over_bays_under_the_minimum(self):
        # 17.86 m is 3.57 bays of 5 m: four would be 4.47 m, three are 5.95 m
        count, ok = choose_count(17.86, 5.0, 4.80, 7.5)
        self.assertEqual((count, ok), (3, True))

    def test_exact_multiple(self):
        self.assertEqual(choose_count(20.0, 5.0, 4.80, 7.5), (4, True))

    def test_on_the_minimum_is_still_acceptable(self):
        self.assertEqual(choose_count(14.40, 5.0, 4.80, 7.5), (3, True))

    def test_just_under_the_minimum_rounds_down(self):
        self.assertEqual(choose_count(14.20, 5.0, 4.80, 7.5), (2, True))

    def test_never_collapses_into_one_huge_bay(self):
        # 9.5 m: one bay of 9.5 breaks the maximum, two of 4.75 break the
        # minimum; the size closest to nominal wins and the caller is told
        self.assertEqual(choose_count(9.5, 5.0, 4.80, 7.5), (2, False))

    def test_shorter_than_one_bay(self):
        self.assertEqual(choose_count(3.0, 5.0, 4.80, 7.5), (1, False))


class Planning(unittest.TestCase):

    def test_orientation_follows_the_depth(self):
        self.assertEqual(plan_bays(40.0, 2.5).orientation, PARALLEL)
        self.assertEqual(plan_bays(40.0, 5.0).orientation, PERPENDICULAR)
        self.assertEqual(plan_bays(40.0, 2.05).orientation, PARALLEL)     # -18 %
        self.assertEqual(plan_bays(40.0, 1.9).orientation, PARALLEL)      # BGT kerb strip
        self.assertEqual(plan_bays(40.0, 1.6).orientation, AMBIGUOUS)     # too shallow
        self.assertEqual(plan_bays(60.0, 3.5).orientation, AMBIGUOUS)     # in between

    def test_counts(self):
        cases = [
            (40.2, 2.4, 8), (92.4, 5.1, 37), (17.5, 5.0, 7), (17.86, 2.4, 3),
            (17.0, 5.0, 7),    # 2.43 m, just above the 2.40 minimum
            (16.5, 5.0, 6),    # 7 would be 2.36 m, under the minimum
        ]
        for length, depth, expected in cases:
            with self.subTest(length=length, depth=depth):
                self.assertEqual(plan_bays(length, depth).count, expected)

    def test_override_beats_inference(self):
        plan = plan_bays(60.0, 3.5, orientation=PERPENDICULAR)
        self.assertEqual(plan.orientation, PERPENDICULAR)
        self.assertEqual(plan.count, 24)

    def test_warnings(self):
        self.assertTrue(any("bounding rectangle" in w for w in plan_bays(40.0, 2.4, fit=0.72).warnings))
        self.assertTrue(any("only one bay" in w for w in plan_bays(5.2, 2.5).warnings))
        self.assertTrue(any("instead of the nominal" in w for w in plan_bays(17.86, 2.4).warnings))
        self.assertEqual(plan_bays(20.0, 2.5).warnings, [])


class Axis(unittest.TestCase):

    def test_hull_of_a_square_with_interior_points(self):
        hull = convex_hull([(0, 0), (4, 0), (4, 4), (0, 4), (2, 2), (1, 3)])
        self.assertEqual(len(hull), 4)

    def test_min_width_axis_finds_the_long_side(self):
        for angle in (0, 23, 67, 112, 160):
            with self.subTest(angle=angle):
                shape = strip(40.0, 2.5, angle)
                along, across, length, width, _ = min_width_axis(convex_hull(shape.exterior.coords))
                self.assertAlmostEqual(length, 40.0, places=6)
                self.assertAlmostEqual(width, 2.5, places=6)
                self.assertAlmostEqual(math.degrees(math.atan2(along[1], along[0])) % 180,
                                       angle % 180, places=6)

    def test_strip_axis_is_square_to_the_strip(self):
        for angle in (0, 23, 67, 112):
            with self.subTest(angle=angle):
                cut_points, length, depth, fit = strip_axis(Geom(strip(40.0, 2.5, angle)))
                self.assertAlmostEqual(length, 40.0, places=6)
                self.assertAlmostEqual(depth, 2.5, places=6)
                self.assertAlmostEqual(fit, 1.0, places=6)
                self.assertAlmostEqual(axis_angle_degrees(cut_points) % 180, (angle + 90) % 180, places=6)

    def test_skewed_parallelogram_still_gets_square_bays(self):
        # long sides at 67 degrees, end edges skewed by 28 degrees
        u = (math.cos(math.radians(67)), math.sin(math.radians(67)))
        end = 67 - 90 + 28
        v = (math.cos(math.radians(end)) * 8.5, math.sin(math.radians(end)) * 8.5)
        shape = Polygon([(0, 0), (u[0] * 45, u[1] * 45),
                         (u[0] * 45 + v[0], u[1] * 45 + v[1]), (v[0], v[1])])
        cut_points, length, depth, fit = strip_axis(Geom(shape))
        self.assertAlmostEqual(axis_angle_degrees(cut_points) % 180, 157.0, places=6)
        result = split_into_equal_parts(Geom(shape), 9, axis_angle_degrees(cut_points),
                                        lambda g: g.area())
        for part in result.parts[1:-1]:             # end pieces inherit the skew
            self.assertEqual(edge_angles(part), [67.0, 157.0])

    def test_usable_length_ignores_the_slant(self):
        # 15 m of kerb with ends leaning 25 degrees: the full extent along the
        # kerb is 17.33 m, the usable length along the middle is 15 m
        cut_points, length, depth, fit = strip_axis(Geom(parallelogram(15, 5, 25, rotate=8)))
        self.assertAlmostEqual(length, 15.0, places=6)
        self.assertAlmostEqual(depth, 5.0, places=6)

    def test_measure_callable_is_used_for_sizes(self):
        scale = 111320.0
        shape = affinity.scale(strip(40.0, 2.5, 30), 1 / scale, 1 / scale, origin=(0, 0))
        def metres(a, b):
            return math.hypot(b.x() - a.x(), b.y() - a.y()) * scale
        _, length, depth, _ = strip_axis(Geom(shape), metres)
        self.assertAlmostEqual(length, 40.0, places=6)
        self.assertAlmostEqual(depth, 2.5, places=6)


class SlantedEnds(unittest.TestCase):
    """Perpendicular bays follow the ends when the ends are parallel."""

    def axes(self, shape):
        hull = convex_hull(shape.exterior.coords)
        along, across, _, depth, _ = min_width_axis(hull)
        return hull, along, across, depth

    def test_square_ends_are_left_alone(self):
        for shape in (strip(17.5, 5.0, 23), parallelogram(17.5, 5.0, 1.0)):
            with self.subTest(shape=shape.wkt[:40]):
                self.assertEqual(end_slant(*self.axes(shape)), (None, None))

    def test_parallel_slanted_ends_are_found(self):
        for slant in (10, 30, -30, 45):
            with self.subTest(slant=slant):
                found, note = end_slant(*self.axes(parallelogram(20, 5, slant, rotate=37)))
                self.assertAlmostEqual(abs(found), abs(slant), places=6)
                self.assertIsNone(note)

    def test_ends_that_are_not_parallel_are_reported(self):
        found, note = end_slant(*self.axes(parallelogram(20, 5, 0, slant_far=30)))
        self.assertIsNone(found)
        self.assertIn("not parallel", note)

    def test_rounded_ends_are_not_followed(self):
        rounded = strip(20, 5, 0).buffer(-1.0).buffer(1.0, quad_segs=8)
        self.assertEqual(end_slant(*self.axes(rounded)), (None, None))

    def test_parallelogram_becomes_identical_slanted_bays(self):
        # 20 m of kerb, 5 m deep, ends 30 degrees from square. Square to the
        # cuts the strip is 20 x cos 30 = 17.32 m: 7 bays of 2.47 m, each
        # 5.77 m long along the cut.
        shape = parallelogram(20, 5, 30, rotate=-15)
        strip_plan = plan_strip(Geom(shape))
        plan = strip_plan.plan
        self.assertEqual((plan.orientation, plan.count), (PERPENDICULAR, 7))
        self.assertAlmostEqual(abs(plan.slant), 30.0, places=6)
        self.assertAlmostEqual(plan.actual, 20 * math.cos(math.radians(30)) / 7, places=6)
        self.assertAlmostEqual(plan.bay_depth, 5 / math.cos(math.radians(30)), places=6)
        self.assertEqual(plan.warnings, [])
        self.assertIn("slanted ends", plan.describe())

        parts = split_into_equal_parts(Geom(shape), plan.count,
                                       axis_angle_degrees(strip_plan.cut_points),
                                       lambda g: g.area()).parts
        self.assertEqual(len(parts), 7)
        kerb, ends = (-15) % 180, (-15 + 60) % 180
        for part in parts:
            self.assertAlmostEqual(part.area(), 100.0 / 7, places=6)
            self.assertEqual(len(part.g.exterior.coords), 5)      # four corners
            self.assertEqual(edge_angles(part), sorted([float(kerb), float(ends)]))

    def test_rectangles_are_unchanged(self):
        strip_plan = plan_strip(Geom(strip(17.5, 5.0, 23)))
        self.assertEqual(strip_plan.plan.count, 7)
        self.assertEqual(strip_plan.plan.slant, 0.0)
        self.assertAlmostEqual(axis_angle_degrees(strip_plan.cut_points) % 180, 113.0, places=6)

    def test_parallel_bays_stay_square_to_the_kerb(self):
        strip_plan = plan_strip(Geom(parallelogram(20, 2.4, 30)))
        self.assertEqual(strip_plan.plan.orientation, PARALLEL)
        self.assertEqual(strip_plan.plan.slant, 0.0)
        self.assertAlmostEqual(axis_angle_degrees(strip_plan.cut_points) % 180, 90.0, places=6)

    def test_non_parallel_ends_are_cut_square_and_flagged(self):
        strip_plan = plan_strip(Geom(parallelogram(20, 5, 0, slant_far=30)))
        self.assertEqual(strip_plan.plan.slant, 0.0)
        self.assertAlmostEqual(axis_angle_degrees(strip_plan.cut_points) % 180, 90.0, places=6)
        self.assertTrue(any("not parallel" in w for w in strip_plan.plan.warnings))

    def test_forced_perpendicular_also_follows_the_ends(self):
        # 3.5 m deep is ambiguous; forcing perpendicular still follows the ends
        strip_plan = plan_strip(Geom(parallelogram(20, 3.5, 20)), orientation=PERPENDICULAR)
        self.assertAlmostEqual(abs(strip_plan.plan.slant), 20.0, places=6)


class GeographicCrs(unittest.TestCase):
    """Why the plugin works in a metric frame for geographic layers."""

    KX = 111320.0 * math.cos(math.radians(52.0))   # metres per degree of longitude
    KY = 110574.0                                   # metres per degree of latitude

    def test_degree_space_skews_the_perpendicular(self):
        rect = strip(17.5, 5.0, 67)
        in_degrees = affinity.affine_transform(rect, [1 / self.KX, 0, 0, 1 / self.KY, 4.5, 52.0])
        cut_points, _, _, _ = strip_axis(Geom(in_degrees))
        deg_angle = axis_angle_degrees(cut_points)
        on_ground = math.degrees(math.atan2(
            math.sin(math.radians(deg_angle)) * self.KY,
            math.cos(math.radians(deg_angle)) * self.KX)) % 180
        self.assertGreater(abs(on_ground - 157.0), 20.0)    # badly off

    def test_metric_frame_restores_the_right_angle(self):
        rect = strip(17.5, 5.0, 67)
        in_degrees = affinity.affine_transform(rect, [1 / self.KX, 0, 0, 1 / self.KY, 4.5, 52.0])
        back = affinity.affine_transform(in_degrees, [self.KX, 0, 0, self.KY, 0, 0])
        cut_points, length, depth, _ = strip_axis(Geom(back))
        self.assertAlmostEqual(axis_angle_degrees(cut_points) % 180, 157.0, places=6)
        self.assertEqual(plan_bays(length, depth).count, 7)


if __name__ == "__main__":
    unittest.main()


class NarrowAndDouble(unittest.TestCase):
    """Strips as the BGT draws them: narrow kerb strips and double rows."""

    def test_narrow_kerb_strip_gets_parallel_bays(self):
        plan = plan_bays(48.2, 1.91)
        self.assertEqual((plan.orientation, plan.count), (PARALLEL, 10))   # 4.82 m each

    def test_depth_messages_say_which_way_it_misses(self):
        def message(depth):
            return plan_bays(30.0, depth).warnings[0]
        self.assertIn("narrower than a parallel strip", message(1.5))
        self.assertIn("too deep for parallel parking", message(3.5))
        self.assertIn("too shallow for two rows", message(7.0))
        self.assertIn("deeper than two rows", message(13.0))

    def test_ten_metres_deep_is_two_rows_nose_to_nose(self):
        plan = plan_bays(10.6, 9.8)
        self.assertEqual((plan.orientation, plan.rows, plan.count), (PERPENDICULAR, 2, 8))
        self.assertAlmostEqual(plan.bay_depth, 4.9)
        self.assertIn("2 rows of 4 perpendicular bays", plan.describe())

    def test_forced_perpendicular_also_sees_two_rows(self):
        self.assertEqual(plan_bays(10.6, 9.8, orientation=PERPENDICULAR).rows, 2)
        self.assertEqual(plan_bays(10.6, 9.8, orientation=PARALLEL).rows, 1)

    def test_one_row_stays_one_row(self):
        self.assertEqual(plan_bays(30.0, 5.0).rows, 1)

    def test_double_row_is_halved_along_the_kerb(self):
        shape = strip(10.6, 9.8, 37)
        strip_plan = plan_strip(Geom(shape))
        self.assertEqual(strip_plan.plan.rows, 2)
        halves = split_rows(Geom(shape), strip_plan.shape)
        self.assertEqual(len(halves), 2)
        for half in halves:
            self.assertAlmostEqual(half.area(), 10.6 * 4.9, places=6)
            row = plan_strip(half)
            self.assertEqual((row.plan.orientation, row.plan.rows, row.plan.count),
                             (PERPENDICULAR, 1, 4))
            self.assertAlmostEqual(row.shape.depth, 4.9, places=6)

    def test_halving_a_slanted_double_row_keeps_each_half_slanted(self):
        shape = parallelogram(20, 10, 20, rotate=15)
        strip_plan = plan_strip(Geom(shape))
        halves = split_rows(Geom(shape), strip_plan.shape)
        for half in halves:
            row = plan_strip(half)
            self.assertAlmostEqual(abs(row.plan.slant), 20.0, places=1)

    def test_ragged_deep_area_is_not_taken_for_a_double_row(self):
        self.assertFalse(plan_bays(15.3, 8.5, fit=0.65).ok)
        self.assertEqual(plan_bays(15.3, 8.5, fit=0.65, orientation=PERPENDICULAR).rows, 2)


def bent(length, depth, bend, n=40, kerb_radius=0.0, rotate=0.0):
    """A strip `length` long along its middle and `depth` deep that turns
    `bend` degrees, centred on a bend whose centre is the origin."""
    th = math.radians(bend)
    radius = length / th
    angles = [-th / 2 + th * i / n for i in range(n + 1)]
    outer = [((radius + depth / 2) * math.sin(t), (radius + depth / 2) * math.cos(t)) for t in angles]
    inner = [((radius - depth / 2) * math.sin(t), (radius - depth / 2) * math.cos(t))
             for t in reversed(angles)]
    shape = Polygon(outer + inner)
    if kerb_radius:
        shape = shape.buffer(-kerb_radius, join_style=1).buffer(kerb_radius, join_style=1,
                                                                 quad_segs=4)
    return affinity.rotate(shape, rotate, origin=(0, 0))


def kinked(first, second, depth, kink):
    k = math.radians(kink)
    line = LineString([(0, 0), (first, 0), (first + second * math.cos(k), second * math.sin(k))])
    return line.buffer(depth / 2, cap_style=2, join_style=2)


class CurvedStrips(unittest.TestCase):
    """A bend used to count in the depth, so curved strips got too few bays."""

    def test_a_bend_no_longer_costs_bays(self):
        for bend_deg in (5, 17, 40, 60):
            with self.subTest(bend=bend_deg):
                strip_plan = plan_strip(Geom(bent(38.0, 4.4, bend_deg, rotate=33)))
                plan, shape = strip_plan.plan, strip_plan.shape
                self.assertEqual((plan.orientation, plan.count), (PERPENDICULAR, 15))
                self.assertAlmostEqual(shape.depth, 4.4, delta=0.02)
                self.assertAlmostEqual(shape.length, 38.0, delta=0.2)
                self.assertAlmostEqual(plan.curve, bend_deg, delta=bend_deg * 0.05 + 0.5)
                self.assertIn("following the curve", plan.describe())

    def bays(self, shape):
        strip_plan = plan_strip(Geom(shape))
        return [Polygon(ring) for ring in fan_bays(strip_plan.shape.curve, strip_plan.plan.count)]

    def test_bays_are_equal_and_fill_the_strip(self):
        shape = bent(38.0, 4.4, 17)
        bays = self.bays(shape)
        self.assertEqual(len(bays), 15)
        for bay in bays:
            self.assertTrue(bay.is_valid)
            self.assertAlmostEqual(bay.area, shape.area / 15, places=6)
        self.assertAlmostEqual(sum(b.area for b in bays), shape.area, places=6)

    def test_dividers_point_at_the_centre_of_the_bend(self):
        bays = self.bays(bent(38.0, 4.4, 40))
        for left, right in zip(bays, bays[1:]):
            (ax, ay), (bx, by) = list(left.intersection(right).coords)[:2]
            # collinear with the origin: square to the kerb on a circular bend
            self.assertLess(abs(ax * by - ay * bx) / (math.hypot(ax, ay) * math.hypot(bx, by)), 1e-6)

    def test_kerb_radius_at_the_corners(self):
        strip_plan = plan_strip(Geom(bent(38.0, 4.4, 17, kerb_radius=0.5)))
        self.assertIsNotNone(strip_plan.shape.curve)
        self.assertEqual(strip_plan.plan.count, 15)

    def test_a_kink_is_followed(self):
        strip_plan = plan_strip(Geom(kinked(20.0, 18.0, 4.4, 30)))
        self.assertEqual(strip_plan.plan.count, 15)
        self.assertAlmostEqual(strip_plan.plan.curve, 30.0, delta=0.5)

    def test_parallel_bays_along_a_curve(self):
        strip_plan = plan_strip(Geom(bent(40.0, 2.1, 30)))
        self.assertEqual((strip_plan.plan.orientation, strip_plan.plan.count), (PARALLEL, 8))

    def test_tapering_strip_is_measured_between_its_sides(self):
        shape = Polygon([(0, 0), (20, 0), (20, 6), (0, 4)])
        strip_plan = plan_strip(Geom(shape))
        self.assertEqual(strip_plan.plan.count, 8)
        self.assertIn("measured along its long sides", strip_plan.plan.describe())
        # the deep end gets narrower bays, so all hold the same area
        for bay in self.bays(shape):
            self.assertAlmostEqual(bay.area, shape.area / 8, places=6)

    def test_straight_strips_are_left_as_they_were(self):
        for shape in (Polygon([(0, 0), (30, 0), (30, 5), (0, 5)]),
                      Polygon([(0, 0), (30, 0), (30, 5), (0, 5)]).buffer(-0.5, join_style=1)
                      .buffer(0.5, quad_segs=4),
                      Polygon([(0, 0), (30, 0), (30.6, 5), (0, 5)])):
            self.assertIsNone(plan_strip(Geom(shape)).shape.curve)

    def test_what_is_not_a_curve(self):
        saw = [(x, 0 if i % 2 == 0 else 0.4) for i, x in enumerate(range(0, 31))]
        corner = [(5 - 5 * math.cos(math.radians(a)), 5 - 5 * math.sin(math.radians(a)))
                  for a in range(0, 91, 5)]
        cases = {
            "zigzag kerb": Polygon(saw + [(30, 5), (0, 5)]),
            "wedge from 3 to 9 m": Polygon([(0, 0), (22, 0), (22, 9), (0, 3)]),
            "one wide rounded corner": Polygon(corner + [(16, 0), (16, 5), (0, 5)]),
            "corner of 50 degrees": kinked(20.0, 18.0, 4.4, 50),
        }
        for name, shape in cases.items():
            with self.subTest(name):
                self.assertIsNone(plan_strip(Geom(shape)).shape.curve)

    def test_real_rounded_corners_are_not_curves(self):
        # three BGT areas from Spijkenisse where one side curves at a corner
        # and the other runs straight: before this was caught they got 1 bay
        # more or less than they hold
        import json
        import os
        path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "data",
                            "bgt_rounded_corners.json")
        with open(path, encoding="utf-8") as f:
            features = json.load(f)["features"]
        for feature in features:
            ring = feature["geometry"]["coordinates"][0]
            with self.subTest(feature["properties"]["lokaal_id"]):
                self.assertIsNone(plan_strip(Geom(Polygon(ring))).shape.curve)

    def test_curved_double_row_is_left_to_the_user(self):
        plan = plan_strip(Geom(bent(30.0, 9.8, 25))).plan
        self.assertFalse(plan.ok)
        self.assertIn("along a curve", plan.warnings[0])
