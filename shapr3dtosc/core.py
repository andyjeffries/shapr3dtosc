"""shapr3dtosc core: read a .shapr project and rebuild it as a SolidCraft design.

Format notes: docs/shapr-file-format.md.
The Parasolid (xt) and MessagePack (mp) decoders are the ones the notes describe.
"""
from . import mp, xt
import collections
import json
import math
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import zipfile

M2MM = 1000.0


def warn(msg):
    print(f"shapr3dtosc: {msg}", file=sys.stderr)


# --------------------------------------------------------------------------- vectors
def add(a, b): return (a[0] + b[0], a[1] + b[1], a[2] + b[2])
def sub(a, b): return (a[0] - b[0], a[1] - b[1], a[2] - b[2])
def mul(a, s): return (a[0] * s, a[1] * s, a[2] * s)
def dot(a, b): return a[0] * b[0] + a[1] * b[1] + a[2] * b[2]
def cross(a, b): return (a[1] * b[2] - a[2] * b[1], a[2] * b[0] - a[0] * b[2], a[0] * b[1] - a[1] * b[0])
def length(a): return math.sqrt(dot(a, a))


def unit(a):
    n = length(a)
    return mul(a, 1.0 / n) if n > 1e-300 else (0.0, 0.0, 0.0)


def mm(p, nd=6):
    """A point in metres as a rounded [x, y, z] in millimetres."""
    return [clean(v * M2MM, nd) for v in p]


def clean(v, nd=6):
    v = round(v, nd)
    return 0.0 if v == 0 else v


# --------------------------------------------------------------------------- workspace
def text(v):
    if isinstance(v, bytes):
        return v.decode("utf-8", "replace")
    return v


class Workspace:
    def __init__(self, path):
        self.tmp = tempfile.mkdtemp(prefix="shapr3dtosc-")
        with zipfile.ZipFile(path) as z:
            data = z.read("workspace")
        p = os.path.join(self.tmp, "workspace")
        with open(p, "wb") as f:
            f.write(data)
        self.db = sqlite3.connect(f"file:{p}?mode=ro&immutable=1", uri=True)
        self.tables = {r[0] for r in self.db.execute("select name from sqlite_master where type='table'")}

    def rows(self, sql, table, args=()):
        if table not in self.tables:
            return []
        return list(self.db.execute(sql, args))

    def setting(self, name, default=None):
        for k, v in self.rows("select SettingName, SettingValue from Settings", "Settings"):
            if text(k) == name:
                return text(v)
        return default

    def close(self):
        self.db.close()
        shutil.rmtree(self.tmp, ignore_errors=True)


# --------------------------------------------------------------------------- typed values (§5.1)
def tv(v):
    """A typed parameter value -> (tag, payload)."""
    if not v:
        return (0, None)
    return (v[0], v[1] if len(v) > 1 else None)


def tv_list(v):
    tag, p = tv(v)
    if tag != 9:
        return [v] if tag else []
    return [x[0] for x in p]


def tv_name(v):
    tag, p = tv(v)
    return p if tag == 7 else None


def tv_names(v):
    return [n for n in (tv_name(x) for x in tv_list(v)) if n is not None]


def tv_qty(v, default=0.0):
    tag, p = tv(v)
    if tag == 12:
        return p[1]
    if tag in (2,):
        return float(p)
    return default


def tv_int(v, default=0):
    tag, p = tv(v)
    return p if tag == 2 else default


def tv_bool(v, default=False):
    tag, p = tv(v)
    return bool(p) if tag == 1 else default


def tv_struct(v):
    tag, p = tv(v)
    if tag != 4:
        return {}
    return {p[i]: p[i + 1][0] for i in range(0, len(p), 2)}


class Feature:
    def __init__(self, nid, name, op, params, order):
        self.nid, self.name, self.op, self.params, self.order = nid, name, op, params, order
        self.calls = []        # Call objects, in entropy order
        self.t0 = None         # index of the first call of this feature in the global call list


class Call:
    def __init__(self, nid, entropy, data):
        self.nid, self.entropy, self.data = nid, entropy, data
        self.entries = []      # (pid, before, after|None, created_tags, created_names, mapping)
        self.matrix = None
        # a construction plane's move keeps its matrix in the slot after the bodies'
        moved = data[3] if len(data) > 3 and data[3] and data[3][0] else None
        if moved and isinstance(moved[1], list) and moved[1]:
            for m in moved[1][0] if isinstance(moved[1][0], list) else []:
                if isinstance(m, list) and len(m) == 16 and all(isinstance(x, (int, float)) for x in m):
                    self.matrix = m
        ok = data[2][0] if len(data) > 2 and data[2] else False
        if not ok:
            return
        payload = data[2][1]
        if payload and isinstance(payload[0], list):
            for item in payload[0]:
                if (isinstance(item, list) and len(item) == 2 and isinstance(item[1], list)
                        and len(item[1]) == 16 and all(isinstance(x, (int, float)) for x in item[1])):
                    self.matrix = item[1]
        parts = payload[1] if len(payload) > 1 else []
        for ent in parts or []:
            if not (isinstance(ent, list) and len(ent) == 2):
                continue
            pid, res = ent
            if not res or not res[0]:
                continue
            r = res[1]
            before = r[0][1] if r[0] and r[0][0] else None
            after = r[1][1] if r[1] and r[1][0] else None
            tags = r[2] if len(r) > 2 else []
            names = r[3] if len(r) > 3 else []
            mapping = r[6] if len(r) > 6 else []
            self.entries.append((pid, before, after, tags, names, mapping))


def load_history(ws):
    nodes = {}
    for i, t, p in ws.rows("select HistoryTreeNodeID, HistoryTreeNodeType, Properties from HistoryTreeNodes",
                           "HistoryTreeNodes"):
        nodes[i] = (t, mp.unpack(p))
    root = next(p for t, p in nodes.values() if t == 0)
    try:
        suppressed = set(json.loads(ws.setting("HistorySuppressedNodes") or "{}").get("nodes", []))
    except ValueError:
        suppressed = set()
    feats = []
    for k, nid in enumerate(root[1]):
        t, p = nodes[nid]
        if t != 2:
            continue
        params = []
        for c in p[4]:
            ct, cp = nodes.get(c, (1, [[]]))
            params.append(cp[0][0] if ct == 3 and cp and cp[0] else None)
        f = Feature(nid, text(p[2]), text(p[3]), params, k)
        f.suppressed = nid in suppressed
        feats.append(f)
    by = {f.nid: f for f in feats}
    for key, data in ws.rows("select CallKey, CallData from PersistedCalls", "PersistedCalls"):
        k, d = mp.unpack(key), mp.unpack(data)
        if k[0] in by:
            by[k[0]].calls.append(Call(k[0], list(k[1]), d))
    calls = []
    for f in feats:
        f.calls.sort(key=lambda c: c.entropy)
        f.t0 = len(calls)
        if not f.suppressed:
            calls.extend(f.calls)
    return feats, calls


# --------------------------------------------------------------------------- Parasolid partitions
def chain(nodes, start, field="next", limit=1_000_000):
    seen = set()
    i = start
    while i and i in nodes and i not in seen and len(seen) < limit:
        seen.add(i)
        yield nodes[i]
        i = nodes[i].fields.get(field, 0)


def unflag(node, schemas):
    """Delta images carry (pointer, flag) pairs; drop the flags."""
    _, fields = schemas[node.type]
    vals = dict(node.fields)
    for f in fields:
        if f.type == "p" and f.name in vals:
            v = vals[f.name]
            vals[f.name] = [x[0] if isinstance(x, tuple) else x for x in v] if isinstance(v, list) else (
                v[0] if isinstance(v, tuple) else v)
    return xt.Node(node.type, node.name, node.index, vals, node.offset)


class Partition:
    """One Parasolid partition, with its rollback history (§9.6)."""

    def __init__(self, pid, block, delta):
        self.pid = pid
        self.cur = xt.XTFile(block).nodes
        self.chain = []
        self.schemas = {}
        self.cur_id = None
        if delta:
            d = xt.XTFile(delta)
            pm = {p.index: p for p in d.pmarks}
            i = d.delta_root["current_pmark"]
            seen = set()
            while i and i in pm and i not in seen:
                seen.add(i)
                self.chain.append(pm[i])
                i = pm[i]["previous"]
            self.schemas = d.schemas
            if self.chain:
                self.cur_id = self.chain[0]["id"]
        self.cache = {}

    def at(self, pmark):
        """Topology of the partition as it was at pmark `pmark` (None: as saved)."""
        key = pmark if pmark is not None else -1
        if key in self.cache:
            return self.cache[key]
        nodes = dict(self.cur)
        if pmark is not None:
            for p in self.chain:
                if p["id"] <= pmark:
                    break
                rec = p["record"]
                if not rec:
                    continue
                for idx, _t in rec["created"]:
                    nodes.pop(idx, None)
                for img in rec["deleted"]:
                    nodes[img.index] = unflag(img, self.schemas)
                for img in rec["modified"]:
                    nodes[img.index] = unflag(img, self.schemas)
        topo = Topo(nodes, self.pid)
        self.cache[key] = topo
        return topo


class Topo:
    def __init__(self, nodes, pid):
        self.n, self.pid = nodes, pid
        self.bodies, self.faces, self.edges, self.vertices = [], {}, {}, {}
        w = nodes.get(1)
        if w is None or w.name != "WORLD":
            return
        for body in chain(nodes, w.get("body")):
            self.bodies.append(body)
            for region in chain(nodes, body.get("region")):
                for shell in chain(nodes, region.get("shell")):
                    for face in chain(nodes, shell.get("face")):
                        self.faces[face["node_id"]] = face
                        for loop in chain(nodes, face.get("loop")):
                            for fin in chain(nodes, loop.get("fin"), "forward"):
                                e = nodes.get(fin.get("edge"))
                                if e is not None:
                                    self.edges[e["node_id"]] = e
                                v = nodes.get(fin.get("vertex"))
                                if v is not None:
                                    self.vertices[v["node_id"]] = v

    # -- topology
    def loops(self, face):
        return list(chain(self.n, face.get("loop")))

    def fins(self, loop):
        return list(chain(self.n, loop.get("fin"), "forward"))

    def edge_fins(self, edge):
        f1 = self.n.get(edge.get("fin"))
        out = [f1] if f1 else []
        if f1 is not None:
            f2 = self.n.get(f1.get("other"))
            if f2 is not None and f2 is not f1:
                out.append(f2)
        return out

    def fin_face(self, fin):
        lp = self.n.get(fin.get("loop"))
        return self.n.get(lp.get("face")) if lp else None

    def edge_faces(self, edge):
        return [f for f in (self.fin_face(x) for x in self.edge_fins(edge)) if f is not None]

    def face_edges(self, face):
        out = []
        for lp in self.loops(face):
            for fin in self.fins(lp):
                e = self.n.get(fin.get("edge"))
                if e is not None:
                    out.append(e)
        return out

    def vpos(self, vertex):
        if vertex is None:
            return None
        p = self.n.get(vertex.get("point"))
        return tuple(p["pvec"]) if p else None

    def fin_start(self, fin):
        b = self.n.get(fin.get("backward"))
        return self.vpos(self.n.get(b.get("vertex"))) if b else None

    def fin_end(self, fin):
        return self.vpos(self.n.get(fin.get("vertex")))

    def entity(self, tag):
        if tag == 0:
            return ("body", self.bodies[0] if self.bodies else None)
        if tag in self.faces:
            return ("face", self.faces[tag])
        if tag in self.edges:
            return ("edge", self.edges[tag])
        if tag in self.vertices:
            return ("vertex", self.vertices[tag])
        return (None, None)

    # -- geometry
    def surface(self, face):
        return self.n.get(face.get("surface"))

    def face_normal_at(self, face, p):
        s = self.surface(face)
        sgn = 1.0 if face.get("sense", "+") == "+" else -1.0
        if s is None:
            return None
        if s.name == "PLANE":
            return mul(unit(s["normal"]), sgn)
        if s.name in ("CYLINDER", "CONE"):
            a = unit(s["axis"])
            d = sub(p, s["pvec"])
            r = sub(d, mul(a, dot(d, a)))
            return mul(unit(r), sgn)
        if s.name == "SPHERE":
            return mul(unit(sub(p, s["centre"])), sgn)
        if s.name == "TORUS":
            a = unit(s["axis"])
            d = sub(p, s["centre"])
            ring = unit(sub(d, mul(a, dot(d, a))))
            c = add(s["centre"], mul(ring, s["major_radius"]))
            return mul(unit(sub(p, c)), sgn)
        return None

    def project_to_surface(self, face, p):
        s = self.surface(face)
        if s is None:
            return p
        if s.name == "PLANE":
            n = unit(s["normal"])
            return sub(p, mul(n, dot(sub(p, s["pvec"]), n)))
        if s.name == "CYLINDER":
            a = unit(s["axis"])
            d = sub(p, s["pvec"])
            along = mul(a, dot(d, a))
            r = unit(sub(d, along))
            return add(add(s["pvec"], along), mul(r, s["radius"]))
        if s.name == "SPHERE":
            return add(s["centre"], mul(unit(sub(p, s["centre"])), s["radius"]))
        return p

    def sample_curve(self, c):
        """Dense points along a curve in its parametric direction -> (points, closed)."""
        n = self.n
        if c.name in ("CIRCLE", "ELLIPSE"):
            ctr, nrm, x = c["centre"], unit(c["normal"]), unit(c["x_axis"])
            y = cross(nrm, x)
            a = c["radius"] if c.name == "CIRCLE" else c["major_radius"]
            b = c["radius"] if c.name == "CIRCLE" else c["minor_radius"]
            pts = []
            for i in range(720):
                t = 2 * math.pi * i / 720
                pts.append(add(ctr, add(mul(x, a * math.cos(t)), mul(y, b * math.sin(t)))))
            return pts, True
        if c.name == "B_CURVE":
            nb = n.get(c.get("nurbs"))
            if nb is None:
                return None, False
            pts = nurbs_curve_points(n, nb, 400)
            if not pts:
                return None, False
            return pts, length(sub(pts[0], pts[-1])) < 1e-9
        if c.name == "TRIMMED_CURVE":
            # the part between its two points is taken by the fin's own ends
            basis = n.get(c.get("basis_curve"))
            if basis is None or basis is c:
                return None, False
            pts, closed = self.sample_curve(basis)
            return pts, closed
        if c.name == "INTERSECTION":
            ch = n.get(c.get("chart"))
            if ch is None:
                return None, False
            pts = [tuple(h[:3]) for h in ch.get("hvec", [])]
            if len(pts) < 2:
                return None, False
            return pts, length(sub(pts[0], pts[-1])) < 1e-9
        return None, False

    def fin_polyline(self, fin):
        """Points along a fin's edge from where the fin starts to where it ends."""
        edge = self.n.get(fin.get("edge"))
        vs, ve = self.fin_start(fin), self.fin_end(fin)
        curve = self.n.get(edge.get("curve")) if edge is not None else None
        if curve is None and edge is not None and vs and ve:
            pts = self.fin_sp_points(edge, fin)
            if pts:
                if length(sub(pts[0], vs)) + length(sub(pts[-1], ve)) > \
                        length(sub(pts[0], ve)) + length(sub(pts[-1], vs)):
                    pts = pts[::-1]
                return [vs] + pts[1:-1] + [ve]
        if curve is None or curve.name == "LINE":
            return [vs, ve] if vs and ve else []
        basis = self.n.get(curve.get("basis_curve")) if curve.name == "TRIMMED_CURVE" else None
        if basis is not None and basis.name in ("CIRCLE", "ELLIPSE") and vs and ve:
            # a trimmed arc: its own parameter range on the circle, run the fin's way
            ctr, nrm, x = basis["centre"], unit(basis["normal"]), unit(basis["x_axis"])
            y = cross(nrm, x)
            a = basis["radius"] if basis.name == "CIRCLE" else basis["major_radius"]
            b = basis["radius"] if basis.name == "CIRCLE" else basis["minor_radius"]
            t0, t1 = curve["parm_1"], curve["parm_2"]
            if t1 < t0 and (t1 + 2 * math.pi - t0) < (t0 - t1):
                t1 += 2 * math.pi           # the range wraps past the circle's seam
            k = max(64, int(abs(t1 - t0) / (2 * math.pi) * 720))
            pts = [add(ctr, add(mul(x, a * math.cos(t0 + (t1 - t0) * i / k)),
                                mul(y, b * math.sin(t0 + (t1 - t0) * i / k)))) for i in range(k + 1)]
            if length(sub(pts[0], vs)) > length(sub(pts[0], ve)):
                pts = pts[::-1]
            return [vs] + pts[1:-1] + [ve]
        if curve.name in ("CIRCLE", "ELLIPSE") and vs and ve:
            # from the end points' own parameters: fixed samples can't follow a short arc of a
            # very large circle or ellipse
            ctr, nrm, x = curve["centre"], unit(curve["normal"]), unit(curve["x_axis"])
            y = cross(nrm, x)
            a = curve["radius"] if curve.name == "CIRCLE" else curve["major_radius"]
            b = curve["radius"] if curve.name == "CIRCLE" else curve["minor_radius"]

            def par(q):
                d = sub(q, ctr)
                return math.atan2(dot(d, y) / b, dot(d, x) / a)
            t0, t1 = par(vs), par(ve)
            fwd = (fin.get("sense", "+") == "+") == (curve.get("sense", "+") == "+")
            span = (t1 - t0) % (2 * math.pi) if fwd else -((t0 - t1) % (2 * math.pi))
            if abs(span) < 1e-12:
                span = 2 * math.pi if fwd else -2 * math.pi
            k = max(64, int(abs(span) / (2 * math.pi) * 720))
            return [add(ctr, add(mul(x, a * math.cos(t0 + span * i / k)), mul(y, b * math.sin(t0 + span * i / k))))
                    for i in range(k + 1)]
        pts, closed = self.sample_curve(curve)
        if not pts:
            return [vs, ve] if vs and ve else []
        fwd = (fin.get("sense", "+") == "+") == (curve.get("sense", "+") == "+")
        if not fwd:
            pts = pts[::-1]
        if vs is None or ve is None:
            return pts + ([pts[0]] if closed else [])
        return sub_polyline(pts, closed, vs, ve)

    def fin_sp_points(self, edge, fin):
        """A tolerant edge has no curve of its own: its shape is on its fins, as curves in
        the parameter space of each face's surface. The fin's own first, then the others'."""
        for f in [fin] + [g for g in self.edge_fins(edge) if g is not fin]:
            c = self.n.get(f.get("curve"))
            t0 = t1 = None
            if c is not None and c.name == "TRIMMED_CURVE":
                c, t0, t1 = self.n.get(c.get("basis_curve")), c["parm_1"], c["parm_2"]
            if c is not None and c.name == "SP_CURVE":
                pts = sp_curve_points(self.n, c, t0, t1, 32)
                if pts:
                    return pts
        return None

    def edge_point(self, edge, frac=0.5):
        """The point `frac` of the way along the edge (its middle by default)."""
        fins = self.edge_fins(edge)
        if not fins:
            return None
        return polyline_mid(self.fin_polyline(fins[0]), frac=frac)

    def loop_polyline(self, loop):
        out = []
        for fin in self.fins(loop):
            pl = self.fin_polyline(fin)
            if out and pl and length(sub(out[-1], pl[0])) < 1e-12:
                pl = pl[1:]
            out.extend(pl)
        return out

    def face_point(self, face):
        """A point on the face, well inside it."""
        s = self.surface(face)
        loops = [self.loop_polyline(lp) for lp in self.loops(face)]
        loops = [lp for lp in loops if len(lp) >= 2]
        if s is not None and s.name == "PLANE":
            o, nrm, x = s["pvec"], unit(s["normal"]), unit(s["x_axis"])
            y = cross(nrm, x)
            polys = [[(dot(sub(p, o), x), dot(sub(p, o), y)) for p in lp] for lp in loops]
            uv = interior_point_2d(polys)
            if uv:
                return add(o, add(mul(x, uv[0]), mul(y, uv[1])))
        # curved face: step off the middle of its longest boundary run, to the face's side
        best = None
        for lp in self.loops(face):
            for fin in self.fins(lp):
                pl = self.fin_polyline(fin)
                L = polyline_length(pl)
                if pl and (best is None or L > best[0]):
                    best = (L, pl)
        if best is None:
            return None
        pl = best[1]
        m, tdir = polyline_mid(pl, with_tangent=True)
        nrm = self.face_normal_at(face, m)
        if nrm is None:
            nrm = newell_normal([p for lp in loops for p in lp])
            if face.get("sense", "+") != "+":
                nrm = mul(nrm, -1)
        left = unit(cross(nrm, tdir))
        step = min(0.0002, max(best[0] * 0.05, 1e-5))
        return self.project_to_surface(face, add(m, mul(left, step)))

    def body_bbox(self):
        """Bounding box of the body's vertices and of its edges sampled along their curves
        (a revolved body may have hardly any vertices)."""
        if getattr(self, "_bbox", False) is not False:
            return self._bbox
        pts = [self.vpos(v) for v in self.vertices.values()]
        pts = [p for p in pts if p]
        for e in self.edges.values():
            fins = self.edge_fins(e)
            poly = None
            if fins:
                try:
                    poly = self.fin_polyline(fins[0])
                except Exception:  # an exotic curve: its midpoint will do
                    poly = None
            if poly:
                pts.extend(poly)
            else:
                p = self.edge_point(e)
                if p:
                    pts.append(p)
        self._bbox = None if not pts else \
            [[min(p[i] for p in pts) for i in range(3)], [max(p[i] for p in pts) for i in range(3)]]
        return self._bbox


def sketch_curve_points(d, n=48):
    """Points along a Shapr3D sketch curve (SketchCurves JSON), start to end, sketch coords."""
    t = d.get("type")
    if t == 0:
        a, b = (d["start"]["x"], d["start"]["y"]), (d["end"]["x"], d["end"]["y"])
        return [(a[0] + (b[0] - a[0]) * k / n, a[1] + (b[1] - a[1]) * k / n) for k in range(n + 1)]
    if "center" in d and "start" in d and "end" in d:
        c = (d["center"]["x"], d["center"]["y"])
        r = math.hypot(d["start"]["x"] - c[0], d["start"]["y"] - c[1])
        a0 = math.atan2(d["start"]["y"] - c[1], d["start"]["x"] - c[0])
        a1 = math.atan2(d["end"]["y"] - c[1], d["end"]["x"] - c[0])
        if d.get("isClockwise"):
            while a1 >= a0:
                a1 -= 2 * math.pi
        else:
            while a1 <= a0:
                a1 += 2 * math.pi
        return [(c[0] + r * math.cos(a0 + (a1 - a0) * k / n), c[1] + r * math.sin(a0 + (a1 - a0) * k / n))
                for k in range(n + 1)]
    if "center" in d and "radius" in d:
        c, r = (d["center"]["x"], d["center"]["y"]), d["radius"]
        return [(c[0] + r * math.cos(2 * math.pi * k / (2 * n)), c[1] + r * math.sin(2 * math.pi * k / (2 * n)))
                for k in range(2 * n)]
    if d.get("controlPoints"):
        return [(q["x"], q["y"]) for q in d["controlPoints"]]
    if d.get("interpolatingPoints"):        # a fit-point spline: it runs through them
        return [(q["x"], q["y"]) for q in d["interpolatingPoints"]]
    if t == 5 and "direction" in d:          # a whole ellipse
        c, u = (d["center"]["x"], d["center"]["y"]), (d["direction"]["x"], d["direction"]["y"])
        a, b = d["majorRadius"], d["minorRadius"]
        return [(c[0] + a * math.cos(w) * u[0] - b * math.sin(w) * u[1],
                 c[1] + a * math.cos(w) * u[1] + b * math.sin(w) * u[0])
                for w in (2 * math.pi * k / (2 * n) for k in range(2 * n))]
    return None


def topo_points(topo):
    """Vertex positions of a partition, and sampled points along its curved edges."""
    pts = [p for p in (topo.vpos(v) for v in topo.vertices.values()) if p]
    for e in topo.edges.values():
        fins = topo.edge_fins(e)
        if fins:
            try:
                pts += topo.fin_polyline(fins[0]) or []
            except Exception:
                pass
    return pts


def nurbs_curve_points(n, nb, count):
    deg = nb["degree"]
    nv = nb["n_vertices"]
    dim = nb["vertex_dim"]
    verts = n[nb["bspline_vertices"]]["vertices"]
    mult = n[nb["knot_mult"]]["mult"]
    knots = n[nb["knots"]]["knots"]
    U = [k for k, m in zip(knots, mult) for _ in range(m)]
    P = [verts[i * dim:(i + 1) * dim] for i in range(nv)]
    rational = dim == 4
    if len(U) != nv + deg + 1:
        return [tuple(p[:3]) if not rational else tuple(x / p[3] for x in p[:3]) for p in P]
    t0, t1 = U[deg], U[nv]
    out = []
    for i in range(count + 1):
        t = t0 + (t1 - t0) * i / count
        out.append(de_boor(t, deg, U, P, rational))
    return out


def de_boor(t, p, U, P, rational):
    n = len(P)
    k = p
    while k < n - 1 and not (U[k] <= t < U[k + 1]):
        k += 1
    d = [list(P[j + k - p]) for j in range(p + 1)]
    for r in range(1, p + 1):
        for j in range(p, r - 1, -1):
            den = U[j + 1 + k - r] - U[j + k - p]
            a = 0.0 if den == 0 else (t - U[j + k - p]) / den
            d[j] = [(1 - a) * d[j - 1][i] + a * d[j][i] for i in range(len(d[j]))]
    q = d[p]
    if rational:
        return (q[0] / q[3], q[1] / q[3], q[2] / q[3])
    return (q[0], q[1], q[2])


def _expand_knots(n, knots_p, mult_p):
    knots = n[knots_p]["knots"]
    mult = n[mult_p]["mult"]
    return [k for k, m in zip(knots, mult) for _ in range(m)]


def _span(U, deg, nv, t):
    """The knot span holding t, clamped to the valid range."""
    lo, hi = deg, nv - 1
    if t >= U[hi + 1]:
        return hi
    if t <= U[lo]:
        return lo
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if U[mid] <= t:
            lo = mid
        else:
            hi = mid - 1
    return lo


def _basis(U, deg, k, t):
    """The deg+1 non-zero B-spline basis functions at t in span k."""
    N = [1.0] + [0.0] * deg
    left = [0.0] * (deg + 1)
    right = [0.0] * (deg + 1)
    for j in range(1, deg + 1):
        left[j] = t - U[k + 1 - j]
        right[j] = U[k + j] - t
        saved = 0.0
        for r in range(j):
            den = right[r + 1] + left[j - r]
            tmp = N[r] / den if den else 0.0
            N[r] = saved + right[r + 1] * tmp
            saved = left[j - r] * tmp
        N[j] = saved
    return N


class Nurbs:
    """A NURBS curve (any dimension) or surface from its XT node, for evaluation."""

    def __init__(self, n, nb):
        self.surface = nb.name == "NURBS_SURF"
        dim = nb["vertex_dim"]
        self.rational = bool(nb.get("rational"))
        verts = n[nb["bspline_vertices"]]["vertices"]
        if self.surface:
            self.du, self.dv = nb["u_degree"], nb["v_degree"]
            self.nu, self.nv = nb["n_u_vertices"], nb["n_v_vertices"]
            self.U = _expand_knots(n, nb["u_knots"], nb["u_knot_mult"])
            self.V = _expand_knots(n, nb["v_knots"], nb["v_knot_mult"])
            count = self.nu * self.nv
            ok = len(self.U) == self.nu + self.du + 1 and len(self.V) == self.nv + self.dv + 1
        else:
            self.du, self.nu = nb["degree"], nb["n_vertices"]
            self.U = _expand_knots(n, nb["knots"], nb["knot_mult"])
            count = self.nu
            ok = len(self.U) == self.nu + self.du + 1
        if not ok or len(verts) < count * dim:
            raise ValueError("unexpected NURBS layout")
        self.P = [verts[i * dim:(i + 1) * dim] for i in range(count)]
        self.dim = dim

    def range(self):
        return self.U[self.du], self.U[self.nu]

    def _out(self, q):
        if self.rational:
            w = q[-1] or 1.0
            return tuple(x / w for x in q[:-1])
        return tuple(q)

    def at(self, u, v=None):
        k = _span(self.U, self.du, self.nu, u)
        Nu = _basis(self.U, self.du, k, u)
        q = [0.0] * self.dim
        if not self.surface:
            for a in range(self.du + 1):
                p = self.P[k - self.du + a]
                for i in range(self.dim):
                    q[i] += Nu[a] * p[i]
            return self._out(q)
        m = _span(self.V, self.dv, self.nv, v)
        Nv = _basis(self.V, self.dv, m, v)
        for a in range(self.du + 1):
            row = (k - self.du + a) * self.nv
            for b in range(self.dv + 1):
                w = Nu[a] * Nv[b]
                p = self.P[row + m - self.dv + b]
                for i in range(self.dim):
                    q[i] += w * p[i]
        return self._out(q)


def surface_at(n, s, u, v, _cache={}):
    """A point on a Parasolid surface from its (u, v) parameters, or None."""
    name = s.name
    if name == "PLANE":
        o, nrm, x = s["pvec"], unit(s["normal"]), unit(s["x_axis"])
        return add(o, add(mul(x, u), mul(cross(nrm, x), v)))
    if name in ("CYLINDER", "CONE"):
        a, x = unit(s["axis"]), unit(s["x_axis"])
        y = cross(a, x)
        r = s["radius"]
        if name == "CONE":
            r += v * s["sin_half_angle"] / s["cos_half_angle"]
        ring = add(mul(x, math.cos(u)), mul(y, math.sin(u)))
        return add(s["pvec"], add(mul(ring, r), mul(a, v)))
    if name == "SPHERE":
        a, x = unit(s["axis"]), unit(s["x_axis"])
        y = cross(a, x)
        ring = add(mul(x, math.cos(u)), mul(y, math.sin(u)))
        r = s["radius"]
        return add(s["centre"], add(mul(ring, r * math.cos(v)), mul(a, r * math.sin(v))))
    if name == "TORUS":
        a, x = unit(s["axis"]), unit(s["x_axis"])
        y = cross(a, x)
        ring = add(mul(x, math.cos(u)), mul(y, math.sin(u)))
        R, r = s["major_radius"], s["minor_radius"]
        return add(s["centre"], add(mul(ring, R + r * math.cos(v)), mul(a, r * math.sin(v))))
    if name == "B_SURFACE":
        key = id(s)
        if key not in _cache:
            try:
                _cache[key] = (s, Nurbs(n, n[s["nurbs"]]))
            except Exception:
                _cache[key] = (s, None)
        ev = _cache[key][1]
        return ev.at(u, v) if ev else None
    return None


def sp_curve_points(n, sp, t0=None, t1=None, count=48):
    """Points along an SP_CURVE (a 2D B-curve in a surface's parameter space)."""
    s = n.get(sp.get("surface"))
    bc = n.get(sp.get("b_curve"))
    if s is None or bc is None or n.get(bc.get("nurbs")) is None:
        return None
    try:
        c = Nurbs(n, n[bc["nurbs"]])
    except Exception:
        return None
    a, b = c.range()
    t0 = a if t0 is None else t0
    t1 = b if t1 is None else t1
    out = []
    for i in range(count + 1):
        uv = c.at(t0 + (t1 - t0) * i / count)
        p = surface_at(n, s, uv[0], uv[1])
        if p is None:
            return None
        out.append(p)
    return out


def _seg_cross(p, q, r, s):
    """Where 2D segments pq and rs cross, as (t along pq, u along rs), or None."""
    d1 = (q[0] - p[0], q[1] - p[1])
    d2 = (s[0] - r[0], s[1] - r[1])
    den = d1[0] * d2[1] - d1[1] * d2[0]
    if abs(den) < 1e-30:
        return None
    w = (r[0] - p[0], r[1] - p[1])
    t = (w[0] * d2[1] - w[1] * d2[0]) / den
    u = (w[0] * d1[1] - w[1] * d1[0]) / den
    eps = 1e-9
    if -eps <= t <= 1 + eps and -eps <= u <= 1 + eps:
        return min(max(t, 0.0), 1.0), min(max(u, 0.0), 1.0)
    return None


def chain_pieces(pieces):
    """Oriented polylines put in the order where each starts nearest where the one before
    ends: tried from each piece in turn, the order with the smallest gaps."""
    def gap(a, b):
        return math.hypot(a[0] - b[0], a[1] - b[1])
    best = None
    for i in range(len(pieces)):
        left = pieces[:i] + pieces[i + 1:]
        out, total = [pieces[i]], 0.0
        while left:
            k = min(range(len(left)), key=lambda k: gap(out[-1][-1], left[k][0]))
            total += gap(out[-1][-1], left[k][0])
            out.append(left.pop(k))
        if best is None or total < best[0]:
            best = (total, out)
    return best[1]


def is_ring(pl):
    """A whole circle or closed spline: it ends where it starts, give or take one sample step."""
    if len(pl) < 3:
        return False
    steps = sorted(math.hypot(pl[k][0] - pl[k - 1][0], pl[k][1] - pl[k - 1][1]) for k in range(1, len(pl)))
    return math.hypot(pl[0][0] - pl[-1][0], pl[0][1] - pl[-1][1]) <= 1.5 * steps[len(steps) // 2]


def _ring_from(ring, k, pt):
    """A closed polyline as one run from pt, after point k-1, all the way round back to pt."""
    n = len(ring)
    return [pt] + [ring[(k + m) % n] for m in range(n)] + [pt]


def trim_at_meeting(a, b, a_ring=False, b_ring=False):
    """Two consecutive pieces of a sketch loop, each cut back to where they meet: where they
    cross nearest the join, else at their closest sample points. A line is sampled at its two
    ends only, so closest samples alone can't cut back one that runs on past its neighbour.
    A ring (a whole circle) crosses its neighbour twice and where its samples start means
    nothing, so the open piece alone says which crossing is the join: `b_ring` is then run
    from there all the way round, for the next join to cut, and `a_ring` (such a run, met
    again) only gives up its end. Two rings meeting keep their closest samples."""
    if a_ring and b_ring:
        dd, ia, ib = min((((x[0] - y[0]) ** 2 + (x[1] - y[1]) ** 2), ia, ib)
                         for ia, x in enumerate(a) for ib, y in enumerate(b))
        return a[:ia + 1], b[ib:]
    # a's first point and b's last are joins with the pieces either side, not this one
    ra = range(1 if len(a) > 1 else 0, len(a))
    rb = range(0, len(b) - 1 if len(b) > 1 else len(b))
    dd, ia, ib = min((((a[ia][0] - b[ib][0]) ** 2 + (a[ia][1] - b[ib][1]) ** 2), ia, ib)
                     for ia in ra for ib in rb)
    if dd > 1e-10 and len(a) > 1 and len(b) > 1:   # more than 10 µm apart: not touching
        def cum(pl):
            out = [0.0]
            for k in range(1, len(pl)):
                out.append(out[-1] + math.hypot(pl[k][0] - pl[k - 1][0], pl[k][1] - pl[k - 1][1]))
            return out
        La, Lb = cum(a), cum(b)
        nb = len(b) if b_ring else len(b) - 1        # a ring's closing segment counts too
        best = None
        for i in range(len(a) - 1):
            p, q = a[i], a[i + 1]
            for j in range(nb):
                r, s_ = b[j], b[(j + 1) % len(b)]
                if max(p[0], q[0]) < min(r[0], s_[0]) or max(r[0], s_[0]) < min(p[0], q[0]) or \
                        max(p[1], q[1]) < min(r[1], s_[1]) or max(r[1], s_[1]) < min(p[1], q[1]):
                    continue
                x = _seg_cross(p, q, r, s_)
                if x is None:
                    continue
                t, u = x
                score = 0.0 if a_ring else La[-1] - (La[i] + t * (La[i + 1] - La[i]))
                if not b_ring:
                    score += Lb[j] + u * (Lb[j + 1] - Lb[j])
                if best is None or score < best[0]:
                    best = (score, i, j, (p[0] + t * (q[0] - p[0]), p[1] + t * (q[1] - p[1])))
        if best is not None:
            _s, i, j, pt = best
            return a[:i + 1] + [pt], (_ring_from(b, j + 1, pt) if b_ring else [pt] + b[j + 1:])
    if b_ring:
        return a[:ia + 1], _ring_from(b, ib + 1, b[ib])
    return a[:ia + 1], b[ib:]


def trim_loop(segs):
    """A loop's pieces, in order, each cut back to where it meets the next."""
    rings = [is_ring(sg) for sg in segs]
    if len(segs) < 2:
        return segs
    if rings[0] and not all(rings):
        k = rings.index(False)                       # start at an open piece
        segs, rings = segs[k:] + segs[:k], rings[k:] + rings[:k]
    cut = [list(sg) for sg in segs]
    n = len(cut)
    every = all(rings)
    for i in range(n):
        j = (i + 1) % n
        cut[i], cut[j] = trim_at_meeting(cut[i], cut[j], rings[i] or every, rings[j] or every)
    return cut


def sub_polyline(pts, closed, s, e):
    iS = min(range(len(pts)), key=lambda i: length(sub(pts[i], s)))
    iE = min(range(len(pts)), key=lambda i: length(sub(pts[i], e)))
    if closed:
        out = [s]
        i = iS
        n = len(pts)
        steps = (iE - iS) % n or n
        for _ in range(steps - 1):
            i = (i + 1) % n
            out.append(pts[i])
        out.append(e)
        return out
    if iS <= iE:
        mid = pts[iS + 1:iE]
    else:
        mid = pts[iE + 1:iS][::-1]
    return [s] + mid + [e]


def polyline_length(pl):
    return sum(length(sub(pl[i + 1], pl[i])) for i in range(len(pl) - 1))


def polyline_mid(pl, with_tangent=False, frac=0.5):
    """The point `frac` of the way along the polyline (its middle by default)."""
    if not pl:
        return (None, None) if with_tangent else None
    if len(pl) == 1:
        return (pl[0], (1, 0, 0)) if with_tangent else pl[0]
    half = polyline_length(pl) * frac
    acc = 0.0
    for i in range(len(pl) - 1):
        seg = length(sub(pl[i + 1], pl[i]))
        if acc + seg >= half and seg > 0:
            t = (half - acc) / seg
            p = add(pl[i], mul(sub(pl[i + 1], pl[i]), t))
            return (p, unit(sub(pl[i + 1], pl[i]))) if with_tangent else p
        acc += seg
    return (pl[-1], unit(sub(pl[-1], pl[-2]))) if with_tangent else pl[-1]


def newell_normal(pts):
    n = [0.0, 0.0, 0.0]
    for i in range(len(pts)):
        a, b = pts[i], pts[(i + 1) % len(pts)]
        n[0] += (a[1] - b[1]) * (a[2] + b[2])
        n[1] += (a[2] - b[2]) * (a[0] + b[0])
        n[2] += (a[0] - b[0]) * (a[1] + b[1])
    return unit(tuple(n))


def point_in_poly(p, poly):
    """Even-odd test of a 2D point against a closed polygon."""
    x, y = p
    inside = False
    for i in range(len(poly)):
        (x1, y1), (x2, y2) = poly[i], poly[i - 1]
        if (y1 > y) != (y2 > y) and x < x1 + (y - y1) * (x2 - x1) / (y2 - y1):
            inside = not inside
    return inside


def interior_point_2d(polys):
    """A point inside the region bounded by closed polygons (even-odd), far from its edges."""
    pts = [p for poly in polys for p in poly]
    if len(pts) < 3:
        return None
    xs, ys = [p[0] for p in pts], [p[1] for p in pts]
    x0, x1, y0, y1 = min(xs), max(xs), min(ys), max(ys)
    segs = []
    for poly in polys:
        for i in range(len(poly)):
            a, b = poly[i], poly[(i + 1) % len(poly)]
            if a != b:
                segs.append((a, b))

    def crossings(v, axis):
        out = []
        o = 1 - axis
        for a, b in segs:
            if (a[axis] > v) != (b[axis] > v):
                t = (v - a[axis]) / (b[axis] - a[axis])
                out.append(a[o] + t * (b[o] - a[o]))
        out.sort()
        return [(out[i], out[i + 1]) for i in range(0, len(out) - 1, 2)]

    best = None
    for k in range(1, 40):
        y = y0 + (y1 - y0) * (k / 40.0) + (y1 - y0) * 1e-7
        for a, b in crossings(y, 1):
            x = (a + b) / 2
            wv = 0.0
            for c, d in crossings(x, 0):
                if c <= y <= d:
                    wv = min(y - c, d - y)
            score = min((b - a) / 2, wv)
            if best is None or score > best[0]:
                best = (score, (x, y))
    return best[1] if best else None


# --------------------------------------------------------------------------- persistent names (§7)
class Resolver:
    def __init__(self, ws, feats, calls, parts):
        self.names = {}
        for i, t, d in ws.rows("select NameID, Type, Data from HistoryNames", "HistoryNames"):
            try:
                self.names[i] = (t, json.loads(text(d)))
            except ValueError:
                self.names[i] = (t, {})
        self.feats, self.calls, self.parts = feats, calls, parts
        self.call_index = {id(c): i for i, c in enumerate(calls)}
        self.feat_of_call = {}
        for f in feats:
            for c in f.calls:
                if id(c) in self.call_index:
                    self.feat_of_call[self.call_index[id(c)]] = f
        # where each generated name was born
        self.origin = {}
        for i, c in enumerate(calls):
            for pid, _b, _a, tags, names, _m in c.entries:
                for tag, nm in zip(tags, names):
                    self.origin.setdefault(nm, []).append((i, pid, tag))
        # per partition: [(call index, before, after)]
        self.history = collections.defaultdict(list)
        for i, c in enumerate(calls):
            for pid, b, a, *_ in c.entries:
                self.history[pid].append((i, b, a))
        self.prefix = collections.defaultdict(list)
        for n, (t, j) in self.names.items():
            if t == 0 and "callKey" in j:
                self.prefix[(j["callKey"]["nodeID"], j.get("qualifier"))].append(n)

    # -- partitions over time
    def pmark_at(self, pid, t):
        """Pmark of partition pid just before global call t; False when it holds no body then."""
        last = None
        for i, b, a in self.history.get(pid, []):
            if i >= t:
                if last is None:
                    return False
                break
            last = a if a is not None else False
        return last if last is not None else False

    def topo_at(self, pid, t):
        pm = self.pmark_at(pid, t)
        if pm is False or pid not in self.parts:
            return None
        return self.parts[pid].at(pm)

    def topo_after(self, call_idx, pid):
        for pid2, _b, a, *_ in self.calls[call_idx].entries:
            if pid2 == pid and a is not None and pid in self.parts:
                return self.parts[pid].at(a)
        return None

    def live_partitions(self, t):
        return [pid for pid in self.history if self.pmark_at(pid, t) is not False and pid in self.parts]

    # -- tags
    def track(self, start_call, pid, tag, t):
        cache = self.__dict__.setdefault("_track_cache", {})
        key = (start_call, pid, tag, t)
        if key not in cache:
            cache[key] = frozenset(self._track(start_call, pid, tag, t))
        return set(cache[key])

    def _track(self, start_call, pid, tag, t):
        """Follow (partition, tag) through the calls after start_call, up to call t.

        A call's mapping entry [new, [same-partition sources], [[k, [sources]], ...]] names
        sources in other partitions by k, an index into the partitions this call writes (its
        entries, in order), continued by those earlier calls of the same feature wrote and
        then by the bodies the feature takes as input (a mirror or pattern copies a body it
        does not change, so that body has no entry). A name does not follow onto such a copy:
        Shapr3D names the copy afresh."""
        cur = {(pid, tag)}
        for i in range(start_call + 1, t):
            c = self.calls[i]
            if not any(P == q for q, _x in cur for P, *_ in c.entries) and \
                    not any(len(e[5] or []) for e in c.entries if e[0] not in {q for q, _x in cur}):
                continue
            written = [e[0] for e in c.entries]
            deleted = {e[0] for e in c.entries if e[2] is None}
            nxt = set(cur)
            others_cache = {}
            for P, _b, _a, _tags, _names, mapping in c.entries:
                if not mapping:
                    continue
                for ent in mapping:
                    if not isinstance(ent, list) or len(ent) < 2:
                        continue
                    new = ent[0]
                    srcs = {(P, s) for s in ent[1]}
                    for k_olds in (ent[2] if len(ent) > 2 else []):
                        k, olds = k_olds[0], k_olds[1]
                        if i not in others_cache:
                            others_cache[i] = self.call_inputs(i, written)
                        others = others_cache[i]
                        if 0 <= k < len(others):
                            srcs |= {(others[k], o) for o in olds}
                    hit = srcs & cur
                    if hit and all(h[0] != P and h[0] not in written for h in hit):
                        # a copy of a body the call leaves alone (mirror, pattern, copying
                        # move): the copy gets names of its own, the original keeps these
                        continue
                    if hit:
                        nxt -= {h for h in hit if h[0] == P or h[0] in deleted}
                        nxt.add((P, new))
            cur = nxt
        return cur

    def call_inputs(self, i, written):
        cache = self.__dict__.setdefault("_inputs_cache", {})
        if i not in cache:
            cache[i] = self._call_inputs(i, written)
        return cache[i]

    def _call_inputs(self, i, written):
        out = list(written)
        f = self.feat_of_call.get(i)
        if f is None:
            return out
        for cc in f.calls:
            ci = self.call_index.get(id(cc))
            if ci is not None and ci < i:
                for q, *_ in cc.entries:
                    if q not in out:
                        out.append(q)
        ins = []
        for prm in f.params[:2]:
            if not prm or prm[0] not in (7, 9):
                continue
            for n in (tv_names(prm) if prm[0] == 9 else [tv_name(prm)]):
                for q, tg in sorted(self.resolve(n, i)):
                    if tg == 0 and q not in out and q not in ins:
                        ins.append(q)
        return out + (self.input_order(i, len(out), ins) if len(ins) > 1 else ins)

    def input_order(self, i, base, ins):
        """The order a call's mappings number its input bodies in. It is not the order of the
        parameters (the sample files show descending partition ids, and other orders), so it is
        read from the mappings: each input position goes to the body whose entities have the same
        kind and surface type as the ones mapped from it. Descending ids settle ties."""
        def kind(t, x):
            if t is None:
                return None
            if x in t.faces:
                sf = t.surface(t.faces[x])
                return ("F", sf.name if sf else None)
            return ("E",) if x in t.edges else ("V",) if x in t.vertices else None
        topo = {pid: self.topo_at(pid, i) for pid in ins}
        score = collections.defaultdict(collections.Counter)
        for pid2, _b, _a, _tags, _names, mapping in self.calls[i].entries:
            after = self.topo_after(i, pid2)
            for ent in mapping or []:
                if not isinstance(ent, list) or len(ent) < 3 or not ent[0]:
                    continue
                kn = kind(after, ent[0])
                if kn is None:
                    continue
                for k, olds in ent[2] or []:
                    j = k - base
                    if 0 <= j < len(ins):
                        for pid in ins:
                            if all(kind(topo[pid], o) == kn for o in olds):
                                score[j][pid] += 1
        desc = sorted(ins, reverse=True)
        pairs = sorted(((-score[j][pid], 0 if desc[j] == pid else 1, j, pid)
                        for j in range(len(ins)) for pid in ins if score[j][pid]))
        order, used = [None] * len(ins), set()
        for _s, _t, j, pid in pairs:
            if order[j] is None and pid not in used:
                order[j] = pid
                used.add(pid)
        rest = [pid for pid in desc if pid not in used]
        return [x if x is not None else rest.pop(0) for x in order]

    def resolve(self, name, t, depth=0):
        """Name -> set of (partition, Parasolid node_id) just before global call t."""
        cache = self.__dict__.setdefault("_resolve_cache", {})
        key = (name, t)
        if key not in cache:
            if depth > 40:
                return set()
            cache[key] = frozenset(self._resolve(name, t, depth))
        return set(cache[key])

    def source_sig(self, j):
        """What a generated name was made from, as curve tokens: the curves of each source
        fin (a side face) or region (a cap)."""
        out = set()
        for n in j.get("sourceTopologyNames", []) or []:
            ty, jj = self.names.get(n, (None, {}))
            if ty == 4:
                for oe in (jj.get("fin") or {}).get("originalEdgesWithSense", []):
                    out.add(("fin", oe.get("originalEdgeOrCurve")))
            elif ty == 3:
                for fins in [jj.get("fins", [])] + [lp if isinstance(lp, list) else [lp]
                                                    for lp in jj.get("finsOfInnerLoops", [])]:
                    for fin in fins:
                        for oe in fin.get("originalEdgesWithSense", []):
                            out.add(("reg", oe.get("originalEdgeOrCurve")))
            else:
                out.add(("name", n))
        return out

    def stand_in(self, name):
        """A generated name that was never written (the feature was evaluated again since, and
        the name comes from the earlier run) -> the name the same feature gives now to the face
        made from the same curves, or None."""
        cache = self.__dict__.setdefault("_stand_in", {})
        if name in cache:
            return cache[name]
        idx = self.__dict__.get("_gen_index")
        if idx is None:
            idx = self._gen_index = collections.defaultdict(list)
            for n, (ty, j) in self.names.items():
                if ty == 0 and isinstance(j.get("callKey"), dict):
                    ck = j["callKey"]
                    idx[(ck.get("nodeID"), tuple(ck.get("entropy") or []), j.get("qualifier"))].append(n)
        _ty, j = self.names[name]
        ck = j.get("callKey") or {}
        key = (ck.get("nodeID"), tuple(ck.get("entropy") or []), j.get("qualifier"))
        sig = self.source_sig(j)
        best = None
        for n2 in idx.get(key, []):
            if n2 == name or not self.origin.get(n2):
                continue
            sig2 = self.source_sig(self.names[n2][1])
            common = len(sig & sig2)
            if not common:
                continue
            score = common / len(sig | sig2)
            if best is None or score > best[0]:
                best = (score, n2)
        cache[name] = best[1] if best else None
        return cache[name]

    def _resolve(self, name, t, depth=0):
        if depth > 40 or name not in self.names:
            return set()
        ty, j = self.names[name]
        r = lambda n: self.resolve(n, t, depth + 1)  # noqa: E731
        if ty == 0:
            out = set()
            for i, pid, tag in self.origin.get(name, []):
                if i < t:
                    out |= self.track(i, pid, tag, t)
            if not self.origin.get(name):
                alt = self.stand_in(name)
                if alt is not None:
                    out |= r(alt)
            return out
        if ty in (5, 6):
            out = set()
            for o in j.get("originals", []):
                out |= r(o)
            return out
        if ty == 8:
            # a body, by a weak name and the names of its faces: when the weak name no longer
            # leads anywhere (the body moved to another partition), the faces still do
            out = r(j["weakName"]) if j.get("weakName") is not None else set()
            if not out:
                count = collections.Counter(pid for n in j.get("faceNames", []) for pid, _tag in r(n))
                if count:
                    top = max(count.values())
                    out = {(pid, 0) for pid, c in count.items() if c == top}
            return out
        if ty == 18:
            return r(j["nameToAnchor"])
        if ty == 19:
            return r(j["wrappedName"])
        if ty == 1:
            key = (j["callKeyPrefix"]["nodeID"], j.get("qualifier"))
            out = set()
            for n in self.prefix.get(key, []):
                out |= r(n)
            return out
        if ty == 7:
            A = set()
            for o in j.get("neighborFaceOriginals0", []):
                A |= r(o)
            B = set()
            for o in j.get("neighborFaceOriginals1", []):
                B |= r(o)
            out = set()
            for pid in {p for p, _ in A} & {p for p, _ in B}:
                topo = self.topo_at(pid, t)
                if topo is None:
                    continue
                a = {tag for p, tag in A if p == pid}
                b = {tag for p, tag in B if p == pid}
                for eid, e in topo.edges.items():
                    fs = {f["node_id"] for f in topo.edge_faces(e)}
                    if (fs & a) and (fs & b) and (len(fs) > 1 or (a & b)):
                        out.add((pid, eid))
            if not out and j.get("originals"):
                for o in j["originals"]:
                    out |= r(o)
            return out
        if ty in (9, 10):
            cand = r(j["weakName"]) if j.get("weakName") is not None else set()
            if len(cand) > 1 and j.get("corners"):
                corner_edges = set()
                for pair in j["corners"]:
                    for n in pair:
                        corner_edges |= r(n)
                scored = []
                for pid, tag in cand:
                    topo = self.topo_at(pid, t)
                    if topo is None or tag not in topo.faces:
                        continue
                    es = {(pid, e["node_id"]) for e in topo.face_edges(topo.faces[tag])}
                    scored.append((len(es & corner_edges), (pid, tag)))
                if scored:
                    top = max(s for s, _ in scored)
                    cand = {x for s, x in scored if s == top}
            if len(cand) > 1 and j.get("fins"):
                # an edge split in pieces along one curve: keep the piece whose loop neighbours
                # are the edges the name records either side of it
                near = set()
                for fn in j["fins"]:
                    for k in ("nextFinEdge", "prevFinEdge"):
                        if fn.get(k) is not None:
                            near |= r(fn[k])
                scored = []
                for pid, tag in cand:
                    topo = self.topo_at(pid, t)
                    e = topo.edges.get(tag) if topo is not None else None
                    if e is None:
                        continue
                    adj = set()
                    for fin in topo.edge_fins(e):
                        for k in ("forward", "backward"):
                            f2 = topo.n.get(fin.get(k))
                            e2 = topo.n.get(f2.get("edge")) if f2 else None
                            if e2:
                                adj.add((pid, e2["node_id"]))
                    scored.append((len(adj & near), (pid, tag)))
                if scored:
                    top = max(s for s, _ in scored)
                    if top:
                        cand = {x for s, x in scored if s == top}
            return cand
        if ty == 13:
            faces = set()
            for n in j.get("neighborFaces", []):
                faces |= r(n)
            out = set()
            for pid in {p for p, _ in faces}:
                topo = self.topo_at(pid, t)
                if topo is None:
                    continue
                want = {tag for p, tag in faces if p == pid}
                for vid, v in topo.vertices.items():
                    fs = set()
                    for e in topo.edges.values():
                        fins = topo.edge_fins(e)
                        if any(topo.n.get(fn.get("vertex")) is v for fn in fins):
                            fs |= {f["node_id"] for f in topo.edge_faces(e)}
                    if want <= fs:
                        out.add((pid, vid))
            return out
        return set()

    def entities(self, name, t, kinds=("face", "edge", "body", "vertex")):
        """Name -> [(pid, kind, node, topo)] that exist just before call t."""
        out = []
        for pid, tag in sorted(self.resolve(name, t)):
            topo = self.topo_at(pid, t)
            if topo is None:
                continue
            kind, node = topo.entity(tag)
            if kind in kinds:
                out.append((pid, kind, node, topo))
        return out

    def unwrap(self, name):
        seen = 0
        while name in self.names and self.names[name][0] == 19 and seen < 20:
            name = self.names[name][1]["wrappedName"]
            seen += 1
        return name
