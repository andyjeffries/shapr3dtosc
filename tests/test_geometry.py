"""Unit tests for the pure geometry helpers: python3 -m unittest discover tests"""
import math
import unittest

from shapr3dtosc.core import _basis, _span, chain_pieces, surface_at, trim_at_meeting, trim_loop


class Node(dict):
    def __init__(self, name, **kw):
        super().__init__(kw)
        self.name = name


class TrimAtMeeting(unittest.TestCase):
    def test_line_running_past_its_neighbour_is_cut_at_the_crossing(self):
        a = [(0.0, 0.0), (10.0, 0.0)]            # runs on past x = 6
        b = [(6.0, -1.0), (6.0, 5.0)]            # crosses it at (6, 0)
        ta, tb = trim_at_meeting(a, b)
        self.assertEqual(ta[-1], (6.0, 0.0))
        self.assertEqual(tb[0], (6.0, 0.0))
        self.assertEqual(tb[-1], (6.0, 5.0))

    def test_pieces_that_touch_keep_their_shared_point(self):
        a = [(0.0, 0.0), (1.0, 0.0), (2.0, 0.0)]
        b = [(2.0, 0.0), (2.0, 1.0)]
        self.assertEqual(trim_at_meeting(a, b), (a, b))

    def test_crossing_nearest_the_join_wins(self):
        # b crosses a twice; the crossing nearer a's end and b's start is the join
        a = [(0.0, 0.0), (10.0, 0.0)]
        b = [(9.0, 1.0), (9.0, -1.0), (1.0, -1.0), (1.0, 20.0)]
        ta, tb = trim_at_meeting(a, b)
        self.assertAlmostEqual(ta[-1][0], 9.0)


    def test_closed_curves_keep_the_nearest_samples(self):
        # two crossing circles: where each starts can't say which crossing is the join
        c1 = [(math.cos(2 * math.pi * i / 96), math.sin(2 * math.pi * i / 96)) for i in range(96)]
        c2 = [(1 + x, y) for x, y in c1]
        dd, ia, ib = min((((x[0] - y[0]) ** 2 + (x[1] - y[1]) ** 2), ia, ib)
                         for ia, x in enumerate(c1) for ib, y in enumerate(c2))
        self.assertEqual(trim_at_meeting(c1, c2, True, True), (c1[:ia + 1], c2[ib:]))

    def test_a_line_across_a_circle_cuts_off_its_cap(self):
        # the cap right of x = 0.6 on the unit circle: the chord upwards, then the arc back down
        for seam in (0, 30, 60, 90):          # wherever the circle's samples start
            circle = [(math.cos(2 * math.pi * (i + seam) / 120), math.sin(2 * math.pi * (i + seam) / 120))
                      for i in range(120)]
            line = [(0.6, 2.0), (0.6, -2.0)]     # downwards: with a CCW circle, the cap
            poly = [q for sg in trim_loop([line, circle]) for q in sg]
            xs = [q[0] for q in poly]
            self.assertGreaterEqual(min(xs), 0.6 - 1e-9)
            self.assertAlmostEqual(max(xs), 1.0, places=2)
            ys = [q[1] for q in poly if abs(q[0] - 0.6) < 1e-9]
            self.assertAlmostEqual(max(ys), 0.8, places=3)
            self.assertAlmostEqual(min(ys), -0.8, places=3)


class ChainPieces(unittest.TestCase):
    def test_pieces_listed_out_of_order_are_chained(self):
        p1 = [(447.0, 0.0), (1287.0, 0.0)]
        p2 = [(-392.0, 0.0), (447.0, 0.0)]
        self.assertEqual(chain_pieces([p1, p2]), [p2, p1])


class Bspline(unittest.TestCase):
    def test_basis_sums_to_one(self):
        U = [0, 0, 0, 0, 1, 2, 3, 3, 3, 3]
        for t in (0.0, 0.3, 1.0, 1.7, 2.999, 3.0):
            k = _span(U, 3, 6, t)
            self.assertAlmostEqual(sum(_basis(U, 3, k, t)), 1.0)


class Surfaces(unittest.TestCase):
    X, Z = (1.0, 0.0, 0.0), (0.0, 0.0, 1.0)

    def test_cylinder(self):
        s = Node("CYLINDER", pvec=(0, 0, 0), axis=self.Z, radius=2.0, x_axis=self.X)
        p = surface_at({}, s, math.pi / 2, 3.0)
        for got, want in zip(p, (0.0, 2.0, 3.0)):
            self.assertAlmostEqual(got, want)

    def test_torus(self):
        s = Node("TORUS", centre=(0, 0, 0), axis=self.Z, major_radius=5.0, minor_radius=1.0, x_axis=self.X)
        p = surface_at({}, s, 0.0, math.pi / 2)
        for got, want in zip(p, (5.0, 0.0, 1.0)):
            self.assertAlmostEqual(got, want)

    def test_plane(self):
        s = Node("PLANE", pvec=(1, 1, 1), normal=self.Z, x_axis=self.X)
        p = surface_at({}, s, 2.0, 3.0)
        for got, want in zip(p, (3.0, 4.0, 1.0)):
            self.assertAlmostEqual(got, want)


if __name__ == "__main__":
    unittest.main()


class FitSplineAsBspline(unittest.TestCase):
    def test_uses_the_stored_bspline_and_gives_its_ends_the_fit_point_ids(self):
        from shapr3dtosc.convert import fit_spline_as_bspline
        d = {"type": 4, "degree": 3, "periodic": False, "knots": [0.0, 0.5, 1.0], "multiplicities": [4, 1, 4],
             "interpolatingPoints": [{"id": 7, "x": 0.0, "y": 0.0}, {"id": 8, "x": 1.0, "y": 1.0},
                                     {"id": 9, "x": 2.0, "y": 0.0}],
             "controlPointPositions": [{"x": 0.0, "y": 0.0}, {"x": 0.5, "y": 1.2}, {"x": 1.0, "y": 1.3},
                                       {"x": 1.5, "y": 1.2}, {"x": 2.0, "y": 0.0}]}
        out = fit_spline_as_bspline(d)
        self.assertEqual(out["type"], 3)
        self.assertEqual(len(out["controlPoints"]), 5)
        self.assertEqual((out["controlPoints"][0]["id"], out["controlPoints"][-1]["id"]), (7, 9))
        self.assertNotIn("id", out["controlPoints"][1])
        self.assertEqual(out["multiplicities"], [4, 1, 4])
        self.assertNotIn("id", d["controlPointPositions"][0])    # the input is left alone
