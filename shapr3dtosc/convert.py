"""Rebuild a Shapr3D history as SolidCraft commands."""
import collections
import json
import math
import os
import re
import subprocess
import sys

from . import mp
from .core import *  # noqa: F401,F403

# --------------------------------------------------------------------------- bodies: names, colours (§13)
LIBRARY_COLOURS = {132: "#CEB48A", 48: "#553D2F"}


def fit_spline_as_bspline(d):
    """Shapr3D's fit-point spline (curve type 4) also stores the B-spline it solved for: its
    control points, knots and degree. Drawn as that B-spline it is exact; the fit points only
    give its ends their point ids."""
    cps = [dict(p) for p in d["controlPointPositions"]]
    fit = d.get("interpolatingPoints") or []
    if fit:
        cps[0]["id"], cps[-1]["id"] = fit[0].get("id"), fit[-1].get("id")
    out = {k: d[k] for k in ("knots", "multiplicities", "weights", "degree", "periodic") if k in d}
    out.update(type=3, controlPoints=cps)
    return out


def benign_drop(err):
    """A dropped step that loses nothing: an edge SolidCraft had already projected into the sketch."""
    return "already projected into this sketch" in (err or "")


def body_props(ws, feats, calls, resolver):
    """Partition -> {name, colour} from Metadata, following §13.2."""
    names = resolver.names
    meta = collections.defaultdict(dict)
    for nid, mid, mt, d in ws.rows(
            "select a.NameID, a.MetadataID, m.MetadataTypeID, cast(m.Data as text) "
            "from MetadataAssignments a join Metadata m using(MetadataID)", "MetadataAssignments"):
        meta[nid][mt] = (mid, d)
    up = collections.defaultdict(set)
    prefix = collections.defaultdict(set)
    for n, (t, j) in names.items():
        if t in (5, 6):
            for o in j.get("originals", []):
                up[o].add(n)
        elif t == 18:
            up[j["nameToAnchor"]].add(n)
        elif t == 19:
            up[j["wrappedName"]].add(n)
        elif t == 1:
            prefix[(j["callKeyPrefix"]["nodeID"], j.get("qualifier"))].add(n)
    for n, (t, j) in names.items():
        if t == 0 and "callKey" in j:
            up[n] |= prefix.get((j["callKey"]["nodeID"], j.get("qualifier")), set())
    instances = {}
    for iid, did, props in ws.rows("select InstanceID, DefinitionID, Properties from MaterialInstances",
                                   "MaterialInstances"):
        try:
            instances[iid] = (did, mp.unpack(props))
        except Exception:
            pass
    body_name = {}
    for c in calls:
        for pid, _b, _a, tags, nms, _m in c.entries:
            if 0 in tags:
                body_name[pid] = nms[tags.index(0)]
    out = {}
    for pid, gen in body_name.items():
        props = {}
        source = gen
        hops = 0
        while source is not None and hops < 20 and not all(mt in props for mt in (0, 2)):
            hops += 1
            seen, stack = {source}, [source]
            while stack:
                for n in up[stack.pop()]:
                    if n not in seen:
                        seen.add(n)
                        stack.append(n)
            anchors = [n for n in seen if n in names and names[n][0] == 18]
            for mt in (0, 2):
                having = [n for n in anchors if mt in meta[n]]
                if having and mt not in props:
                    best = max(having, key=lambda n: names[n][1]["callKey"]["nodeID"])
                    props[mt] = meta[best][mt]
            t, j = names.get(source, (None, {}))
            srcs = j.get("sourceTopologyNames") if t == 0 else None
            source = srcs[0] if srcs else None
        colour = None
        if 2 in props:
            try:
                did, p = instances.get(int(props[2][1]), (None, None))
            except ValueError:
                did, p = None, None
            if p:
                rgba = p[0]
                if rgba == 0xCAFEBABE:
                    colour = LIBRARY_COLOURS.get(did)
                elif rgba != 0xA0A0A4FF:
                    colour = "#%06X" % (rgba >> 8)
        out[pid] = {"name": props.get(0, (None, None))[1], "colour": colour}
    return out


# --------------------------------------------------------------------------- SolidCraft runner
class SolidCraft:
    """Builds the design in steps, each saved as a checkpoint .sc, so a step that SolidCraft
    refuses can be dropped (constraints) or reported (features) without losing the rest."""

    def __init__(self, workdir, cli="solidcraft-cli", verbose=False):
        self.dir, self.cli, self.verbose = workdir, cli, verbose
        self.ck = None
        self.n = 0
        self.script = []

    def _run(self, cmds, save):
        self.n += 1
        path = os.path.join(self.dir, f"step{self.n:04d}.json")
        out = os.path.join(self.dir, f"step{self.n:04d}.out.json")
        with open(path, "w") as f:
            json.dump({"commands": cmds}, f, indent=1)
        argv = [self.cli, "run", path, "--results", "--quiet", "--json-out", out]
        if self.ck:
            argv += ["--in", self.ck]
        if save:
            argv += ["--save", save]
        try:
            p = subprocess.run(argv, capture_output=True, text=True, timeout=STEP_TIMEOUT)
        except subprocess.TimeoutExpired:
            # SolidCraft can spin on one kernel operation; the step fails rather than the run
            return False, None, {"error": f"SolidCraft did not finish in {STEP_TIMEOUT:g} s"}
        res = None
        try:
            with open(out) as f:
                res = json.load(f)
        except (OSError, ValueError):
            pass
        if p.returncode == 0 and isinstance(res, list):
            return True, res, None
        err = res.get("error") if isinstance(res, dict) else None
        if not err:
            err = {"error": (p.stderr or p.stdout).strip() or f"exit {p.returncode}"}
        return False, res, err

    def probe(self, cmds):
        return self._run(cmds, None)

    def mark(self):
        return self.ck, len(self.script)

    def reset(self, m):
        """Back to a mark: the steps committed since are forgotten."""
        self.ck = m[0]
        del self.script[m[1]:]

    def commit(self, steps):
        """Run steps on the current checkpoint. Optional steps that fail are dropped and the rest
        retried. Returns (ok, results, error, dropped)."""
        steps = list(steps)
        dropped = []
        while True:
            if not steps:
                return True, [], None, dropped
            save = os.path.join(self.dir, f"ck{self.n + 1:04d}.sc")
            ok, res, err = self._run([{"command": s["command"], "params": s["params"]} for s in steps], save)
            if ok:
                self.ck = save
                self.script.extend({"command": s["command"], "params": s["params"]} for s in steps)
                return True, res, None, dropped
            idx = err.get("step") if isinstance(err, dict) else None
            if isinstance(idx, int) and 1 <= idx <= len(steps) and steps[idx - 1].get("optional"):
                dropped.append((steps[idx - 1], err.get("error")))
                del steps[idx - 1]
                continue
            return False, res, err, dropped


STEP_TIMEOUT = float(os.environ.get("SHAPR3DTOSC_STEP_TIMEOUT", "180"))


def step(command, params, optional=False, note=None):
    return {"command": command, "params": params, "optional": optional, "note": note}


# --------------------------------------------------------------------------- the converter
class Converter:
    def __init__(self, shapr_path, workdir, cli="solidcraft-cli", verbose=False):
        self.path = shapr_path
        self.verbose = verbose
        self.ws = Workspace(shapr_path)
        self.feats, self.calls = load_history(self.ws)
        deltas = {pid: d for pid, d in self.ws.rows(
            "select PartitionID, Delta from BodyRevisionDeltas where Phase = 2 and IsDeleted = 0",
            "BodyRevisionDeltas")}
        self.parts = {}
        for pid, blob in self.ws.rows(
                "select PartitionID, Block from BodyRevisionBlocks where Phase = 2 and IsDeleted = 0",
                "BodyRevisionBlocks"):
            try:
                self.parts[pid] = Partition(pid, blob, deltas.get(pid))
            except Exception as e:  # a partition we cannot read only costs the picks on it
                warn(f"partition {pid}: cannot decode Parasolid data ({e})")
        self.R = Resolver(self.ws, self.feats, self.calls, self.parts)
        self.props = body_props(self.ws, self.feats, self.calls, self.R)
        self.sc = SolidCraft(workdir, cli, verbose)
        self.body = {}          # partition -> SolidCraft body name
        self.datum = {}         # construction plane/axis partition -> SolidCraft name
        self.datum_pos = {}     # moved construction plane partition -> (origin m, unit normal)
        self.carried = set()    # new partitions that carry on an input body (and keep its name)
        self.used_names = set()
        self.sketches = {}      # Shapr SketchID -> info dict
        self.report = []        # (feature, status, detail)
        self.edge_src = {}      # edge pick (mm) -> (topology, edge) it was taken from
        self.fitted_last = None  # (feature, mark before, mark after, steps at full size) of the last fitted blend
        self.load_sketch_tables()

    # -- helpers
    def log(self, msg):
        if self.verbose:
            print(msg, file=sys.stderr)

    def note(self, feat, status, detail=""):
        self.report.append((feat.name if feat else "-", status, detail))
        if status != "ok" or self.verbose:
            warn(f"{feat.name if feat else '-'}: {status}{' - ' + detail if detail else ''}")

    def sc_body_name(self, pid):
        if pid in self.body:
            return self.body[pid]
        base = (self.props.get(pid) or {}).get("name") or f"Body {pid}"
        name = base
        k = 2
        while name in self.used_names:
            name = f"{base} ({k})"
            k += 1
        self.used_names.add(name)
        self.body[pid] = name
        return name

    def bodies_of(self, names, t, f=None):
        """SolidCraft bodies for Shapr3D names. Given the feature, a name that leads to several
        bodies keeps those the feature changed, when it changed any."""
        out = []
        written = {e[0] for c in f.calls for e in c.entries} if f is not None else set()
        for n in names:
            ents = self.R.entities(n, t, ("body", "face", "edge"))
            if len({e[0] for e in ents}) > 1 and {e[0] for e in ents} & written:
                ents = [e for e in ents if e[0] in written]
            for pid, kind, _node, _topo in ents:
                if os.environ.get("SHAPR3DTOSC_DEBUG"):
                    warn(f"bodies_of {n} @{t}: {pid} {kind} -> {self.body.get(pid)}")
                if pid in self.body and self.body[pid] not in out:
                    out.append(self.body[pid])
        return out

    # -- sketch tables
    def load_sketch_tables(self):
        ws = self.ws
        for row in ws.rows("select SketchID, Name, IsHidden, PlaneCenterX, PlaneCenterY, PlaneCenterZ, "
                           "PlaneNormX, PlaneNormY, PlaneNormZ, PlaneUDirX, PlaneUDirY, PlaneUDirZ "
                           "from SketchControllers", "SketchControllers"):
            sid = row[0]
            C, N, U = tuple(row[3:6]), unit(tuple(row[6:9])), unit(tuple(row[9:12]))
            self.sketches[sid] = {"id": sid, "name": text(row[1]) or f"Sketch {sid}", "hidden": bool(row[2]),
                                  "C": C, "N": N, "U": U, "V": cross(N, U), "curves": {}, "groups": [],
                                  "locked": [], "constraints": [], "symbols": [], "construction": set(),
                                  "points": {}, "managed": {}}
        for cid, sid, data, managed in ws.rows(
                "select CurveID, SketchID, Data, ManagedCurveType from SketchCurves", "SketchCurves"):
            if sid in self.sketches:
                self.sketches[sid]["curves"][cid] = (json.loads(text(data)), managed)
        for sid, data in ws.rows("select SketchID, Data from ConstraintPointProperties",
                                 "ConstraintPointProperties"):
            if sid in self.sketches:
                d = json.loads(text(data))
                self.sketches[sid]["groups"] = [g["points"] for g in d.get("groups", []) if not g.get("isBroken")]
                self.sketches[sid]["locked"] = d.get("locked", [])
        for sid, data, broken in ws.rows("select SketchID, Data, IsBroken from Constraints", "Constraints"):
            if sid in self.sketches and not broken:
                self.sketches[sid]["constraints"].append(json.loads(text(data)))
        for sid, data in ws.rows("select SketchID, Data from Symbols", "Symbols"):
            if sid in self.sketches:
                self.sketches[sid]["symbols"].append(json.loads(text(data)))
        for sid, data in ws.rows("select SketchID, ConstructionCurves from ConstructionSketches",
                                 "ConstructionSketches"):
            if sid in self.sketches and data:
                self.sketches[sid]["construction"] = {e.get("id") if isinstance(e, dict) else e
                                                      for e in json.loads(text(data)).get("elements", [])}
        for pid, sid, data, typ in ws.rows("select PointID, SketchID, Data, Type from StandaloneConstraintPoints",
                                           "StandaloneConstraintPoints"):
            if sid in self.sketches:
                self.sketches[sid]["points"][pid] = (json.loads(text(data)), typ)
        for nid, sid, mats in ws.rows("select NameID, SketchID, MaterializedCurves from HistoryManagedSketchCurves",
                                      "HistoryManagedSketchCurves"):
            if sid in self.sketches:
                try:
                    for cid in json.loads(text(mats)):
                        self.sketches[sid]["managed"][cid] = nid
                except (ValueError, TypeError):
                    pass

    # -- conversion
    def run(self):
        stop = os.environ.get("SHAPR3DTOSC_STOP_AFTER")   # debugging: stop after this feature
        for f in self.feats:
            if stop and self.report and self.report[-1][0] == stop:
                break
            if f.suppressed:
                self.note(f, "skipped", "suppressed in Shapr3D")
                continue
            handler = getattr(self, "op_" + f.op, None)
            if handler is None and f.op.startswith("CreateCGPlane"):
                handler = self.datum_plane
            elif handler is None and f.op.startswith("CreateCGAxis"):
                handler = self.datum_axis
            if handler is None:
                self.note(f, "unsupported", f"no SolidCraft equivalent for Shapr3D's {f.op} yet")
                continue
            known, n_report = dict(self.body), len(self.report)
            try:
                handler(f)
            except Exception as e:  # keep going: one bad feature should not lose the rest
                if self.verbose:
                    import traceback
                    traceback.print_exc()
                self.note(f, "failed", f"{type(e).__name__}: {e}")
            if any(r[0] == f.name and r[1] == "failed" for r in self.report[n_report:]):
                # the bodies it would have made do not exist in SolidCraft: forget their names,
                # so later features say so rather than pick a body that is not there
                for pid in [pid for pid in self.body if pid not in known]:
                    name = self.body.pop(pid)
                    if name not in self.body.values():
                        self.used_names.discard(name)
        self.finish()

    def commit(self, f, steps, what=None):
        ok, res, err, dropped = self.sc.commit(steps)
        for s, e in dropped:
            if not benign_drop(e):
                self.note(f, "dropped", f"{s.get('note') or s['command']}: {e}")
        if not ok:
            self.note(f, "failed", (err or {}).get("error", "?"))
            return None
        return res

    # .. sketches
    def sc_frame(self, sk, plane):
        """The SolidCraft sketch frame (origin mm, x, y) a sketch.create with `plane` gets."""
        if "x_dir" in plane:
            return (tuple(plane["origin"]), tuple(plane["x_dir"]), tuple(plane["y_dir"]))
        ok, res, err = self.sc.probe([step("sketch.create", {"plane": plane, "name": "__probe",
                                                             "project_edges": False}),
                                      step("sketch.inspect", {"sketch": "__probe"})])
        if not ok:
            return None
        wp = res[-1].get("world_plane") or res[-1].get("plane")
        return (tuple(wp["origin"]), unit(tuple(wp["x_dir"])), unit(tuple(wp["y_dir"])))

    def op_MaterializeSketchPlane(self, f):
        sid = tv(f.params[0])[1]
        sk = self.sketches.get(sid)
        if sk is None:
            self.note(f, "failed", f"sketch {sid} has no data")
            return
        t = f.t0
        explicit = {"origin": mm(sk["C"]), "x_dir": [clean(v, 12) for v in sk["U"]],
                    "y_dir": [clean(v, 12) for v in sk["V"]]}
        plane = explicit
        attach = tv_name(f.params[1]) if len(f.params) > 1 else None
        if attach is not None:
            for pid, kind, node, topo in self.R.entities(attach, t, ("face",)):
                s = topo.surface(node)
                if s is not None and s.name == "PLANE" and abs(dot(unit(s["normal"]), sk["N"])) > 1 - 1e-9:
                    p = topo.face_point(node)
                    if p is not None and abs(dot(sub(p, sk["C"]), sk["N"])) < 1e-7:
                        plane = {"face": mm(p)}
                        if pid in self.body:
                            plane["body"] = self.body[pid]
                break
        frame = self.sc_frame(sk, plane)
        if frame is None and plane is not explicit:
            plane, frame = explicit, self.sc_frame(sk, explicit)
        sk["frame"] = frame
        sk["sc_name"] = f.name
        sk["t"] = t
        create = {"plane": plane, "name": f.name}
        if "face" in plane:
            create["project_edges"] = False
        steps = [step("sketch.create", create)] + self.sketch_steps(sk, t) + [step("sketch.finish", {})]
        if self.commit(f, steps) is not None:
            sk["done"] = True
            self.note(f, "ok")

    def to_sc2(self, sk, p):
        """World point (m) -> SolidCraft sketch [x, y] (mm)."""
        o, x, y = sk["frame"]
        d = sub(mm(p, 12), o)
        return [clean(dot(d, x)), clean(dot(d, y))]

    def s2w(self, sk, x, y):
        return add(sk["C"], add(mul(sk["U"], x), mul(sk["V"], y)))

    def sketch_steps(self, sk, t):
        steps = []
        parent = {}

        def find(a):
            while parent.get(a, a) != a:
                a = parent[a]
            return a
        for g in sk["groups"]:
            for p in g[1:]:
                ra, rb = find(g[0]), find(p)
                if ra != rb:
                    parent[rb] = ra
        rep = {}            # point group -> SolidCraft point id
        pos = {}            # Shapr point id -> sketch (x, y) in metres
        curve_ref = sk["curve_ref"] = {}      # Shapr curve id -> SolidCraft curve operand
        line_dir = {}       # Shapr curve id -> SolidCraft direction (unit 2D)
        sc_o, sc_x, sc_y = sk["frame"]

        def sc_pt(x, y):
            return self.to_sc2(sk, self.s2w(sk, x, y))

        def pt_arg(pid, x, y):
            g = find(pid)
            pos[pid] = (x, y)
            return rep.get(g) or sc_pt(x, y)

        def claim(pid, scid):
            rep.setdefault(find(pid), scid)

        # the sketch origin, where SolidCraft's coincides with Shapr3D's
        for pid, (d, typ) in sk["points"].items():
            if typ == 1:
                xy = sc_pt(d.get("x", 0.0), d.get("y", 0.0))
                if abs(xy[0]) < 1e-6 and abs(xy[1]) < 1e-6:
                    claim(pid, "origin")
                pos[pid] = (d.get("x", 0.0), d.get("y", 0.0))

        # projected (managed) curves: model edges linked into the sketch, or datum axes
        projected = set()
        for cid, (d, managed) in sorted(sk["curves"].items()):
            if managed is None:
                continue
            nid = sk["managed"].get(cid)
            ref = None
            if nid is not None:
                src = nid
                ty, j = self.R.names.get(src, (None, {}))
                if ty == 21:
                    src = j.get("sourceTopologyName", src)
                ents = self.R.entities(src, t, ("edge",))
                if ents:
                    pid, _k, node, topo = ents[0]
                    pick = mm(topo.edge_point(node))
                    ref = {"edge": pick}
                    if pid in self.body:
                        ref["body"] = self.body[pid]
                    key = (ref.get("body"), tuple(pick))
                    if key not in projected:
                        # two of Shapr3D's curves can stand for one edge: SolidCraft projects it once
                        projected.add(key)
                        steps.append(step("sketch.project", {"refs": [ref]}, optional=True,
                                          note=f"projected edge (curve {cid})"))
            if ref is None and d.get("type") == 0:
                # a datum axis: SolidCraft's own sketch axis when it lies on one
                a = sc_pt(d["start"]["x"], d["start"]["y"])
                b = sc_pt(d["end"]["x"], d["end"]["y"])
                if abs(a[0]) < 1e-6 and abs(b[0]) < 1e-6:
                    ref = "y"
                elif abs(a[1]) < 1e-6 and abs(b[1]) < 1e-6:
                    ref = "x"
            if ref is not None:
                curve_ref[cid] = ref
                if d.get("type") == 0:
                    a = sc_pt(d["start"]["x"], d["start"]["y"])
                    b = sc_pt(d["end"]["x"], d["end"]["y"])
                    line_dir[cid] = (b[0] - a[0], b[1] - a[1])
                pos[d.get("start", {}).get("id")] = (d.get("start", {}).get("x"), d.get("start", {}).get("y"))

        # drawn curves
        spline_n = 0
        for cid, (d, managed) in sorted(sk["curves"].items()):
            if managed is not None:
                continue
            constr = cid in sk["construction"]
            ty = d.get("type")
            if ty == 4 and d.get("controlPointPositions"):
                d, ty = fit_spline_as_bspline(d), 3
            if ty == 0:
                s, e = d["start"], d["end"]
                a = pt_arg(s["id"], s["x"], s["y"])
                b = pt_arg(e["id"], e["x"], e["y"])
                if a == b:
                    continue
                lid = f"L{cid}"
                steps.append(step("sketch.line", {"points": [a, b], "ids": [lid], "connect": False,
                                                  "construction": constr}))
                curve_ref[cid] = lid
                if isinstance(a, str):
                    claim(e["id"], f"{lid}.end")
                else:
                    claim(s["id"], f"{lid}.start")
                    claim(e["id"], f"{lid}.end")
                pa, pb = sc_pt(s["x"], s["y"]), sc_pt(e["x"], e["y"])
                line_dir[cid] = (pb[0] - pa[0], pb[1] - pa[1])
            elif ty == 3:
                cps = d.get("controlPoints", [])
                deg = d.get("degree", 3)
                knots = [k for k, m_ in zip(d.get("knots", []), d.get("multiplicities", [])) for _ in range(m_)]
                params = {"points": [sc_pt(p["x"], p["y"]) for p in cps], "degree": deg,
                          "construction": constr}
                if d.get("periodic"):
                    params = {"points": params["points"], "degree": deg, "periodic": True,
                              "construction": constr}
                    command = "sketch.spline.control_point"
                else:
                    if len(knots) != len(cps) + deg + 1:
                        lo, hi = 0.0, 1.0
                        inner = len(cps) - deg - 1
                        knots = [lo] * (deg + 1) + [(k + 1) / (inner + 1) for k in range(inner)] + [hi] * (deg + 1)
                    params["knots"] = knots
                    if d.get("weights"):
                        params["weights"] = d["weights"]
                    command = "sketch.spline.control_knots"
                steps.append(step(command, params))
                spline_n += 1
                sid_ = f"s{spline_n}"
                curve_ref[cid] = sid_
                if cps and not d.get("periodic"):
                    for p, end in ((cps[0], "start"), (cps[-1], "end")):
                        g = find(p["id"])
                        pos[p["id"]] = (p["x"], p["y"])
                        if g in rep:
                            steps.append(step("sketch.constraint.coincident", {"a": f"{sid_}.{end}", "b": rep[g]},
                                              optional=True, note="spline end coincidence"))
                        else:
                            rep[g] = f"{sid_}.{end}"
            elif "center" in d and "radius" in d and "start" not in d:
                c = d["center"]
                cid_ = f"C{cid}"
                steps.append(step("sketch.circle.center", {"center": pt_arg(c["id"], c["x"], c["y"]),
                                                           "radius": clean(d["radius"] * M2MM),
                                                           "id": cid_, "connect": False, "construction": constr}))
                curve_ref[cid] = cid_
                claim(c["id"], f"{cid_}.center")
            elif "center" in d and "start" in d and "end" in d:
                c, s, e = d["center"], d["start"], d["end"]
                aid = f"A{cid}"
                steps.append(step("sketch.arc.center_point", {
                    "center": pt_arg(c["id"], c["x"], c["y"]), "start": pt_arg(s["id"], s["x"], s["y"]),
                    "end": sc_pt(e["x"], e["y"]), "clockwise": bool(d.get("isClockwise", False)),
                    "id": aid, "connect": False, "construction": constr}))
                curve_ref[cid] = aid
                claim(c["id"], f"{aid}.center")
                claim(s["id"], f"{aid}.start")
                claim(e["id"], f"{aid}.end")
            elif ty == 5 and "center" in d and "direction" in d:
                # a whole ellipse: its major axis runs along `direction`
                c, u = d["center"], d["direction"]
                r = d["majorRadius"]
                steps.append(step("sketch.ellipse", {
                    "center": pt_arg(c["id"], c["x"], c["y"]),
                    "major": sc_pt(c["x"] + u["x"] * r, c["y"] + u["y"] * r),
                    "minor_radius": clean(d["minorRadius"] * M2MM), "axes": False, "construction": constr}))
            else:
                warn(f"{sk['name']}: curve {cid} of type {ty} is not converted yet")

        # standalone user points
        for pid, (d, typ) in sorted(sk["points"].items()):
            if typ == 1 or find(pid) in rep:
                continue
            scid = f"P{pid}"
            steps.append(step("sketch.point", {"point": sc_pt(d.get("x", 0.0), d.get("y", 0.0)), "id": scid,
                                               "connect": False}, optional=True))
            claim(pid, scid)
            pos[pid] = (d.get("x", 0.0), d.get("y", 0.0))

        def P(pid):
            return rep.get(find(pid))

        # rectangles keep their right angles
        for sym in sk["symbols"]:
            if sym.get("type") != 0:
                continue
            lines = [c for c in sym.get("lines", []) if c in line_dir and isinstance(curve_ref.get(c), str)]
            first = None
            for c in lines:
                dx, dy = line_dir[c]
                L = math.hypot(dx, dy) or 1
                if abs(dy) / L < 1e-9:
                    steps.append(step("sketch.constraint.horizontal", {"line": curve_ref[c]}, optional=True,
                                      note="rectangle side horizontal"))
                elif abs(dx) / L < 1e-9:
                    steps.append(step("sketch.constraint.vertical", {"line": curve_ref[c]}, optional=True,
                                      note="rectangle side vertical"))
                elif first is None:
                    first = c
                else:
                    fx, fy = line_dir[first]
                    cosang = (fx * dx + fy * dy) / ((math.hypot(fx, fy) or 1) * L)
                    cmd = "sketch.constraint.parallel" if abs(abs(cosang) - 1) < 1e-6 else "sketch.constraint.perpendicular"
                    steps.append(step(cmd, {"a": curve_ref[first], "b": curve_ref[c]}, optional=True,
                                      note="rectangle side"))
            # a centre rectangle (subtype 0) stays centred on its centre point
            ctr = sym.get("center")
            if sym.get("subtype") == 0 and ctr and len(lines) == 4:
                corners = {}
                for c in lines:
                    d = sk["curves"][c][0]
                    for end in (d["start"], d["end"]):
                        r = P(end["id"])
                        if r:
                            corners[r] = (end["x"], end["y"])
                best = None
                ids = list(corners)
                for i in range(len(ids)):
                    for k in range(i + 1, len(ids)):
                        a, b = corners[ids[i]], corners[ids[k]]
                        dd = math.hypot(a[0] - b[0], a[1] - b[1])
                        if best is None or dd > best[0]:
                            best = (dd, ids[i], ids[k])
                if best:
                    cxy = sc_pt(ctr["x"], ctr["y"])
                    if abs(cxy[0]) < 1e-6 and abs(cxy[1]) < 1e-6:
                        cref = "origin"
                    else:
                        cref = f"Q{ctr.get('id', len(steps))}"
                        steps.append(step("sketch.point", {"point": cxy, "id": cref, "connect": False},
                                          optional=True, note="rectangle centre"))
                    steps.append(step("sketch.constraint.symmetry", {"a": best[1], "b": best[2], "point": cref},
                                      optional=True, note="centre rectangle symmetry"))

        # constraints and dimensions
        offset_n = 0
        for con in sk["constraints"]:
            ty = con.get("type")
            if ty == 3:
                a, b = P(con.get("point1")), P(con.get("point2"))
                if not a or not b:
                    continue
                pa = pos.get(con["point1"])
                pb = pos.get(con["point2"])
                dist = con.get("distance", 0.0)
                kind = "distance"
                if pa and pb and con.get("distanceType") != 2:
                    du, dv = abs(pb[0] - pa[0]), abs(pb[1] - pa[1])
                    axis = sk["U"] if abs(du - dist) < 1e-9 else sk["V"] if abs(dv - dist) < 1e-9 else None
                    if axis is not None:
                        kind = "horizontal" if abs(dot(axis, sc_x)) > 1 - 1e-9 else (
                            "vertical" if abs(dot(axis, sc_y)) > 1 - 1e-9 else "distance")
                steps.append(step("sketch.dimension", {"entities": [a, b], "type": kind,
                                                       "value": clean(dist * M2MM), "if_redundant": "driven"},
                                  optional=True, note=f"dimension {clean(dist * M2MM)} mm"))
            elif ty == 5:
                a, b = P(con.get("point")), curve_ref.get(con.get("curve"))
                if a and b:
                    steps.append(step("sketch.constraint.coincident", {"a": a, "b": b}, optional=True,
                                      note="point on curve"))
            elif ty == 7:
                a, b = curve_ref.get(con.get("line1")), curve_ref.get(con.get("line2"))
                if a and b:
                    steps.append(step("sketch.constraint.perpendicular", {"a": a, "b": b}, optional=True,
                                      note="perpendicular"))
            elif ty == 30:
                dist = abs(con.get("offsetDistance", 0.0)) * M2MM
                offset_n += 1
                pname = re.sub(r"\W+", "_", f"{sk['name']}_offset{offset_n}").strip("_")
                first = True
                for pair in con.get("offsetPairing", []):
                    a, b = curve_ref.get(pair.get("parent")), curve_ref.get(pair.get("offset"))
                    if not (isinstance(a, str) and isinstance(b, str) and a.startswith("L") and b.startswith("L")):
                        continue
                    steps.append(step("sketch.constraint.parallel", {"a": a, "b": b}, optional=True,
                                      note="offset curve parallel"))
                    value = f"{pname} = {clean(dist)} mm" if first else pname
                    steps.append(step("sketch.dimension", {"entities": [a, b], "type": "distance", "value": value,
                                                           "if_redundant": "driven"}, optional=True,
                                      note=f"offset {clean(dist)} mm"))
                    first = False
            else:
                warn(f"{sk['name']}: constraint type {ty} is not converted yet")
        locked = [P(p) for p in sk["locked"] if P(p) and P(p) != "origin"]
        if locked:
            steps.append(step("sketch.constraint.fix", {"entities": locked}, optional=True, note="locked points"))
        return steps

    # .. extrude
    def region_sketch(self, region):
        ty, j = self.R.names.get(region, (None, {}))
        for fin in j.get("fins", []) + [f for lp in j.get("finsOfInnerLoops", []) for f in
                                         (lp if isinstance(lp, list) else [lp])]:
            for oe in fin.get("originalEdgesWithSense", []):
                n = oe.get("originalEdgeOrCurve")
                t2, j2 = self.R.names.get(n, (None, {}))
                if t2 == 2:
                    for sk in self.sketches.values():
                        if j2.get("curveID") in sk["curves"]:
                            return sk
                if t2 == 21 and j2.get("sketchPlaneID") in self.sketches:
                    return self.sketches[j2["sketchPlaneID"]]
        return None

    def region_point(self, sk, region, t=None):
        """A world point inside a sketch region (name type 3), from its drawn curves."""
        polys = self.region_polys(sk, region, t)
        uv = interior_point_2d(polys) if polys else None
        return self.s2w(sk, uv[0], uv[1]) if uv else None

    def region_edges(self, region, t):
        """Body edges (pid, edge, topology) that help bound a sketch region: Shapr3D cuts a
        sketch's regions with the model's edges that lie in its plane."""
        _ty, j = self.R.names.get(region, (None, {}))
        out = []
        for fins in [j.get("fins", [])] + [lp if isinstance(lp, list) else [lp]
                                           for lp in j.get("finsOfInnerLoops", [])]:
            for fin in fins:
                for oe in fin.get("originalEdgesWithSense", []):
                    n = oe.get("originalEdgeOrCurve")
                    if self.R.names.get(n, (None,))[0] != 2:
                        out += [(pid, e, topo) for pid, _k, e, topo in self.R.entities(n, t, ("edge",))]
        return out

    def shadow_steps(self, sk, other_id, cid):
        """Steps drawing, in a sketch on `sk`'s plane, a line, arc or circle of the parallel sketch
        `other_id` as it falls along that sketch's normal."""
        other = self.sketches.get(other_id) or {}
        d = (other.get("curves", {}).get(cid) or [{}])[0]
        if abs(dot(other.get("N", (0, 0, 0)), sk["N"])) < 1 - 1e-6:
            return []
        p2 = lambda q: self.to_sc2(sk, self.s2w(other, q["x"], q["y"]))
        flip = dot(other["N"], sk["N"]) < 0
        if d.get("type") == 0:
            return [step("sketch.line", {"points": [p2(d["start"]), p2(d["end"])], "connect": False,
                                                "construction": False})]
        if "center" in d and "radius" in d and "start" not in d:
            return [step("sketch.circle.center", {"center": p2(d["center"]), "radius": clean(d["radius"] * M2MM),
                                                  "connect": False, "construction": False})]
        if "center" in d and "start" in d and "end" in d:
            return [step("sketch.arc.center_point", {
                "center": p2(d["center"]), "start": p2(d["start"]), "end": p2(d["end"]),
                "clockwise": bool(d.get("isClockwise", False)) != flip, "connect": False, "construction": False})]
        return []

    def region_sections(self, region, t):
        """What bounds a sketch region where the sketch plane cuts something (name type 17): a
        model face, cut by the plane (`intersect`), or another sketch's curve (`project`)."""
        _ty, j = self.R.names.get(region, (None, {}))
        out = []
        for fins in [j.get("fins", [])] + [lp if isinstance(lp, list) else [lp]
                                           for lp in j.get("finsOfInnerLoops", [])]:
            for fin in fins:
                for oe in fin.get("originalEdgesWithSense", []):
                    t2, j2 = self.R.names.get(oe.get("originalEdgeOrCurve"), (None, {}))
                    if t2 != 17:
                        continue
                    for n in j2.get("sourceTopologyNames", []):
                        t3, j3 = self.R.names.get(n, (None, {}))
                        if t3 == 2:
                            # a curve of another sketch, standing in for its extrusion along that
                            # sketch's normal: in a parallel sketch, its projection
                            other = self.sketch_of_curve(j3.get("curveID"))
                            ref = (other or {}).get("curve_ref", {}).get(j3.get("curveID"))
                            if other and other.get("done") and isinstance(ref, str) and ref not in ("x", "y"):
                                out.append(("project", {"sketch": other["sc_name"], "curve": ref}))
                            elif other:
                                # that sketch is not in SolidCraft (yet): draw the curve's shadow
                                out.append(("draw", (other["id"], j3["curveID"])))
                            continue
                        for pid, _k, node, topo in self.R.entities(n, t, ("face",)):
                            q = topo.face_point(node)
                            if q is None:
                                continue
                            ref = {"face": mm(q)}
                            if pid in self.body:
                                ref["body"] = self.body[pid]
                            out.append(("intersect", ref))
        return out

    def region_polys(self, sk, region, t=None):
        """A sketch region's loops as polygons in Shapr3D's sketch coordinates (outer first).
        Each piece of curve is sampled and trimmed where it meets the next, as a region often
        uses only part of a curve that others cross; splines follow their control polygons.
        A body edge in the loop is read from the model at time `t`."""
        _ty, j = self.R.names.get(region, (None, {}))
        loops = [j.get("fins", [])] + [lp if isinstance(lp, list) else [lp] for lp in j.get("finsOfInnerLoops", [])]
        polys = []
        for fins in loops:
            segs, free, missing = [], {}, 0
            for fin in fins:
                first = len(segs)
                for oe in fin.get("originalEdgesWithSense", []):
                    n = oe.get("originalEdgeOrCurve")
                    t2, j2 = self.R.names.get(n, (None, {}))
                    d = sk["curves"].get(j2.get("curveID"), (None,))[0] if t2 == 2 else None
                    pts = sketch_curve_points(d) if d else None
                    if not pts and t2 == 17:
                        # where the plane cuts a curve of a parallel sketch: its shadow
                        for n3 in j2.get("sourceTopologyNames", []):
                            t3, j3 = self.R.names.get(n3, (None, {}))
                            other = self.sketch_of_curve(j3.get("curveID")) if t3 == 2 else None
                            if other and abs(dot(other["N"], sk["N"])) > 1 - 1e-6:
                                d3 = other["curves"][j3["curveID"]][0]
                                pts = [(dot(sub(q, sk["C"]), sk["U"]), dot(sub(q, sk["C"]), sk["V"]))
                                       for q in (self.s2w(other, x, y) for x, y in sketch_curve_points(d3))]
                                if is_ring(pts) and dot(other["N"], sk["N"]) < 0:
                                    pts = pts[::-1]  # a section ring runs anticlockwise in this sketch
                                break
                    if not pts and t2 != 2 and t is not None:
                        # an edge: which one, and its direction, are settled below (a name
                        # can stand for several pieces of one curve, each a fin of the loop)
                        cands = []
                        for _pid, _k, e, topo in self.R.entities(n, t, ("edge",)):
                            fins_ = topo.edge_fins(e)
                            pl = topo.fin_polyline(fins_[0]) if fins_ else []
                            pts = [(dot(sub(q, sk["C"]), sk["U"]), dot(sub(q, sk["C"]), sk["V"])) for q in pl]
                            if pts:
                                cands.append(pts)
                        if cands:
                            free[len(segs)] = cands
                            segs.append(cands[0])
                            continue
                    if not pts and t2 == 2 and j2.get("curveID") not in sk["curves"]:
                        # a curve deleted when the sketch was edited later: the neighbours
                        # are joined straight across instead
                        missing += 1
                        continue
                    if not pts and len(fin.get("originalEdgesWithSense", [])) > 1:
                        # an edge lying along a curve of the same fin: the curve stands for it
                        continue
                    if not pts:
                        return None
                    segs.append(pts if oe.get("sense", True) else pts[::-1])
                if len(segs) - first > 1 and not any(first <= k for k in free):
                    # a fin's pieces are not listed in the order they run in
                    segs[first:] = chain_pieces(segs[first:])
            if missing and len(segs) < 2:
                return None
            used = set()

            def gap(a, b):
                return (a[0] - b[0]) ** 2 + (a[1] - b[1]) ** 2
            for i, cands in free.items():
                # the piece that meets the end of the one before it, run from there
                prev = segs[i - 1] if len(segs) > 1 else None
                if prev is None:
                    continue
                e = prev[-1]
                pts = min([c for c in cands if id(c) not in used] or cands,
                          key=lambda c: min(gap(c[0], e), gap(c[-1], e)))
                used.add(id(pts))
                segs[i] = pts[::-1] if gap(pts[-1], e) < gap(pts[0], e) else pts
            if len(segs) > 1:
                segs = trim_loop(segs)
            poly = [q for sg in segs for q in sg]
            if len(poly) >= 3:
                polys.append(poly)
        return polys

    def region_subprofiles(self, sk, regions, t=None, sketch=None):
        """SolidCraft profile indices that together make up the given Shapr3D regions, for a
        region that curves drawn later cut into pieces: each piece whose centroid lies inside."""
        if sketch is None:
            ok, res, _err = self.sc.probe([{"command": "sketch.inspect", "params": {"sketch": sk["sc_name"]}}])
            if not ok:
                return None
            sketch = res[0]
        profs = sketch.get("profiles") or []
        picked = []
        for region in regions:
            polys = [[self.to_sc2(sk, self.s2w(sk, x, y)) for x, y in poly]
                     for poly in self.region_polys(sk, region, t) or []]
            if not polys:
                return None
            got = [p["index"] for p in profs
                   if point_in_poly(p["centroid_sketch"], polys[0])
                   and not any(point_in_poly(p["centroid_sketch"], h) for h in polys[1:])]
            if os.environ.get("SHAPR3DTOSC_DEBUG"):
                warn(f"pieces of region {region}: outline {[[round(v, 2) for v in q] for q in polys[0][::6]]} "
                     f"profiles {[(p['index'], [round(v, 2) for v in p['centroid_sketch']], p['curves']) for p in profs]} -> {got}")
            if not got:
                return None
            picked += [i for i in got if i not in picked]
        return picked

    def region_profiles_by_curves(self, sk, regions):
        """SolidCraft profile indices for regions matched by the curves around them. A region
        that a body edge in the sketch plane helps bound names that edge instead of the curve
        under it: such a region takes the one profile whose curves include all it does name."""
        ok, res, _err = self.sc.probe([{"command": "sketch.inspect", "params": {"sketch": sk["sc_name"]}}])
        if not ok:
            return None
        profs = res[0].get("profiles") or []
        ref = sk.get("curve_ref", {})
        picked = []
        for region in regions:
            _ty, j = self.R.names.get(region, (None, {}))
            ids, edges = set(), False
            for fin in j.get("fins", []):
                for oe in fin.get("originalEdgesWithSense", []):
                    t2, j2 = self.R.names.get(oe.get("originalEdgeOrCurve"), (None, {}))
                    r = ref.get(j2.get("curveID")) if t2 == 2 else None
                    if isinstance(r, str) and r not in ("x", "y"):
                        ids.add(r)
                    else:
                        edges = True
            if not ids:
                return None
            fits = [pr for pr in profs if ids <= set(pr.get("curves") or [])
                    and (edges or set(pr.get("curves") or []) == ids)]
            fits.sort(key=lambda pr: len(pr.get("curves") or []))
            if not fits or (len(fits) > 1 and len(fits[0]["curves"]) == len(fits[1]["curves"])):
                return None
            if fits[0]["index"] not in picked:
                picked.append(fits[0]["index"])
        return picked

    def profile_region(self, n):
        """A profile name -> (sketch region name, world point of the piece or None). Name type 20
        is a piece of a region that other geometry cuts up, named by its bounding box's centre
        (world coordinates, m) on the sketch plane."""
        region = self.R.unwrap(n)
        ty, j = self.R.names.get(region, (None, {}))
        if ty == 20:
            c = (j.get("localCenters") or [{}])[0].get("centerOfBBox")
            centre = (c["x"], c["y"], c["z"]) if c else None
            return self.R.unwrap(j.get("weakName")), centre
        return region, None

    def region_loops(self, sk, region):
        """A sketch region (name type 3) as a SolidCraft curve selection: the curves of its outer
        loop and of each hole, each once. None when a curve has no SolidCraft id of its own."""
        _ty, j = self.R.names.get(region, (None, {}))
        loops = [j.get("fins", [])] + [lp if isinstance(lp, list) else [lp] for lp in j.get("finsOfInnerLoops", [])]
        ref = sk.get("curve_ref", {})
        out = []
        for i, fins in enumerate(loops):
            ids = []
            for fin in fins:
                for oe in fin.get("originalEdgesWithSense", []):
                    t2, j2 = self.R.names.get(oe.get("originalEdgeOrCurve"), (None, {}))
                    if t2 in (7, 10) and len(fins) > 1:
                        # a body edge lying in the sketch plane: the model was built from this
                        # sketch, so the edge runs along a curve the other fins already name
                        continue
                    r = ref.get(j2.get("curveID")) if t2 == 2 else None
                    if not isinstance(r, str) or r in ("x", "y"):
                        return None
                    if r not in ids:
                        ids.append(r)
            if not ids:
                return None
            out.append({"curves": ids, "outer": i == 0})
        return {"loops": out} if len(out) > 1 else {"curves": out[0]["curves"]}

    def op_Loft(self, f):
        p = f.params
        sections = []
        for n in tv_names(p[0]):
            region, centre = self.profile_region(n)
            if self.R.names.get(region, (None,))[0] != 3:
                ents = self.R.entities(n, f.t0, ("face",))
                if ents:
                    pid, _k, node, topo = ents[0]
                    sec = {"face": mm(topo.face_point(node))}
                    if pid in self.body:
                        sec["body"] = self.body[pid]
                    sections.append(sec)
                    continue
                self.note(f, "failed", f"section {n} is neither a sketch profile nor a face")
                return
            sk = self.region_sketch(region)
            if sk is None or not sk.get("done"):
                self.note(f, "failed", "a section's sketch was not converted")
                return
            sec = {"sketch": sk["sc_name"]}
            q = centre or self.region_point(sk, region, f.t0)
            if q is not None:
                sec["profiles"] = [{"point": self.to_sc2(sk, q)}]
            sections.append(sec)
        if len(sections) < 2:
            self.note(f, "failed", "fewer than two sections")
            return
        if tv_names(p[2]) if len(p) > 2 else []:
            warn(f"{f.name}: guide rails are not converted yet")
        if any(tv_int(p[k]) for k in (4, 6) if len(p) > k):
            warn(f"{f.name}: start/end tangency conditions are not converted yet")
        params = {"sections": sections, "name": f.name}
        new = [e[0] for c in f.calls for e in c.entries if e[2] is not None and e[0] not in self.body]
        if new:
            params["body_name"] = self.sc_body_name(new[0])
        res = self.commit(f, [step("solid.loft", params)] + self.measure_step())
        if res is not None:
            self.check(f, res[-1])

    def op_Extrude(self, f):
        p = f.params
        t = f.t0
        profiles = tv_names(p[0])
        dist = tv_qty(p[1])
        draft = tv_qty(p[2]) if len(p) > 2 else 0.0
        upto = tv_names(p[3]) if len(p) > 3 else []
        extent = tv_int(p[4]) if len(p) > 4 else 0
        if upto and extent != 1:
            # a face kept from when the extent was "up to"; the extent now says distance
            upto = []
        mode = tv_int(p[5]) if len(p) > 5 else 0
        targets = tv_names(p[6]) if len(p) > 6 else []
        sym = tv_bool(p[7]) if len(p) > 7 else False
        if not f.calls or not f.calls[0].entries:
            self.note(f, "failed", "no recorded result to read the profiles from")
            return
        c0 = f.calls[0]
        i0 = self.R.call_index.get(id(c0))
        tool_pid = next((e[0] for e in c0.entries if e[2] is not None), c0.entries[0][0])
        tool = self.R.topo_after(i0, tool_pid)
        params = {"name": f.name}
        sk = None
        picks = []
        loops = []
        regions = []
        face_pick = None
        for prof in profiles:
            region, centre = self.profile_region(prof)
            if self.R.names.get(region, (None,))[0] == 3:
                sk = sk or self.region_sketch(region)
                if sk is not None and sk.get("done"):
                    # a piece named by its centre is not the whole region the curves bound
                    loops.append(None if centre else self.region_loops(sk, region))
                    regions.append(region)
                if centre is not None and sk is not None and sk.get("done"):
                    picks.append({"point": self.to_sc2(sk, centre)})
                    continue
                caps = []
                for nm in self.R.prefix.get((f.nid, 1), []) + self.R.prefix.get((f.nid, 2), []):
                    if region in self.R.names[nm][1].get("sourceTopologyNames", []):
                        for i, pid, tag in self.R.origin.get(nm, []):
                            if i == i0 and pid == tool_pid and tool and tag in tool.faces:
                                caps.append(tool.faces[tag])
                if sk is None or not sk.get("done"):
                    continue
                best = None
                for cap in caps:
                    q = tool.face_point(cap)
                    if q is None:
                        continue
                    off = abs(dot(sub(q, sk["C"]), sk["N"]))
                    if best is None or off < best[0]:
                        best = (off, q)
                # one region: a point on its cap face is exact. Several: their caps may have merged
                # into one face, so a point from each region's own outline comes first
                q_cap = best[1] if best else None
                q_out = self.region_point(sk, region, t) if (len(profiles) > 1 or q_cap is None) else None
                for q in ((q_out, q_cap) if len(profiles) > 1 else (q_cap, q_out)):
                    cand = {"point": self.to_sc2(sk, q)} if q is not None else None
                    if cand is not None and cand not in picks:
                        picks.append(cand)
                        break
            else:
                ents = self.R.entities(prof, t, ("face",))
                if ents:
                    pid, _k, node, topo = ents[0]
                    face_pick = (mm(topo.face_point(node)), pid, topo.face_normal_at(node, topo.face_point(node)))
        if face_pick:
            params["face"] = face_pick[0]
            if face_pick[1] in self.body:
                params["face_body"] = self.body[face_pick[1]]
            sgn = 1.0
        elif sk is not None and sk.get("done"):
            params["sketch"] = sk["sc_name"]
            if picks:
                params["profiles"] = picks
                params["exact_regions"] = True
            _o, x, y = sk["frame"]
            sgn = 1.0 if dot(cross(x, y), sk["N"]) > 0 else -1.0
        else:
            self.note(f, "failed", "its sketch was not converted")
            return
        if not dist and not upto and sk is not None and tool is not None:
            # no stored distance (seen in newer files): read the depth off the recorded result
            ds = [dot(sub(q, sk["C"]), sk["N"]) for q in (topo_points(tool) or [])]
            if ds:
                dist = max(ds) if abs(max(ds)) >= abs(min(ds)) else min(ds)
                self.note(f, "note", f"no stored distance; used the {abs(dist) * M2MM:.3f} mm of Shapr3D's result")
        d = dist * sgn
        side2 = tv_int(p[9]) if len(p) > 9 else 0
        dist2 = tv_qty(p[13]) if len(p) > 13 else 0.0
        if side2 == 1 and not sym and not upto:
            # Two sides: the second the same distance (Shapr3D stores none of its own) or its own
            if abs(dist2) > 1e-12:
                params["distance"] = clean(abs(d) * M2MM)
                params["distance2"] = clean(abs(dist2) * M2MM)
                if d < 0:
                    params["direction"] = "negative"
            else:
                params["direction"] = "symmetric"
                params["distance"] = clean(2 * abs(dist) * M2MM)
        elif sym:
            params["direction"] = "symmetric"
            params["distance"] = clean(abs(dist) * M2MM)
        else:
            params["distance"] = clean(abs(d) * M2MM)
            if d < 0:
                params["direction"] = "negative"
        start_type = tv_int(p[10]) if len(p) > 10 else 0
        start = tv_qty(p[11]) if len(p) > 11 else 0.0
        if start_type == 1 and abs(start) > 1e-12:
            # Start: Offset, from the sketch plane along its normal
            params["start_offset"] = clean(start * sgn * M2MM)
        if upto:
            ents = self.R.entities(upto[0], t, ("face", "vertex"))
            if ents:
                pid, kind, node, topo = ents[0]
                params.pop("distance", None)
                params["to"] = mm(topo.face_point(node) if kind == "face" else topo.vpos(node))
                if kind == "face":
                    params["extend_to_face"] = True
        elif extent not in (0,):
            warn(f"{f.name}: extent type {extent} is not understood; using the distance")
        if draft:
            # Shapr3D's positive draft narrows the far end; SolidCraft's positive taper widens it
            params["taper"] = clean(-math.degrees(draft), 9)
        params["operation"] = {0: "new", 1: "join", 2: "intersect", 3: "cut"}.get(mode, "new")
        if mode == 0:
            new = self.new_pids(f) or [tool_pid]
            if len(new) > 1:
                params["body_names"] = [self.sc_body_name(pid) for pid in new]
            else:
                params["body_name"] = self.sc_body_name(new[0])
        else:
            tg = self.bodies_of(targets, t, f)
            if not tg and targets:
                # the names no longer lead anywhere: the bodies Shapr3D's record says it changed
                before = set(self.R.live_partitions(t))
                tg = list(dict.fromkeys(self.body[e[0]] for c in f.calls for e in c.entries
                                        if e[0] in before and e[0] in self.body and e[0] != tool_pid))
            if tg:
                params["targets"] = tg
            elif targets and mode == 3:
                # without its targets the cut would go through every body in its way
                self.note(f, "failed", "the bodies it cuts could not be found")
                return
        # Select the regions by the curves around them, as Shapr3D names them: that keeps a region
        # whole when curves drawn later cross it. Points on the result's cap faces are the
        # fallback, for regions bounded by projected edges or datum axes.
        variants = []
        if "sketch" in params and loops and all(loops):
            variants.append(dict(params, profiles=loops, exact_regions=None))
            for pieces in (self.region_profiles_by_curves(sk, regions),
                           self.region_subprofiles(sk, regions, t)):
                if pieces and dict(params, profiles=pieces, exact_regions=True) not in variants:
                    variants.append(dict(params, profiles=pieces, exact_regions=True))
        variants.append(params)
        if "to" in params and sk is not None and tool is not None:
            # SolidCraft may refuse the To face (or extending it): fall back to the depth
            # Shapr3D's result has, as a plain distance
            ds = [dot(sub(q, sk["C"]), sk["N"]) for q in (topo_points(tool) or [])]
            if ds:
                depth = (max(ds) if abs(max(ds)) >= abs(min(ds)) else min(ds)) * sgn * M2MM
                fixed = {k: x for k, x in params.items() if k not in ("to", "extend_to_face")}
                fixed["distance"] = clean(abs(depth), 9)
                if depth < 0:
                    fixed["direction"] = "negative"
                else:
                    fixed.pop("direction", None)
                variants += [dict(v, extend_to_face=None) for v in list(variants)] + [
                    dict(v, **{k: fixed[k] for k in ("distance",)}, to=None, extend_to_face=None,
                         direction=fixed.get("direction")) for v in list(variants)]
        variants = [([], v) for v in variants]
        edges = [e for r in regions for e in self.region_edges(r, t)]
        sections = []
        for r in regions:
            for sec in self.region_sections(r, t):
                if sec not in sections:
                    sections.append(sec)
        if (edges or sections) and "sketch" in params:
            # Shapr3D cut the regions with body edges lying in the sketch plane, which a
            # SolidCraft sketch does not: a sketch of its own for the profile, with the region's
            # curves and those edges projected into it
            pts = [self.region_point(sk, r, t) for r in regions]
            ids = []
            for r in regions:
                _ty, j = self.R.names.get(r, (None, {}))
                for fins in [j.get("fins", [])] + [lp if isinstance(lp, list) else [lp]
                                                   for lp in j.get("finsOfInnerLoops", [])]:
                    for fin in fins:
                        for oe in fin.get("originalEdgesWithSense", []):
                            t2, j2 = self.R.names.get(oe.get("originalEdgeOrCurve"), (None, {}))
                            cid = sk.get("curve_ref", {}).get(j2.get("curveID")) if t2 == 2 else None
                            if isinstance(cid, str) and cid not in ("x", "y") and cid not in ids:
                                ids.append(cid)
            refs = [{"sketch": sk["sc_name"], "curve": c} for c in ids]
            refs += [ref for how, ref in sections if how == "project" and ref not in refs]
            drawn = [d for how, ref in sections if how == "draw" for d in self.shadow_steps(sk, *ref)]
            sections = [ref for how, ref in sections if how == "intersect"]
            for pid, e, topo in edges:
                q = topo.edge_point(e)
                ref = {"edge": mm(q)} if q is not None else None
                if ref and pid in self.body:
                    ref["body"] = self.body[pid]
                if ref and ref not in refs:
                    refs.append(ref)
            # Shapr3D's own point in each piece, when it names the pieces by one
            own_picks = picks if len(picks) == len(regions) else None
            if (own_picks or all(pts)) and (refs or sections or drawn):
                o, x, y = sk["frame"]
                own = f"{f.name} profile"
                pre = [step("sketch.create", {"plane": {"origin": list(o), "x_dir": list(x), "y_dir": list(y)},
                                              "name": own, "project_edges": False})]
                if refs:
                    pre.append(step("sketch.project", {"refs": refs, "construction": False}))
                if sections:
                    pre.append(step("sketch.intersect", {"refs": sections, "construction": False}))
                pre += drawn
                pre.append(step("sketch.finish", {}))
                pv = dict(params, sketch=own, profiles=own_picks or [{"point": self.to_sc2(sk, q)} for q in pts],
                          exact_regions=True)
                variants.append((pre, pv))
        if os.environ.get("SHAPR3DTOSC_DEBUG"):
            warn(f"{f.name}: {len(profiles)} profiles, loops {[bool(lp) for lp in loops]}, "
                 f"picks {picks}, {len(edges)} edges, sections {sections}")
        first_err, good, mark = None, None, self.sc.mark()
        for n_v, (pre, v) in enumerate(variants):
            v = {k: x for k, x in v.items() if x is not None}
            ok, res, err, _dropped = self.sc.commit(pre + [step("solid.extrude", v)] + self.measure_step())
            if os.environ.get("SHAPR3DTOSC_DEBUG"):
                warn(f"{f.name}: variant {json.dumps(v.get('profiles'))[:600]}"
                     f"{' after ' + json.dumps([x['params'] for x in pre])[:1500] if pre else ''} -> "
                     f"{'ok' if ok else (err or {}).get('error')}")
            if not ok and "pick the same profile" in str((err or {}).get("error")) and \
                    isinstance(v.get("profiles"), list):
                # regions Shapr3D cut in pieces that SolidCraft keeps whole: one pick each
                kept = []
                for pk in v["profiles"]:
                    ok2, _r, e2 = self.sc.probe([{"command": x["command"], "params": x["params"]} for x in pre] +
                                                [{"command": "solid.extrude", "params": dict(v, profiles=kept + [pk])}])
                    if ok2 or "pick the same profile" not in str((e2 or {}).get("error")):
                        kept.append(pk)
                if kept and len(kept) < len(v["profiles"]):
                    v = dict(v, profiles=kept)
                    ok, res, err, _dropped = self.sc.commit(pre + [step("solid.extrude", v)] + self.measure_step())
            if ok:
                if n_v == len(variants) - 1 or not self.problems(f, res[-1], []):
                    if good is None or not self.problems(f, res[-1], []):
                        good = (pre, v, res)
                        break
                # it differs from Shapr3D's: keep it unless a later way matches
                good = good or (pre, v, None)
                self.sc.reset(mark)
                continue
            first_err = first_err or err
        if good is not None:
            pre, v, res = good
            if res is None:
                self.sc.reset(mark)
                ok, res, err, _dropped = self.sc.commit(pre + [step("solid.extrude", v)] + self.measure_step())
                if not ok:
                    self.note(f, "failed", (err or {}).get("error", "?"))
                    return
            if "to" in params and "to" not in v:
                self.note(f, "note", "made with a fixed distance: SolidCraft refused its To face "
                                     f"({(first_err or {}).get('error', '?')})")
            self.check(f, res[-1])
            return
        self.note(f, "failed", (first_err or {}).get("error", "?"))

    # .. edge features
    def blended_edges(self, f, size):
        """The edges a fillet or chamfer rounded off, read from its result: edges that are gone
        afterwards, ran between two faces that both border one of the new faces, and lie
        within `size` (m) of that new face's extent."""
        by_body = collections.OrderedDict()
        kept = {}

        def trimmed(pts, verts):
            # an edge the blend only shortened keeps the vertex at its far end; one it rounded
            # off loses both (a closed edge has none to keep)
            ends = [pts[0], pts[-1]] if len(pts) >= 2 and length(sub(pts[0], pts[-1])) > 1e-9 else []
            return any(length(sub(q, v)) < 1e-8 for q in ends for v in verts)

        for c in f.calls:
            for pid, b, a, tags, _names, mapping in c.entries:
                if a is None or b is None or not tags:
                    continue
                kept.pop(pid, None)
                before, after = self.parts[pid].at(b), self.parts[pid].at(a)
                back = {}
                for ent in mapping or []:
                    if isinstance(ent, list) and len(ent) > 1 and ent[1]:
                        back[ent[0]] = set(ent[1])
                for tg in tags:
                    face = after.faces.get(tg)
                    if face is None:
                        continue
                    near = set()
                    box = []
                    for e in after.face_edges(face):
                        for g in after.edge_faces(e):
                            near |= back.get(g["node_id"], {g["node_id"]})
                        fins = after.edge_fins(e)
                        box += (after.fin_polyline(fins[0]) if fins else []) or []
                    if not box:
                        continue
                    lo = [min(q[i] for q in box) - size * 1.01 - 1e-7 for i in range(3)]
                    hi = [max(q[i] for q in box) + size * 1.01 + 1e-7 for i in range(3)]
                    if pid not in kept:
                        kept[pid] = [q for q in (after.vpos(v) for v in after.vertices.values()) if q]
                    for eid, e in before.edges.items():
                        if eid in after.edges:
                            continue
                        fs = {g["node_id"] for g in before.edge_faces(e)}
                        fins = before.edge_fins(e)
                        pts = (before.fin_polyline(fins[0]) if fins else []) or []
                        inside = pts and all(lo[i] <= q[i] <= hi[i] for q in pts for i in range(3))
                        if len(fs) == 2 and fs <= near and inside and not trimmed(pts, kept[pid]):
                            q = before.edge_point(e)
                            if q is not None and mm(q) not in by_body.get(pid, []):
                                by_body.setdefault(pid, []).append(mm(q))
        return by_body

    def edge_picks(self, f, names, t, size=0.0):
        by_body = collections.OrderedDict()
        missing = [n for n in names if not self.R.entities(n, t, ("edge", "face"))]
        if missing:
            derived = self.blended_edges(f, size)
            if derived:
                self.note(f, "note", f"{len(missing)} edge reference(s) did not resolve; "
                                     "took the edges from Shapr3D's result instead")
                return derived
        for n in names:
            ents = self.R.entities(n, t, ("edge", "face"))
            if not ents:
                self.note(f, "warning", f"edge reference {n} did not resolve")
            for pid, kind, node, topo in ents:
                # a selected face stands for every edge around it
                edges = topo.face_edges(node) if kind == "face" else [node]
                for e in edges:
                    p = topo.edge_point(e)
                    if p is not None and mm(p) not in by_body.get(pid, []):
                        by_body.setdefault(pid, []).append(mm(p))
                        self.edge_src[tuple(mm(p))] = (topo, e)
        return by_body

    def commit_blend(self, steps):
        """Commit blend steps (with a measure); a pick SolidCraft finds where edges meet (it
        splits the edge there, Shapr3D does not) is moved a third of the way along Shapr3D's edge
        and tried again. Returns the steps used and sc.commit's (ok, results, error, dropped)."""
        out = self.sc.commit(steps + self.measure_step())
        for _ in range(4):
            m = None if out[0] else re.search(r"\[([-0-9.e]+), ([-0-9.e]+), ([-0-9.e]+)\] is where \d+ edges meet",
                                              str((out[2] or {}).get("error", "")))
            if not m:
                break
            q = [float(x) for x in m.groups()]
            src = next((v for k, v in self.edge_src.items() if max(abs(a - b) for a, b in zip(k, q)) < 1e-5), None)
            p = src and src[0].edge_point(src[1], 1 / 3)
            if not p:
                break
            moved = False
            alt = []
            for st in steps:
                es = [list(mm(p)) if isinstance(e, (list, tuple)) and len(e) == 3
                      and max(abs(a - b) for a, b in zip(e, q)) < 1e-5 else e for e in st["params"].get("edges", [])]
                moved |= es != st["params"].get("edges", [])
                alt.append(dict(st, params=dict(st["params"], edges=es)) if "edges" in st["params"] else st)
            if not moved:
                break
            steps = alt
            out = self.sc.commit(steps + self.measure_step())
        return steps, out

    def op_Fillet(self, f):
        p = f.params
        radius = tv_qty(p[3])
        steps = []
        for pid, picks in self.edge_picks(f, tv_names(p[0]), f.t0, abs(radius)).items():
            params = {"edges": picks, "radius": clean(radius * M2MM), "name": f.name}
            if pid in self.body:
                params["body"] = self.body[pid]
            steps.append(step("solid.fillet", params))
        if not steps:
            self.note(f, "failed", "none of its edges could be found")
            return
        steps, (ok, res, err, dropped) = self.commit_blend(steps)
        if not ok and "tangent_chain: false" in str((err or {}).get("error")):
            # SolidCraft followed the edges' tangent chain further than Shapr3D did
            alt = [dict(s, params=dict(s["params"], tangent_chain=False)) for s in steps]
            ok2, res2, err2, dropped2 = self.sc.commit(alt + self.measure_step())
            if ok2:
                ok, res, err, dropped, steps = ok2, res2, err2, dropped2, alt
            else:
                steps = alt
        fitted = None
        if not ok and self.blend_refused(err):
            fitted = self.fitted_blend(f, steps, "radius", err)
            if fitted is not None:
                m0 = self.sc.mark()
                steps = fitted[0]
                ok, res, err, dropped = self.sc.commit(steps + self.measure_step())
                if ok:
                    self.fitted_last = (f, m0, self.sc.mark(), steps[:fitted[1]])
        for s, e in dropped:
            if not benign_drop(e):
                self.note(f, "dropped", f"{s.get('note') or s['command']}: {e}")
        if not ok:
            self.note(f, "failed", (err or {}).get("error", "?"))
            return
        self.check(f, res[-1])

    # A fillet SolidCraft can't fit at Shapr3D's size is made a little smaller rather than
    # left out: a missing blend changes the body's faces, which every later pick relies on;
    # a slightly smaller one keeps them. Only a small cut is taken: a bigger one moves the
    # faces later features pick by their place in Shapr3D's model too far.
    BLEND_SHRINK = 0.05

    @staticmethod
    def blend_refused(err):
        e = str((err or {}).get("error", ""))
        return "blend failed" in e or "larger than the faces" in e

    def fitted_blend(self, f, steps, key, err):
        """(steps, n): the steps with every blend made the largest size (down to half of Shapr3D's)
        that SolidCraft builds, each refused edge sized on its own, the first n those left at full
        size; None when one fails even at half."""
        def run(st):
            return self.sc.probe([{"command": x["command"], "params": x["params"]} for x in st])
        # the edges that fit at full size stay at it; only the others are made smaller
        full, rest = [], []
        for s in steps:
            edges = s["params"].get("edges") or []
            good = []
            for e in edges:
                if len(edges) > 1 and run(full + [dict(s, params=dict(s["params"], edges=good + [e]))])[0]:
                    good.append(e)
            if good:
                full.append(dict(s, params=dict(s["params"], edges=good)))
            bad = [e for e in edges if e not in good]
            for i, e in enumerate(bad):
                name = s["params"].get("name", f.name)
                rest.append(dict(s, params=dict(s["params"], edges=[e],
                                                name=f"{name} (fitted{'' if i == 0 else f' {i + 1}'})"
                                                if good or i else name)))
        out = list(full)
        for s in rest:
            want = s["params"][key]

            def sized(k):
                return dict(s, params=dict(s["params"], **{key: clean(want * k, 6)}))

            def works(k):
                return run(out + [sized(k)])[0]
            lo, hi = 1 - self.BLEND_SHRINK, 1.0
            if not works(lo):
                # SolidCraft may say how large it can make it: closer to Shapr3D's than no blend
                msg = str((run(out + [s])[2] or {}).get("error", ""))
                m = re.search(r"builds at a radius of ([0-9.]+) mm", msg)
                k = float(m.group(1)) * 0.999 / want if m and want else None
                if k is not None and 0.5 <= k < lo and works(k):
                    lo = hi = k
                elif works(0.5):  # no size offered: search down to half of Shapr3D's
                    lo, hi = 0.5, lo
                else:
                    return None
            for _ in range(6 if hi > lo else 0):
                mid = (lo + hi) / 2
                lo, hi = (mid, hi) if works(mid) else (lo, mid)
            out.append(sized(lo))
        sizes = ", ".join(f"{x['params'][key]} mm" for x in out[len(full):])
        self.note(f, "note", f"made at {sizes}, the largest SolidCraft fits: {(err or {}).get('error', '?')[:160]}")
        return out, len(full)

    def without_fitted(self, f, variants):
        """When none of `variants` builds right after a blend was made smaller than Shapr3D's, the
        sliver of face that smaller blend leaves can be what they trip on (a shell cannot offset
        it): the smaller blends are taken out again and the first variant that then builds is
        committed. True when one was; otherwise the model is as it was."""
        last = self.fitted_last
        if not last or last[2] != self.sc.mark():
            return False

        def builds(st):
            return self.sc.probe([{"command": x["command"], "params": x["params"]} for x in st])[0]
        if any(builds(v) for v in variants):
            return False
        g, m0, m1, full = last
        tail = self.sc.script[m0[1]:]
        self.sc.reset(m0)
        if not full or self.sc.commit(full)[0]:
            for v in variants:
                if builds(v):
                    res = self.commit(f, v + self.measure_step())
                    if res is not None:
                        self.check(f, res[-1])
                        made = [i for i, r in enumerate(self.report) if r[0] == g.name and r[2].startswith("made at ")]
                        if made:
                            del self.report[made[-1]]
                        self.note(g, "note", f"made without the edges SolidCraft only fits smaller: "
                                             f"with them {f.name} fails")
                        self.fitted_last = None
                        return True
        self.sc.reset(m0)
        self.sc.script += tail
        self.sc.ck = m1[0]
        return False

    def op_Chamfer(self, f):
        p = f.params
        d1 = tv_qty(p[3])
        second = tv(p[4]) if len(p) > 4 else (0, None)
        steps = []
        size = max(abs(d1), abs(tv(p[4])[1][1]) if len(p) > 4 and tv(p[4])[0] == 12 and tv(p[4])[1][0][0] == 1 else 0)
        for pid, picks in self.edge_picks(f, tv_names(p[0]), f.t0, size).items():
            params = {"edges": picks, "distance": clean(d1 * M2MM), "name": f.name}
            if second[0] == 12:
                dim, val = second[1][0][0], second[1][1]
                if dim == 2:
                    params["angle"] = clean(math.degrees(val), 9)
                else:
                    params["distance2"] = clean(val * M2MM)
                # which face is "first": Shapr3D names it, SolidCraft takes the most upward one
                f1 = self.R.entities(tv_name(p[1]), f.t0, ("face",)) if tv_name(p[1]) else []
                f2 = self.R.entities(tv_name(p[2]), f.t0, ("face",)) if tv_name(p[2]) else []
                if f1 and f2:
                    n1 = f1[0][3].face_normal_at(f1[0][2], f1[0][3].face_point(f1[0][2])) or (0, 0, 0)
                    n2 = f2[0][3].face_normal_at(f2[0][2], f2[0][3].face_point(f2[0][2])) or (0, 0, 0)
                    if n2[2] > n1[2] + 1e-9:
                        params["flip"] = True
            if pid in self.body:
                params["body"] = self.body[pid]
            steps.append(step("solid.chamfer", params))
        if not steps:
            self.note(f, "failed", "none of its edges could be found")
            return
        steps, (ok, res, err, dropped) = self.commit_blend(steps)
        for s, e in dropped:
            if not benign_drop(e):
                self.note(f, "dropped", f"{s.get('note') or s['command']}: {e}")
        if not ok:
            self.note(f, "failed", (err or {}).get("error", "?"))
            return
        self.check(f, res[-1])

    # .. faces
    def op_OffsetFace(self, f):
        p = f.params
        t = f.t0
        dist = tv_qty(p[1])
        refs = tv_names(p[4]) if len(p) > 4 else []
        faces = []
        for n in tv_names(p[0]):
            faces += self.R.entities(n, t, ("face",))
        if not faces:
            self.note(f, "failed", "none of its faces could be found")
            return
        total = dist
        if refs:
            ref = self.R.entities(refs[0], t, ("face",))
            pid, _k, node, topo = faces[0]
            fp = topo.face_point(node)
            nrm = topo.face_normal_at(node, fp)
            if ref and nrm is not None:
                rp = ref[0][3].face_point(ref[0][2])
                total = dot(sub(rp, fp), nrm) + dist
            else:
                warn(f"{f.name}: offset to a reference face only works between flat faces")
        by_body = collections.OrderedDict()
        for pid, _k, node, topo in faces:
            by_body.setdefault(pid, []).append(mm(topo.face_point(node)))

        def offsets(by_body):
            steps = []
            for pid, picks in by_body.items():
                params = {"faces": picks, "distance": clean(total * M2MM), "name": f.name}
                if pid in self.body:
                    params["body"] = self.body[pid]
                steps.append(step("solid.offset_face", params))
            return steps
        ok, res, err, _dropped = self.sc.commit(offsets(by_body) + self.measure_step())
        if not ok:  # a pick near an edge can land on the face across it
            matched = self.rematched(None, faces)
            if matched and matched != by_body:
                by_body = matched
                ok, res, err, _dropped = self.sc.commit(offsets(by_body) + self.measure_step())
        if ok:
            self.check(f, res[-1])
            return
        # SolidCraft's offset keeps the topology; moving a face onto another (a floor pushed
        # through to the underside) needs the same change made as a face extrusion instead.
        # Only flat faces extrude: a curved face's pick that extrudes has hit a neighbour.
        if any(getattr(topo.surface(node), "name", None) != "PLANE" for _p, _k, node, topo in faces):
            self.note(f, "failed", err.get("error", "?"))
            return
        steps = []
        for pid, picks in by_body.items():
            for pick in picks:
                params = {"face": pick, "distance": clean(abs(total) * M2MM), "name": f.name,
                          "operation": "cut" if total < 0 else "join"}
                if total < 0:
                    params["direction"] = "negative"
                if pid in self.body:
                    params["face_body"] = self.body[pid]
                    params["targets"] = [self.body[pid]]
                steps.append(step("solid.extrude", params))
        ok2, res2, err2, _d = self.sc.commit(steps + self.measure_step())
        if ok2:
            self.note(f, "note", f"made as a face extrusion: SolidCraft's Offset Face refused it "
                                 f"({err.get('error', '?')})")
            self.check(f, res2[-1])
        else:
            self.note(f, "failed", f"{err.get('error', '?')}; as a face extrusion: {err2.get('error', '?')}")

    def op_Delete(self, f):
        t = f.t0
        bodies, faces = [], collections.OrderedDict()
        # only what Shapr3D's record says went: a name can fall back on a body the deletion
        # never touched (the half of a split SolidCraft could not make, say)
        removed = {e[0] for c in f.calls for e in c.entries if e[2] is None}
        for n in tv_names(f.params[0]):
            for pid, kind, node, topo in self.R.entities(n, t, ("body", "face")):
                if kind == "body" and pid in self.body and (pid in removed or not removed) \
                        and self.body[pid] not in bodies:
                    bodies.append(self.body[pid])
                elif kind == "face":
                    faces.setdefault(pid, []).append(mm(topo.face_point(node)))
        steps = []
        if bodies:
            steps.append(step("solid.remove", {"bodies": bodies, "name": f.name}))
        for pid, picks in faces.items():
            params = {"faces": picks, "heal": True, "name": f.name}
            if pid in self.body:
                params["body"] = self.body[pid]
            steps.append(step("face.delete", params))
        if not steps:
            self.note(f, "failed", "nothing to delete was found")
            return
        res = self.commit(f, steps + self.measure_step())
        if res is not None:
            self.check(f, res[-1])

    # .. moves
    def move(self, f, body_names, copy):
        t = f.t0
        matrix = None
        for c in f.calls:
            if c.matrix:
                matrix = c.matrix
        if matrix is None:
            self.note(f, "failed", "no recorded transform")
            return
        m = matrix
        rows = [[clean(m[0 * 4 + r], 12), clean(m[1 * 4 + r], 12), clean(m[2 * 4 + r], 12),
                 clean(m[3 * 4 + r] * M2MM, 9)] for r in range(3)]
        before = set(self.R.live_partitions(t))
        bodies, faces = [], []
        for n in body_names:
            for pid, kind, node, topo in self.R.entities(n, t, ("body", "face")):
                if pid not in self.body:
                    continue
                if kind == "body" and self.body[pid] not in bodies:
                    bodies.append(self.body[pid])
                elif kind == "face":
                    faces.append((pid, kind, node, topo))
        if not bodies and faces:
            return self.move_faces(f, faces, m)
        if not bodies and self.move_datums(f, body_names, m):
            return
        if not bodies:
            self.note(f, "failed", "none of its bodies could be found")
            return
        params = {"bodies": bodies, "matrix": rows, "name": f.name}
        if copy:
            params["copy"] = True
            new = [e[0] for c in f.calls for e in c.entries if e[0] not in before and e[2] is not None]
            if new:
                params["body_names"] = [self.sc_body_name(pid) for pid in new]
        res = self.commit(f, [step("solid.move", params)] + self.measure_step())
        if res is not None:
            self.check(f, res[-1])

    def move_datums(self, f, names, m):
        """Move construction planes: SolidCraft's can't be moved, so each becomes a fixed plane
        where the move puts it, which later references then use."""
        planes = []
        for n in names:
            for pid, *_ in self.R.entities(n, f.t0, ("body", "face", "edge")):
                if pid in self.datum and pid not in [q[0] for q in planes]:
                    spec = self.plane_spec(n, f.t0)
                    if spec is not None:
                        planes.append((pid, spec))
        if not planes:
            return False
        R = [[m[c * 4 + r] for c in range(3)] for r in range(3)]
        tr = (m[12], m[13], m[14])
        steps, moved = [], []
        for i, (pid, (_sc, p, nrm)) in enumerate(planes):
            p2 = tuple(sum(R[r][c] * p[c] for c in range(3)) + tr[r] for r in range(3))
            n2 = unit(tuple(sum(R[r][c] * nrm[c] for c in range(3)) for r in range(3)))
            moved.append((p2, n2))
            name = f.name if i == 0 else f"{f.name} ({i + 1})"
            steps.append(step("construct.plane.offset", {"base": {"origin": mm(p2), "normal": [clean(x, 12) for x in n2]},
                                                          "offset": 0, "name": name}))
        res = self.commit(f, steps)
        if res is not None:
            for i, (pid, _spec) in enumerate(planes):
                self.datum[pid] = f.name if i == 0 else f"{f.name} ({i + 1})"
                self.datum_pos[pid] = moved[i]
            self.note(f, "note", "a construction plane can't be moved in SolidCraft: a new one is placed where it went")
        return True

    def move_faces(self, f, faces, m):
        """Move (and turn) faces (pid, kind, node, topology) by the recorded rigid transform."""
        R = [[m[c * 4 + r] for c in range(3)] for r in range(3)]
        tr = [m[12] * M2MM, m[13] * M2MM, m[14] * M2MM]
        tr_ = R[0][0] + R[1][1] + R[2][2]
        ang = math.acos(max(-1.0, min(1.0, (tr_ - 1) / 2)))
        params = {"translate": [clean(x, 9) for x in tr]}
        if ang > 1e-9:
            ax = (R[2][1] - R[1][2], R[0][2] - R[2][0], R[1][0] - R[0][1])
            if length(ax) < 1e-9:          # a half turn: the axis from R + I
                cols = [(R[0][k] + (k == 0), R[1][k] + (k == 1), R[2][k] + (k == 2)) for k in range(3)]
                ax = max(cols, key=length)
            params.update(axis=[clean(x, 12) for x in unit(ax)], angle=clean(math.degrees(ang), 9),
                          origin=[0, 0, 0])

        def moves(by_pid):
            picks = [(self.body[pid], q) for pid, qs in by_pid.items() for q in qs]
            return [step("solid.transform_face", dict(params, face=q, body=b,
                                                      name=f.name if i == 0 else f"{f.name} ({i + 1})"))
                    for i, (b, q) in enumerate(picks)]
        by_pid = collections.OrderedDict()
        for pid, _k, node, topo in faces:
            by_pid.setdefault(pid, []).append(mm(topo.face_point(node)))
        variants = [moves(by_pid)]
        ok, _r, err = self.sc.probe([{"command": x["command"], "params": x["params"]} for x in variants[0]])
        matched = None if ok else self.rematched(err, faces)
        if matched:
            variants.append(moves(matched))
        self.try_variants(f, variants)

    def op_Transform(self, f):
        # newer files put the bodies in the second slot and leave the first empty
        names = tv_names(f.params[0]) + (tv_names(f.params[1]) if len(f.params) > 1 else [])
        self.move(f, names, tv_bool(f.params[5]) if len(f.params) > 5 else False)

    def op_Align(self, f):
        self.move(f, tv_names(f.params[0]), False)

    # .. checks
    # .. references shared by the features below
    def base_name(self, n):
        """Follow selection wrappers and anchors down to the name that says what it is."""
        for _ in range(20):
            ty, j = self.R.names.get(n, (None, {}))
            if ty == 19:
                n = j["wrappedName"]
            elif ty == 18:
                n = j["nameToAnchor"]
            else:
                return n, ty, j
        return n, None, {}

    def sketch_of_curve(self, cid):
        for sk in self.sketches.values():
            if cid in sk["curves"]:
                return sk
        return None

    def new_pids(self, f):
        """Partitions the feature brought into being, in the order its calls wrote them."""
        before = set(self.R.live_partitions(f.t0))
        out = []
        for c in f.calls:
            for e in c.entries:
                if e[2] is not None and e[0] not in before and e[0] not in out:
                    out.append(e[0])
        return out

    def live_after(self, f):
        t = max((self.R.call_index.get(id(c), f.t0) for c in f.calls), default=f.t0) + 1
        return set(self.R.live_partitions(t))

    def axis_spec(self, n, t, sketch_line=False):
        """A Shapr3D axis reference -> (SolidCraft axis, origin mm, unit direction). With
        sketch_line, a sketch line is named as itself (as solid.revolve takes it)."""
        b, ty, j = self.base_name(n)
        if ty == 16 and j.get("kind") in (0, 1, 2):
            d = [(1, 0, 0), (0, 1, 0), (0, 0, 1)][j["kind"]]
            return "XYZ"[j["kind"]], (0.0, 0.0, 0.0), d
        if ty == 2:
            sk = self.sketch_of_curve(j.get("curveID"))
            d = sk and sk["curves"].get(j["curveID"], (None,))[0]
            if d and d.get("type") == 0:
                a = self.s2w(sk, d["start"]["x"], d["start"]["y"])
                e = self.s2w(sk, d["end"]["x"], d["end"]["y"])
                o, u = mm(a, 9), unit(sub(e, a))
                ref = sk.get("curve_ref", {}).get(j["curveID"])
                if sketch_line and isinstance(ref, str) and ref not in ("x", "y") and sk.get("done"):
                    # the line itself: exactly on the profile's own edge, where a rounded origin
                    # can sit just off it and a full turn fails
                    return {"sketch": sk["sc_name"], "curve": ref}, tuple(o), u
                return {"origin": o, "dir": [clean(x, 12) for x in u]}, tuple(o), u
            return None
        for pid, kind, node, topo in self.R.entities(n, t, ("edge", "face")):
            if kind == "edge":
                c = topo.n.get(node.get("curve"))
                if c is None:
                    continue
                if c.name == "LINE":
                    u = unit(c["direction"])
                    return {"edge": mm(topo.edge_point(node))}, tuple(mm(c["pvec"])), u
                if c.name in ("CIRCLE", "ELLIPSE"):
                    u = unit(c["normal"])
                    o = mm(c["centre"], 9)
                    return {"origin": o, "dir": [clean(x, 12) for x in u]}, tuple(o), u
            else:
                srf = topo.surface(node)
                if srf is not None and srf.name in ("CYLINDER", "CONE"):
                    u = unit(srf["axis"])
                    o = mm(srf["pvec"], 9)
                    return {"origin": o, "dir": [clean(x, 12) for x in u]}, tuple(o), u
                if srf is not None and srf.name == "PLANE":
                    u = unit(srf["normal"])
                    o = mm(topo.face_point(node))
                    return {"origin": o, "dir": [clean(x, 12) for x in u]}, tuple(o), u
        return None

    def axis_struct(self, st, t):
        """An axis given as a frame struct (Transform/pattern parameters)."""
        d = tv_struct(st) if st and st[0] == 4 else {}
        for k in ("edge", "face"):
            if k in d:
                return self.axis_spec(tv_name(d[k]), t)
        if "coordinates" in d:
            u = unit(tuple(tv(d["coordinates"])[1]))
            return {"origin": [0, 0, 0], "dir": list(u)}, (0.0, 0.0, 0.0), u
        return None

    def plane_spec(self, n, t):
        """A Shapr3D plane reference -> (SolidCraft plane, origin m, unit normal)."""
        b, ty, j = self.base_name(n)
        if ty == 16 and j.get("kind") in (3, 4, 5):
            k = j["kind"] - 3
            return ["XY", "XZ", "YZ"][k], (0.0, 0.0, 0.0), [(0, 0, 1), (0, 1, 0), (1, 0, 0)][k]
        for pid, kind, node, topo in self.R.entities(n, t, ("face",)):
            srf = topo.surface(node)
            if srf is None or srf.name != "PLANE":
                continue
            p = topo.face_point(node)
            nrm = topo.face_normal_at(node, p)
            if pid in self.datum:
                p, nrm = self.datum_pos.get(pid, (p, nrm))
                return self.datum[pid], p, nrm
            if pid in self.body:
                return {"face": mm(p)}, p, nrm
            return {"origin": mm(p), "normal": [clean(x, 12) for x in nrm]}, p, nrm
        return None

    def profile_variants(self, names, t):
        """Ways to name a feature's profiles in SolidCraft, best first: curve loops, the pieces
        of each region, a point inside each region; or a planar face."""
        regions, faces, sk, centres = [], [], None, {}
        for n in names:
            region, centre = self.profile_region(n)
            if self.R.names.get(region, (None,))[0] == 3:
                sk = sk or self.region_sketch(region)
                regions.append(region)
                if centre is not None:
                    centres[len(regions) - 1] = centre
            else:
                faces += self.R.entities(n, t, ("face",))
        if faces and not regions:
            # a face split in two (by a Split Body) keeps one name for both halves: try each
            out = []
            for pid, _k, node, topo in faces:
                frag = {"face": mm(topo.face_point(node))}
                if pid in self.body:
                    frag["face_body"] = self.body[pid]
                if frag not in out:
                    out.append(frag)
            return out
        if sk is None or not sk.get("done"):
            return []
        out = []
        loops = [self.region_loops(sk, r) for r in regions]
        if loops and all(loops) and not centres:
            out.append({"sketch": sk["sc_name"], "profiles": loops})
            pieces = self.region_subprofiles(sk, regions, t)
            if pieces:
                out.append({"sketch": sk["sc_name"], "profiles": pieces, "exact_regions": True})
        pts = [centres.get(i) or self.region_point(sk, r, t) for i, r in enumerate(regions)]
        if pts and all(q is not None for q in pts):
            out.append({"sketch": sk["sc_name"], "profiles": [{"point": self.to_sc2(sk, q)} for q in pts],
                        "exact_regions": True})
        return out

    def try_variants(self, f, variants):
        """Each variant is a list of steps. Commit the first whose result matches Shapr3D's,
        else the first SolidCraft accepts (noted as a mismatch), else report the first error."""
        if not variants:
            self.note(f, "failed", "nothing to build it from")
            return None
        if len(variants) > 1:
            first_ok = None
            for steps in variants:
                ok, res, _err = self.sc.probe([{"command": x["command"], "params": x["params"]}
                                                for x in steps + self.measure_step()])
                if os.environ.get("SHAPR3DTOSC_DEBUG"):
                    print(f"  {f.name} variant {json.dumps([x['params'] for x in steps])[:300]}: "
                          f"{'ok' if ok else (_err or {}).get('error', '')[:200]}", file=sys.stderr)
                if ok and not self.problems(f, res[-1], [], steps):
                    first_ok = steps
                    break
                if ok and first_ok is None:
                    first_ok = steps
            if first_ok is not None:
                variants = [first_ok]
        res = self.commit(f, variants[0] + self.measure_step())
        if res is not None:
            self.check(f, res[-1])
        return res

    def operation_params(self, f, mode, targets, new_pids):
        op = {0: "new", 1: "join", 2: "intersect", 3: "cut"}.get(mode, "new")
        out = {"operation": op}
        if op == "new" and len(new_pids) > 1:
            out["body_names"] = [self.sc_body_name(pid) for pid in new_pids]
        elif op == "new" and new_pids:
            out["body_name"] = self.sc_body_name(new_pids[0])
        elif op != "new":
            tg = self.bodies_of(targets, f.t0, f)
            if tg:
                out["targets"] = tg
        return out

    # .. revolve, sweep
    def op_Revolve(self, f):
        p = f.params
        t = f.t0
        angle = math.degrees(abs(tv_qty(p[2]))) if len(p) > 2 else 360.0
        ax = self.axis_spec(tv_name(p[1]), t, sketch_line=True)
        if ax is None:
            self.note(f, "failed", "its axis could not be found")
            return
        spec, o, u = ax
        mode = tv_int(p[4]) if len(p) > 4 else 0
        common = {"name": f.name}
        common.update(self.operation_params(f, mode, tv_names(p[5]) if len(p) > 5 else [], self.new_pids(f)))
        if angle < 360 - 1e-9:
            common["angle"] = clean(angle, 9)
        # SolidCraft turns the way the sketch's normal sweeps whichever way the axis points;
        # the other way round is the turn on the second side alone
        turns = [{}]
        if angle < 360 - 1e-9:
            turns.append({"angle": 0, "angle2": common["angle"]})
        variants = []
        for prof in self.profile_variants(tv_names(p[0]), t):
            for tr in turns:
                variants.append([step("solid.revolve", dict(common, axis=spec, **tr, **prof))])
        if not variants:
            self.note(f, "failed", "its profiles could not be found")
            return
        self.try_variants(f, variants)

    def op_Sweep(self, f):
        p = f.params
        t = f.t0
        params = {"name": f.name}
        path = tv_names(p[1]) if len(p) > 1 else []
        curves, psk, edges, ebody = [], None, [], None
        for n in path:
            b, ty, j = self.base_name(n)
            if ty == 2:
                sk = self.sketch_of_curve(j.get("curveID"))
                ref = sk and sk.get("curve_ref", {}).get(j["curveID"])
                if isinstance(ref, str) and ref not in ("x", "y") and sk.get("done"):
                    psk = psk or sk
                    curves.append(ref if sk is psk else {"sketch": sk["sc_name"], "curve": ref})
                    continue
            for pid, _k, node, topo in self.R.entities(n, t, ("edge",)):
                edges.append(mm(topo.edge_point(node)))
                ebody = ebody or self.body.get(pid)
        if curves:
            params["path_sketch"], params["path"] = psk["sc_name"], curves
        elif edges and ebody:
            params["path_body"], params["path_edges"] = ebody, edges
        else:
            self.note(f, "failed", "its path could not be found")
            return
        twist = math.degrees(tv_qty(p[4])) if len(p) > 4 else 0.0
        if abs(twist) > 1e-9:
            params["twist"] = clean(twist, 9)
        scale = tv_qty(p[5]) if len(p) > 5 else 1.0
        if abs(scale - 1) > 1e-9:
            params["scale"] = clean(scale, 9)
        mode = tv_int(p[3]) if len(p) > 3 else 0
        params.update(self.operation_params(f, mode, [], self.new_pids(f)))
        variants = [[step("solid.sweep", dict(params, **prof))] for prof in self.profile_variants(tv_names(p[0]), t)]
        if not variants:
            self.note(f, "failed", "its profile could not be found")
            return
        self.try_variants(f, variants)

    # .. booleans
    def boolean(self, f, operation):
        p = f.params
        t = f.t0
        tools = self.bodies_of(tv_names(p[1]), t, f)
        named = self.bodies_of(tv_names(p[0]), t, f)
        # the bodies the call keeps: a name of a split body's pieces leads to all of them
        kept = {e[0] for c in f.calls for e in c.entries if e[2] is not None}
        keeps = {self.body[pid] for pid in kept if pid in self.body}
        if len(named) > 1 and keeps & set(named):
            targets = [b for b in named if b in keeps]
            tools = [b for b in tools if b not in targets]
        else:
            targets = [b for b in named if b not in tools]
        if not targets and not tools and len(p) > 6:
            # newer files list every body in one slot: the target is the one the call keeps
            for n in tv_names(p[6]):
                for b in self.bodies_of([n], t, f):
                    pids = {pid for pid, *_ in self.R.entities(n, t, ("body", "face", "edge"))}
                    # a name may lead to several bodies (the halves of a split): the kept one is the target
                    (targets if pids & kept and not targets and (b in keeps or not keeps) else tools).append(b)
            tools = [b for b in dict.fromkeys(tools) if b not in targets]
        if not targets and len(tools) > 1:
            pick = next((b for b in tools if b in keeps), tools[0])
            targets, tools = [pick], [b for b in tools if b != pick]
        if not targets or not tools:
            self.note(f, "failed", "its bodies could not be found")
            return
        # Shapr3D may write a result to a new partition and drop the input's; SolidCraft keeps
        # the input's name, so the new partition takes it: the input's own name says which
        new = [pid for pid in self.new_pids(f) if pid not in self.body]
        t1 = max((self.R.call_index.get(id(c), t) for c in f.calls), default=t) + 1
        for n in tv_names(p[0]) + tv_names(p[1]) + (tv_names(p[6]) if len(p) > 6 else []):
            olds = [pid for pid, *_ in self.R.entities(n, t, ("body",)) if pid in self.body]
            news = [pid for pid, *_ in self.R.entities(n, t1, ("body",)) if pid in new]
            if len(olds) == 1 and len(news) == 1:
                self.body[news[0]] = self.body[olds[0]]
                self.carried.add(news[0])
                new.remove(news[0])
        alive = {self.body.get(pid) for pid in self.live_after(f)}
        gone = [b for b in targets if b not in alive]
        if new and len(new) == len(gone):
            for pid, b in zip(new, gone):
                self.body[pid] = b
        params = {"target": targets[0], "tools": tools, "operation": operation, "name": f.name}
        if all(b in alive for b in tools):
            params["keep_tools"] = True
        steps = [step("solid.combine", params)]
        for i, tg in enumerate(targets[1:], 2):
            steps.append(step("solid.combine", dict(params, target=tg, keep_tools=True, name=f"{f.name} ({i})")))
        self.try_variants(f, [steps])

    def op_Union(self, f):
        self.boolean(f, "join")

    def op_Subtract(self, f):
        self.boolean(f, "cut")

    def op_Intersect(self, f):
        self.boolean(f, "intersect")

    # .. copies: mirror, patterns
    def op_Mirror(self, f):
        p = f.params
        t = f.t0
        bodies = self.bodies_of(tv_names(p[0]), t, f)
        pl = self.plane_spec(tv_name(p[2]), t) if len(p) > 2 else None
        if not bodies or pl is None:
            self.note(f, "failed", "its bodies could not be found" if not bodies else "its plane could not be found")
            return
        new = self.new_pids(f)
        params = {"bodies": bodies, "plane": pl[0], "name": f.name}
        steps = [step("solid.mirror", params)]
        if new:
            params["body_names"] = [self.sc_body_name(pid) for pid in new]
        alive = {self.body.get(pid) for pid in self.live_after(f)}
        gone = [b for b in bodies if b not in alive]
        if gone and not new:
            # mirrored in place: the copies take the originals' names
            tmp = [f"{b} (mirrored)" for b in bodies]
            params["body_names"] = tmp
            steps.append(step("solid.remove", {"bodies": bodies, "name": f"{f.name} (originals)"}))
            steps += [step("body.rename", {"body": a, "name": b}) for a, b in zip(tmp, bodies)]
        self.try_variants(f, [steps])

    def op_CircularPattern(self, f):
        p = f.params
        t = f.t0
        bodies = self.bodies_of(tv_names(p[0]), t, f)
        ax = self.axis_struct(p[2], t) if len(p) > 2 else None
        if not bodies or ax is None:
            self.note(f, "failed", "its bodies could not be found" if not bodies else "its axis could not be found")
            return
        count = int(round(tv_qty(p[6]))) if len(p) > 6 else 2
        angle = math.degrees(abs(tv_qty(p[7]))) if len(p) > 7 else 360.0
        new = self.new_pids(f)
        params = {"bodies": bodies, "axis": ax[0], "count": count, "name": f.name}
        if abs(angle - 360) > 1e-6:
            params["angle"] = clean(angle, 9)
        if new:
            params["body_names"] = [self.sc_body_name(pid) for pid in new]
        self.try_variants(f, [[step("solid.pattern.circular", params)],
                              [step("solid.pattern.circular", dict(params, reversed=True))]])

    def op_LinearPattern(self, f):
        p = f.params
        t = f.t0
        bodies = self.bodies_of(tv_names(p[0]), t, f)
        if not bodies:
            self.note(f, "failed", "its bodies could not be found")
            return
        dirs = []
        for k in (3, 7, 11):
            if len(p) <= k + 3:
                continue
            d = tv_struct(p[k]) if p[k][0] == 4 else {}
            n = int(round(tv_qty(p[k + 2])))
            if n <= 1 or "coordinates" not in d:
                continue
            u = [clean(x, 12) for x in unit(tuple(tv(d["coordinates"])[1]))]
            dist = clean(tv_qty(p[k + 3]) * M2MM, 9)
            dirs.append((u, n, dist, tv_int(p[k + 1])))
        if not dirs:
            self.note(f, "failed", "no direction with more than one copy")
            return
        new = self.new_pids(f)
        params = {"bodies": bodies, "name": f.name}
        for i, (u, n, dist, kind) in enumerate(dirs[:2], 1):
            params[f"dir{i}"] = u
            params[f"count{i}"] = n
            if kind == 1:
                params[f"distance{i}"] = "count_extent"
                params[f"extent{i}"] = dist
            else:
                params[f"spacing{i}"] = dist
        if len(dirs) > 2:
            warn(f"{f.name}: a third pattern direction is not converted")
        if new:
            params["body_names"] = [self.sc_body_name(pid) for pid in new]
        alt = dict(params)
        for i, (u, n, dist, kind) in enumerate(dirs[:2], 1):   # the other reading of the length
            if kind == 1:
                alt.pop(f"distance{i}", None)
                alt.pop(f"extent{i}", None)
                alt[f"spacing{i}"] = dist
            else:
                alt.pop(f"spacing{i}", None)
                alt[f"distance{i}"] = "count_extent"
                alt[f"extent{i}"] = dist
        self.try_variants(f, [[step("solid.pattern.rectangular", params)],
                              [step("solid.pattern.rectangular", alt)]])

    # .. shell, split
    SC_SURFACE = {"PLANE": "plane", "CYLINDER": "cylinder", "CONE": "cone", "SPHERE": "sphere", "TORUS": "torus"}

    def matched_face_points(self, body, shapr_faces):
        """Points on the SolidCraft faces of `body` that stand for Shapr3D's faces (node, topology)
        whose own points miss, as a face a step off an edge does when SolidCraft's surfaces lie a
        little apart: the face of the same kind of surface, the nearest to its centre where there
        are several. None when one can't be told."""
        ok, res, _err = self.sc.probe([{"command": "model.faces", "params": {"body": body}}])
        if not ok:
            return None
        scf = res[0].get("faces", []) if isinstance(res[0], dict) else res[0]
        out = []
        for node, topo in shapr_faces:
            s = topo.surface(node)
            kind = self.SC_SURFACE.get(s.name if s is not None else None)
            cands = [g for g in scf if (g.get("surface_type") == kind if kind
                                        else g.get("surface_type") in ("spline", "other"))]
            ring = [q for lp in topo.loops(node) for q in topo.loop_polyline(lp)]
            if not cands or not ring:
                return None
            c = mm(tuple(sum(q[i] for q in ring) / len(ring) for i in range(3)))
            cands.sort(key=lambda g: length(sub(g["centroid"], c)))
            if len(cands) > 1 and length(sub(cands[1]["centroid"], c)) < 2 * length(sub(cands[0]["centroid"], c)):
                return None
            out.append(cands[0]["point"])
        return out

    def rematched(self, err, entities):
        """After a pick missed (`err`; None: whatever the error), picks for the same faces (pid, kind, node, topology) on
        the SolidCraft faces that stand for them, by partition, from matched_face_points; None
        when the error was not a miss or a face can't be told."""
        if err is not None and not re.search(r"no face at|not on a face|no face of", str(err.get("error"))):
            return None
        groups = collections.OrderedDict()
        for pid, _k, node, topo in entities:
            if pid not in self.body:
                return None
            groups.setdefault(pid, []).append((node, topo))
        out = collections.OrderedDict()
        for pid, nodes in groups.items():
            pts = self.matched_face_points(self.body[pid], nodes)
            if not pts:
                return None
            out[pid] = [list(q) for q in dict.fromkeys(map(tuple, pts))]
        return out

    def op_Shell(self, f):
        p = f.params
        t = f.t0
        ents = [e for n in tv_names(p[0]) for e in self.R.entities(n, t, ("face",)) if e[0] in self.body]
        if not ents:
            self.note(f, "failed", "none of its faces could be found")
            return
        th = tv_qty(p[1]) * M2MM

        def shells(by_pid):
            faces = collections.OrderedDict()   # body -> open faces (one Shell can hollow several)
            for pid, qs in by_pid.items():
                fs = faces.setdefault(self.body[pid], [])
                fs += [q for q in qs if q not in fs]
            return [[step("solid.shell", {"body": b, "faces": fs, "thickness": clean(abs(th), 9),
                                          "direction": d, "name": f.name if i == 0 else f"{f.name} ({i + 1})"})
                     for i, (b, fs) in enumerate(faces.items())]
                    for d in (("inside", "outside") if th >= 0 else ("outside", "inside"))]
        by_pid = collections.OrderedDict()
        for pid, _k, node, topo in ents:
            by_pid.setdefault(pid, []).append(mm(topo.face_point(node)))
        variants = shells(by_pid)
        ok, _r, err = self.sc.probe([{"command": x["command"], "params": x["params"]} for x in variants[0]])
        matched = None if ok else self.rematched(err, ents)
        if matched:
            variants += shells(matched)
        if not self.without_fitted(f, variants):
            self.try_variants(f, variants)

    def sketch_feature_id(self, sk):
        ok, res, _err = self.sc.probe([{"command": "sketch.inspect", "params": {"sketch": sk["sc_name"]}}])
        return res[0].get("id") if ok else None

    def op_Split(self, f):
        p = f.params
        t = f.t0
        bodies = self.bodies_of(tv_names(p[0]), t, f)
        if not bodies:
            self.note(f, "failed", "its bodies could not be found")
            return
        tool = {}
        curves, sk = [], None
        for n in tv_names(p[1]):
            b, ty, j = self.base_name(n)
            if ty == 2:
                s2 = self.sketch_of_curve(j.get("curveID"))
                ref = s2 and s2.get("curve_ref", {}).get(j["curveID"])
                if isinstance(ref, str) and s2.get("done") and (sk is None or s2 is sk):
                    sk = s2
                    curves.append(ref)
                continue
            if tool:
                continue
            pl = self.plane_spec(n, t)
            if pl is not None and isinstance(pl[0], str):
                tool = {"plane": pl[0]}
                continue
            for pid, kind, node, topo in self.R.entities(n, t, ("face", "body")):
                if pid not in self.body:
                    continue
                if kind == "body":
                    tool = {"tool_bodies": [self.body[pid]]}
                else:
                    tool = {"tool": {"body": self.body[pid], "point": mm(topo.face_point(node))}}
                break
        if curves:
            sid = self.sketch_feature_id(sk)
            if sid is None:
                self.note(f, "failed", "its sketch could not be found in SolidCraft")
                return
            tool = {"sketch": sid, "line": curves[0]}
            if len(curves) > 1:
                tool["curves"] = curves[1:]
        if not tool:
            self.note(f, "failed", "its splitting tool could not be found")
            return
        new = self.new_pids(f)
        steps = []
        for i, b in enumerate(bodies):
            params = dict(tool, body=b, name=f.name if i == 0 else f"{f.name} ({i + 1})")
            if new and i == 0:
                params["body_name"] = self.sc_body_name(new[0])
            steps.append(step("solid.split_body", params))
        variants = [steps]
        if "sketch" in tool:
            variants.append([step(x["command"], dict(x["params"], extend=False)) for x in steps])
        if "tool" in tool:
            variants += self.sheet_split(f, tool["tool"], bodies, steps)
        self.try_variants(f, variants)

    def sheet_split(self, f, face, bodies, steps):
        """Ways to split with a copy of the tool face, extended across the bodies as a sheet.
        SolidCraft's own extension of a free-form face can stop short of the body. Parasolid
        extends the face from its own edges, so the trimmed face is extended first (as itself,
        then tangentially); a B-spline's whole surface, which can curl away from where that
        runs, comes last. try_variants keeps the one matching Shapr3D's result."""
        name = f"{f.name} tool"
        variants = []
        for outer, modes in ((False, ("natural", "tangent")), (True, ("natural",))):
            untrim = {"command": "surface.untrim",
                      "params": {"face": face, "outer": outer, "body_name": name, "name": f"{f.name} (tool)"}}
            ok, res, _err = self.sc.probe([untrim, {"command": "model.edges", "params": {"body": name}},
                                           {"command": "inspect.measure", "params": {"bodies": list(bodies)}}])
            if not ok:
                continue
            edges = res[1]["edges"] if isinstance(res[1], dict) else res[1][0]["edges"]
            boxes = [b["bbox"] for b in res[2].get("bodies", [])]
            if not edges or not boxes:
                continue
            lo = [min(b["min"][i] for b in boxes) for i in range(3)]
            hi = [max(b["max"][i] for b in boxes) for i in range(3)]
            reach = clean(length(sub(hi, lo)) + 1, 3)
            for mode in modes:
                out = [step(untrim["command"], untrim["params"]),
                       step("surface.extend", {"body": name, "edges": [e["mid"] for e in edges],
                                               "distance": reach, "mode": mode, "name": f"{f.name} (extended)"})]
                for s in steps:
                    out.append(step(s["command"], dict(s["params"], tool={"body": name, "point": face["point"]},
                                                       tool_sheet="body")))
                out.append(step("solid.remove", {"bodies": [name], "name": f"{f.name} (tool removed)"}))
                variants.append(out)
        return variants

    # .. construction geometry
    def datum_geometry(self, f):
        """The plane (origin m, unit normal) or axis of the construction partition f made."""
        for pid in self.new_pids(f):
            i = max(self.R.call_index.get(id(c), 0) for c in f.calls)
            topo = self.R.topo_after(i, pid)
            if topo is None:
                continue
            for face in topo.faces.values():
                srf = topo.surface(face)
                if srf is not None and srf.name == "PLANE":
                    return pid, "plane", (tuple(srf["pvec"]), unit(srf["normal"]))
            for e in topo.edges.values():
                c = topo.n.get(e.get("curve"))
                if c is not None and c.name == "LINE":
                    return pid, "axis", (tuple(c["pvec"]), unit(c["direction"]))
        return None, None, None

    def sc_plane_normal(self, plane):
        fr = self.sc_frame(None, plane)
        return unit(cross(fr[1], fr[2])) if fr else None

    def op_CreateCGPlaneWithFaceOffset(self, f):
        p = f.params
        pid, kind, geo = self.datum_geometry(f)
        base = self.plane_spec(tv_name(p[0]), f.t0)
        if pid is None or kind != "plane" or base is None:
            return self.datum_plane(f)
        nrm = self.sc_plane_normal(base[0])
        if nrm is None:
            return self.datum_plane(f)
        d = dot(sub(geo[0], base[1]), nrm) * M2MM
        if abs(abs(d) - abs(tv_qty(p[1]) * M2MM)) > 1e-4:
            return self.datum_plane(f)
        res = self.commit(f, [step("construct.plane.offset", {"base": base[0], "offset": clean(d, 9),
                                                              "name": f.name})])
        if res is not None:
            self.datum[pid] = f.name
            self.note(f, "ok")

    def datum_plane(self, f):
        """Any other construction plane: placed where Shapr3D put it, without its references."""
        pid, kind, geo = self.datum_geometry(f)
        if pid is None or kind != "plane":
            self.note(f, "failed", "no plane in its result")
            return
        base = {"origin": mm(geo[0]), "normal": [clean(x, 12) for x in geo[1]]}
        res = self.commit(f, [step("construct.plane.offset", {"base": base, "offset": 0, "name": f.name})])
        if res is not None:
            self.datum[pid] = f.name
            self.note(f, "note", "placed as a fixed plane: its references to the model are not kept")

    def datum_axis(self, f):
        pid, kind, geo = self.datum_geometry(f)
        if pid is None or kind != "axis":
            self.note(f, "failed", "no axis in its result")
            return
        res = self.commit(f, [step("construct.axis", {"refs": [{"origin": mm(geo[0]),
                                                                "dir": [clean(x, 12) for x in geo[1]]}],
                                                      "with": {"name": f.name}})])
        if res is not None:
            self.datum[pid] = f.name
            self.note(f, "note", "placed as a fixed axis: its references to the model are not kept")

    def op_Rotate(self, f):
        p = f.params
        self.move(f, tv_names(p[1]) if len(p) > 1 else [], tv_bool(p[5]) if len(p) > 5 else False)

    def op_ReplaceFace(self, f):
        p = f.params
        t = f.t0
        faces, body = [], None
        for n in tv_names(p[0]):
            for pid, _k, node, topo in self.R.entities(n, t, ("face",)):
                if pid in self.body:
                    faces.append(mm(topo.face_point(node)))
                    body = body or self.body[pid]
        pl = self.plane_spec(tv_name(p[1]), t) if len(p) > 1 else None
        if faces and pl is None and len(p) > 1:
            if self.replace_by_split(f, body, tv_name(p[1]), t, faces):
                return
        if not faces or pl is None:
            self.note(f, "failed", "its faces could not be found" if not faces else
                      "its target is not a plane, and cutting the body with it did not give "
                      "Shapr3D's result")
            return
        params = {"faces": faces, "body": body, "name": f.name}
        if isinstance(pl[0], dict) and "face" in pl[0]:
            params["target_face"] = pl[0]["face"]
        else:
            params["target"] = pl[0]
        self.try_variants(f, [[step("solid.replace_face", params)]])

    def replace_by_split(self, f, body, target, t, near=()):
        """Face Replacement onto a curved face, where it trims the body: split the body with the
        target face's surface, extended as a sheet, and keep the piece that matches Shapr3D's
        result. A replacement that grows the body is not made this way. Where SolidCraft has
        the target as several faces, those of its kind nearest the replaced faces (`near`) are
        tried too; a piece off by more than 1 mm is kept only when it is closer to Shapr3D's
        result than the uncut body, and reported."""
        want = None
        for c in f.calls:
            for pid, _b, after, *_ in c.entries:
                if after is not None and self.body.get(pid) == body:
                    want = self.parts[pid].at(after).body_bbox()
        tools = []
        for pid, _k, node, topo in self.R.entities(target, t, ("face",)):
            if pid in self.body and topo.face_point(node) is not None:
                tools.append({"body": self.body[pid], "point": mm(topo.face_point(node))})
                if near:
                    s = topo.surface(node)
                    kind = self.SC_SURFACE.get(s.name if s is not None else None)
                    ok, res, _err = self.sc.probe([{"command": "model.faces", "params": {"body": self.body[pid]}}])
                    scf = (res[0].get("faces", []) if isinstance(res[0], dict) else res[0]) if ok else []
                    c = tuple(sum(q[i] for q in near) / len(near) for i in range(3))
                    cands = [g for g in scf if (g.get("surface_type") == kind if kind
                                                else g.get("surface_type") in ("spline", "other"))]
                    cands.sort(key=lambda g: length(sub(g["centroid"], c)))
                    tools += [{"body": self.body[pid], "point": g["point"]} for g in cands[:2]]
                break
        if want is None or not tools or body is None:
            return False
        want = [mm(want[0], 3), mm(want[1], 3)]
        ok, res, _err = self.sc.probe([step("inspect.measure", {})])
        if not ok:
            return False
        before = {b["name"] for b in res[-1].get("bodies", [])}
        uncut = [[b["bbox"]["min"], b["bbox"]["max"]] for b in res[-1].get("bodies", []) if b["name"] == body]
        limit = 1.0
        if uncut:
            limit = max(limit, min(max(abs(want[i][k] - uncut[0][i][k]) for i in range(2) for k in range(3)) - 0.5, 5.0))
        split = [step("solid.split_body", {"body": body, "name": f.name})]
        best = None
        variants = []
        for tool in tools:  # SolidCraft's own extension of the face last
            variants += self.sheet_split(f, tool, [body], split)
            variants.append([step("solid.split_body", {"body": body, "name": f.name, "tool": tool})])
        for steps in variants:
            ok, res, _err = self.sc.probe([{"command": x["command"], "params": x["params"]}
                                           for x in steps + self.measure_step()])
            if not ok:
                continue
            pieces = [b for b in res[-1].get("bodies", []) if b["name"] == body or b["name"] not in before]
            for b in pieces:
                got = [b["bbox"]["min"], b["bbox"]["max"]]
                err = max(abs(want[i][k] - got[i][k]) for i in range(2) for k in range(3))
                if best is None or err < best[0]:
                    best = (err, steps, b["name"], [x["name"] for x in pieces if x is not b])
        if best is None or best[0] > limit:
            return False
        _err, steps, keep, waste = best
        steps = list(steps)
        if waste:
            steps.append(step("solid.remove", {"bodies": waste, "name": f"{f.name} (trimmed)"}))
        if keep != body:
            steps.append(step("body.rename", {"body": keep, "name": body}))
        res = self.commit(f, steps + self.measure_step())
        if res is None:
            return True
        self.note(f, "note", "made by cutting the body with the target face: SolidCraft's Replace "
                             "Face takes only planar targets")
        self.check(f, res[-1])
        return True

    def measure_step(self):
        return [step("inspect.measure", {})]

    def check(self, f, measured):
        """Compare SolidCraft's bodies after the feature with the Shapr3D partitions it wrote."""
        measured = self.match_names(f, measured)
        soft = []
        problems = self.problems(f, measured, soft)
        if problems:
            self.note(f, "mismatch", "; ".join(problems))
        elif soft:
            self.note(f, "unverified", "; ".join(soft))
        else:
            self.note(f, "ok")

    def match_names(self, f, measured):
        """When a feature makes several bodies, SolidCraft's order need not be Shapr3D's: give
        each SolidCraft body the name of the Shapr3D body it matches in place and size."""
        if not isinstance(measured, dict):
            return measured
        sc = {b["name"]: b for b in measured.get("bodies", [])}
        new = [pid for pid in self.new_pids(f) if self.body.get(pid) in sc and pid not in self.carried]
        if f.op == "Split":  # the body that was cut is one of the pieces, and may be either
            before = set(self.R.live_partitions(f.t0))
            new = [e[0] for c in f.calls for e in c.entries if e[0] in before and e[2] is not None
                   and self.body.get(e[0]) in sc][:1] + new
            new = list(dict.fromkeys(new))
        names = [self.body[pid] for pid in new]
        # pieces SolidCraft made beyond those it was given names for (a split into three)
        unnamed = [pid for pid in self.new_pids(f) if pid not in self.body and pid not in self.carried]
        known = set(self.body.values())
        extra = [n for n in sc if n not in known] if unnamed else []
        if len(new) + len(unnamed if extra else []) < 2:
            return measured
        want = {}
        for pid in new + unnamed:
            after = [e[2] for c in f.calls for e in c.entries if e[0] == pid and e[2] is not None][-1]
            bb = self.parts[pid].at(after).body_bbox()
            if bb is None:
                if pid in unnamed:
                    continue
                return measured
            want[pid] = mm(bb[0], 3) + mm(bb[1], 3)

        def dist(pid, n):
            return sum(abs(a - b) for a, b in zip(want[pid], sc[n]["bbox"]["min"] + sc[n]["bbox"]["max"]))
        pairs = sorted((dist(pid, n), pid, n) for pid in want for n in names + extra
                       if n in names or dist(pid, n) < 1 + 0.05 * sum(abs(want[pid][k + 3] - want[pid][k])
                                                                      for k in range(3)))
        holder, used = {}, set()
        for _d, pid, n in pairs:
            if pid not in holder and n not in used:
                holder[pid] = n
                used.add(n)
        if any(pid not in holder for pid in new):
            # a named piece left without a body: match only those, as SolidCraft named them
            holder, used = {}, set()
            for _d, pid, n in pairs:
                if pid in new and n in names and pid not in holder and n not in used:
                    holder[pid] = n
                    used.add(n)
        named = [pid for pid in unnamed if pid in holder]
        for pid in named:
            self.sc_body_name(pid)
        moves = [(holder[pid], self.body[pid]) for pid in holder if holder[pid] != self.body[pid]]
        if not moves:
            return measured
        steps = [step("body.rename", {"body": a, "name": f"__shapr3dtosc_{i}"}) for i, (a, _b) in enumerate(moves)]
        steps += [step("body.rename", {"body": f"__shapr3dtosc_{i}", "name": b}) for i, (_a, b) in enumerate(moves)]
        ok, res, _err, _dropped = self.sc.commit(steps + self.measure_step())
        if not ok:
            for pid in named:
                self.used_names.discard(self.body.pop(pid))
        return res[-1] if ok else measured

    def problems(self, f, measured, soft=None, pre=()):
        """Differences between SolidCraft's result and Shapr3D's. Shapr3D's extent is taken from
        its edges, so a body with curved faces may reach further; when SolidCraft's box only
        encloses Shapr3D's, with the same face count and its edges inside Shapr3D's, that goes to
        `soft` instead. `pre`: the steps that make the result when it is not committed."""
        if not isinstance(measured, dict):
            return []
        sc = {b["name"]: b for b in measured.get("bodies", [])}
        problems = []
        for c in f.calls:
            for pid, _b, after, *_ in c.entries:
                if after is None or pid not in self.body or c is not f.calls[-1] and any(
                        e[0] == pid for cc in f.calls[f.calls.index(c) + 1:] for e in cc.entries):
                    continue
                topo = self.parts[pid].at(after)
                bb = topo.body_bbox()
                b = sc.get(self.body[pid])
                if bb is None:
                    continue
                if b is None:
                    problems.append(f"{self.body[pid]} is missing")
                    continue
                want = [mm(bb[0], 3), mm(bb[1], 3)]
                got = [b["bbox"]["min"], b["bbox"]["max"]]
                err = max(abs(want[i][k] - got[i][k]) for i in range(2) for k in range(3))
                faces_differ = len(topo.faces) != b.get("kernel", {}).get("faces", b.get("faces")) and \
                    len(topo.faces) != b.get("faces")
                encloses = all(got[0][k] <= want[0][k] + 0.01 and got[1][k] >= want[1][k] - 0.01
                               for k in range(3))
                curved = any((topo.surface(fc) is None or topo.surface(fc).name != "PLANE")
                             for fc in topo.faces.values())
                if err > 0.01 and encloses and curved and not faces_differ and soft is not None:
                    # its curved faces may bulge past Shapr3D's edges, but its own edges may not
                    # (Shapr3D's are sampled, so may fall a little inside their curves)
                    ext = self.edge_extent(b["name"], pre)
                    tol = max(0.05, 0.005 * length(sub(want[1], want[0])))
                    if ext and any(ext[0][k] < want[0][k] - tol or ext[1][k] > want[1][k] + tol
                                   for k in range(3)):
                        problems.append(f"{self.body[pid]} bbox {got} differs from Shapr3D's {want} "
                                        f"(its edges reach {ext})")
                        continue
                    soft.append(f"{self.body[pid]} bbox {got} reaches past Shapr3D's edges {want} "
                                "(its curved faces may account for it)")
                elif err > 0.01:
                    problems.append(f"{self.body[pid]} bbox {got} differs from Shapr3D's {want}")
                elif faces_differ:
                    problems.append(f"{self.body[pid]} has {b.get('faces')} faces, Shapr3D {len(topo.faces)}")
        return problems

    def edge_extent(self, body, pre=()):
        """The box of a SolidCraft body's edges (their ends and middles), after `pre`. Seams are
        left out: one face on both sides, named without a `|`, or two pieces of one face a
        split cut apart (`A#1|A#2`, `A@F53.1#[..]|A@F53.1#[..]`), rejoined or not. Parasolid
        has neither, and both run out to where the face bulges furthest."""
        ok, res, _err = self.sc.probe([{"command": x["command"], "params": x["params"]} for x in pre] +
                                      [{"command": "model.edges", "params": {"body": body}}])
        if not ok or not res:
            return None
        r = res[-1]
        edges = r.get("edges") if isinstance(r, dict) else (r[0].get("edges") if r else None)
        def seam(name):
            sides, depth, cur = [], 0, ""
            for ch in str(name):
                depth += (ch in "([") - (ch in ")]")
                if ch == "|" and depth == 0:
                    sides.append(cur)
                    cur = ""
                else:
                    cur += ch
            sides.append(cur)
            # the face each side was cut from: what comes before its split marks
            return len({x.split("#")[0] for x in sides}) == 1
        pts = [e[k] for e in edges or [] if not seam(e.get("name", "a|b"))
               for k in ("start", "end", "mid") if e.get(k)]
        if not pts:
            return None
        return [[min(q[k] for q in pts) for k in range(3)], [max(q[k] for q in pts) for k in range(3)]]

    # .. finish
    def finish(self):
        steps = []
        for pid, name in self.body.items():
            colour = (self.props.get(pid) or {}).get("colour")
            if colour:
                steps.append(step("appearance.assign", {"bodies": [name], "color": colour}, optional=True,
                                  note=f"colour of {name}"))
        hidden = [sk["sc_name"] for sk in self.sketches.values() if sk.get("done") and sk["hidden"]]
        if hidden:
            steps.append(step("browser.visibility", {"items": hidden, "visible": False}, optional=True,
                              note="hide sketches hidden in Shapr3D"))
        if steps:
            self.commit(None, steps)
