"""Parasolid neutral-binary transmit (XT / X_B / P_B / delta) decoder.

Written from the public "Parasolid XT Format Reference" plus reverse engineering of
the blobs Shapr3D stores in .shapr workspaces.  Pure Python, no dependencies.

    python -I xt.py FILE.bin            # summary
    python -I xt.py FILE.bin --nodes    # dump every node
"""
import json
import os
import struct
import sys

HERE = os.path.dirname(os.path.abspath(__file__))

# ---------------------------------------------------------------------------
# Base schema SCH_13006.  Embedded schemas in modern files are expressed as edit
# sequences against this base, so it must be exact.  Field = (name, type, n_elts)
# where n_elts 0 = scalar, 1 = variable-length (last field), n>1 = fixed array.
# ---------------------------------------------------------------------------
_CURVE = [("node_id", "d", 0), ("attributes_groups", "p", 0), ("owner", "p", 0),
          ("next", "p", 0), ("previous", "p", 0), ("geometric_owner", "p", 0),
          ("sense", "c", 0)]
_SURF = _CURVE

BASE = {
    10: ("ASSEMBLY", [("highest_node_id", "d", 0), ("attributes_groups", "p", 0),
                      ("attribute_chains", "p", 0), ("list", "p", 0), ("surface", "p", 0),
                      ("curve", "p", 0), ("point", "p", 0), ("key", "p", 0),
                      ("res_size", "f", 0), ("res_linear", "f", 0), ("ref_instance", "p", 0),
                      ("next", "p", 0), ("previous", "p", 0), ("state", "u", 0),
                      ("owner", "p", 0), ("type", "u", 0), ("sub_instance", "p", 0)]),
    11: ("INSTANCE", [("node_id", "d", 0), ("attributes_groups", "p", 0), ("type", "u", 0),
                      ("part", "p", 0), ("transform", "p", 0), ("assembly", "p", 0),
                      ("next_in_part", "p", 0), ("prev_in_part", "p", 0),
                      ("next_of_part", "p", 0), ("prev_of_part", "p", 0)]),
    12: ("BODY", [("highest_node_id", "d", 0), ("attributes_groups", "p", 0),
                  ("attribute_chains", "p", 0), ("surface", "p", 0), ("curve", "p", 0),
                  ("point", "p", 0), ("key", "p", 0), ("res_size", "f", 0),
                  ("res_linear", "f", 0), ("ref_instance", "p", 0), ("next", "p", 0),
                  ("previous", "p", 0), ("state", "u", 0), ("owner", "p", 0),
                  ("body_type", "u", 0), ("nom_geom_state", "u", 0), ("shell", "p", 0), ("boundary_surface", "p", 0),
                  ("boundary_curve", "p", 0), ("boundary_point", "p", 0),
                  ("region", "p", 0), ("edge", "p", 0), ("vertex", "p", 0)]),
    13: ("SHELL", [("node_id", "d", 0), ("attributes_groups", "p", 0), ("body", "p", 0),
                   ("next", "p", 0), ("face", "p", 0), ("edge", "p", 0), ("vertex", "p", 0),
                   ("region", "p", 0), ("front_face", "p", 0)]),
    14: ("FACE", [("node_id", "d", 0), ("attributes_groups", "p", 0), ("tolerance", "f", 0),
                  ("next", "p", 0), ("previous", "p", 0), ("loop", "p", 0), ("shell", "p", 0),
                  ("surface", "p", 0), ("sense", "c", 0), ("next_on_surface", "p", 0),
                  ("previous_on_surface", "p", 0), ("next_front", "p", 0),
                  ("previous_front", "p", 0), ("front_shell", "p", 0)]),
    15: ("LOOP", [("node_id", "d", 0), ("attributes_groups", "p", 0), ("fin", "p", 0),
                  ("face", "p", 0), ("next", "p", 0)]),
    16: ("EDGE", [("node_id", "d", 0), ("attributes_groups", "p", 0), ("tolerance", "f", 0),
                  ("fin", "p", 0), ("previous", "p", 0), ("next", "p", 0), ("curve", "p", 0),
                  ("next_on_curve", "p", 0), ("previous_on_curve", "p", 0),
                  ("owner", "p", 0)]),
    17: ("FIN", [("attributes_groups", "p", 0), ("loop", "p", 0), ("forward", "p", 0),
                 ("backward", "p", 0), ("vertex", "p", 0), ("other", "p", 0),
                 ("edge", "p", 0), ("curve", "p", 0), ("next_at_vx", "p", 0),
                 ("sense", "c", 0)]),
    18: ("VERTEX", [("node_id", "d", 0), ("attributes_groups", "p", 0), ("fin", "p", 0),
                    ("previous", "p", 0), ("next", "p", 0), ("point", "p", 0),
                    ("tolerance", "f", 0), ("owner", "p", 0)]),
    19: ("REGION", [("node_id", "d", 0), ("attributes_groups", "p", 0), ("body", "p", 0),
                    ("next", "p", 0), ("previous", "p", 0), ("shell", "p", 0),
                    ("type", "c", 0)]),
    29: ("POINT", [("node_id", "d", 0), ("attributes_groups", "p", 0), ("owner", "p", 0),
                   ("next", "p", 0), ("previous", "p", 0), ("pvec", "v", 0)]),
    30: ("LINE", _CURVE + [("pvec", "v", 0), ("direction", "v", 0)]),
    31: ("CIRCLE", _CURVE + [("centre", "v", 0), ("normal", "v", 0), ("x_axis", "v", 0),
                             ("radius", "f", 0)]),
    32: ("ELLIPSE", _CURVE + [("centre", "v", 0), ("normal", "v", 0), ("x_axis", "v", 0),
                              ("major_radius", "f", 0), ("minor_radius", "f", 0)]),
    38: ("INTERSECTION", _CURVE + [("surface", "p", 2), ("chart", "p", 0), ("start", "p", 0),
                                   ("end", "p", 0)]),
    40: ("CHART", [("base_parameter", "f", 0), ("base_scale", "f", 0), ("chart_count", "d", 0),
                   ("chordal_error", "f", 0), ("angular_error", "f", 0),
                   ("parameter_error", "f", 2), ("hvec", "h", 1)]),
    41: ("LIMIT", [("type", "c", 0), ("hvec", "h", 1)]),
    45: ("BSPLINE_VERTICES", [("vertices", "f", 1)]),
    50: ("PLANE", _SURF + [("pvec", "v", 0), ("normal", "v", 0), ("x_axis", "v", 0)]),
    51: ("CYLINDER", _SURF + [("pvec", "v", 0), ("axis", "v", 0), ("radius", "f", 0),
                             ("x_axis", "v", 0)]),
    52: ("CONE", _SURF + [("pvec", "v", 0), ("axis", "v", 0), ("radius", "f", 0),
                         ("sin_half_angle", "f", 0), ("cos_half_angle", "f", 0),
                         ("x_axis", "v", 0)]),
    53: ("SPHERE", _SURF + [("centre", "v", 0), ("radius", "f", 0), ("axis", "v", 0),
                           ("x_axis", "v", 0)]),
    54: ("TORUS", _SURF + [("centre", "v", 0), ("axis", "v", 0), ("major_radius", "f", 0),
                          ("minor_radius", "f", 0), ("x_axis", "v", 0)]),
    56: ("BLENDED_EDGE", _SURF + [("blend_type", "c", 0), ("surface", "p", 2),
                                  ("spine", "p", 0), ("range", "f", 2),
                                  ("thumb_weight", "f", 2), ("boundary", "p", 2),
                                  ("start", "p", 0), ("end", "p", 0)]),
    59: ("BLEND_BOUND", _SURF + [("boundary", "n", 0), ("blend", "p", 0)]),
    60: ("OFFSET_SURF", _SURF + [("check", "c", 0), ("true_offset", "l", 0),
                                 ("surface", "p", 0), ("offset", "f", 0), ("scale", "f", 0)]),
    67: ("SWEPT_SURF", _SURF + [("section", "p", 0), ("sweep", "v", 0), ("scale", "f", 0)]),
    68: ("SPUN_SURF", _SURF + [("profile", "p", 0), ("base", "v", 0), ("axis", "v", 0),
                               ("start", "v", 0), ("end", "v", 0), ("start_param", "f", 0),
                               ("end_param", "f", 0), ("x_axis", "v", 0), ("scale", "f", 0)]),
    70: ("LIST", [("node_id", "d", 0), ("owner", "p", 0), ("next", "p", 0),
                  ("previous", "p", 0), ("list_type", "d", 0), ("list_length", "d", 0),
                  ("block_length", "d", 0), ("size_of_entry", "d", 0),
                  ("list_block", "p", 0), ("finger_block", "p", 0),
                  ("finger_index", "d", 0), ("notransmit", "l", 0)]),
    74: ("POINTER_LIS_BLOCK", [("n_entries", "d", 0), ("next_block", "p", 0),
                               ("entries", "p", 1)]),
    79: ("ATT_DEF_ID", [("string", "c", 1)]),
    80: ("ATTRIB_DEF", [("next", "p", 0), ("identifier", "p", 0), ("type_id", "d", 0),
                        ("actions", "u", 8), ("field_names", "p", 0),
                        ("legal_owners", "l", 14), ("fields", "u", 1)]),
    81: ("ATTRIBUTE", [("node_id", "d", 0), ("definition", "p", 0), ("owner", "p", 0),
                       ("next", "p", 0), ("previous", "p", 0), ("next_of_type", "p", 0),
                       ("previous_of_type", "p", 0), ("fields", "p", 1)]),
    82: ("INT_VALUES", [("values", "d", 1)]),
    83: ("REAL_VALUES", [("values", "f", 1)]),
    84: ("CHAR_VALUES", [("values", "c", 1)]),
    85: ("POINT_VALUES", [("values", "v", 1)]),
    86: ("VECTOR_VALUES", [("values", "v", 1)]),
    87: ("AXIS_VALUES", [("values", "v", 1)]),
    88: ("TAG_VALUES", [("values", "t", 1)]),
    89: ("DIRECTION_VALUES", [("values", "v", 1)]),
    90: ("GROUP", [("node_id", "d", 0), ("attributes_groups", "p", 0), ("owner", "p", 0),
                   ("next", "p", 0), ("previous", "p", 0), ("type", "u", 0),
                   ("first_member", "p", 0)]),
    91: ("MEMBER_OF_GROUP", [("dummy_node_id", "d", 0), ("owning_group", "p", 0),
                             ("owner", "p", 0), ("next", "p", 0), ("previous", "p", 0),
                             ("next_member", "p", 0), ("previous_member", "p", 0)]),
    98: ("UNICODE_VALUES", [("values", "w", 1)]),
    99: ("FIELD_NAMES", [("names", "p", 1)]),
    100: ("TRANSFORM", [("node_id", "d", 0), ("owner", "p", 0), ("next", "p", 0),
                        ("previous", "p", 0), ("rotation_matrix", "f", 9),
                        ("translation_vector", "v", 0), ("scale", "f", 0), ("flag", "d", 0),
                        ("perspective_vector", "v", 0)]),
    101: ("WORLD", [("assembly", "p", 0), ("attribute", "p", 0), ("body", "p", 0),
                    ("transform", "p", 0), ("surface", "p", 0), ("curve", "p", 0),
                    ("point", "p", 0), ("alive", "l", 0), ("attrib_def", "p", 0),
                    ("highest_id", "d", 0), ("current_id", "d", 0)]),
    102: ("KEY", [("string", "c", 1)]),
    120: ("PE_SURF", _SURF + [("type", "c", 0), ("data", "p", 0), ("tf", "p", 0),
                              ("internal_geom", "p", 1)]),
    121: ("INT_PE_DATA", [("geom_type", "d", 0), ("real_array", "p", 0),
                          ("int_array", "p", 0)]),
    122: ("EXT_PE_DATA", [("key", "p", 0), ("real_array", "p", 0), ("int_array", "p", 0)]),
    124: ("B_SURFACE", _SURF + [("nurbs", "p", 0), ("data", "p", 0)]),
    125: ("SURFACE_DATA", [("original_uint", "i", 0), ("original_vint", "i", 0),
                          ("extended_uint", "i", 0), ("extended_vint", "i", 0),
                          ("self_int", "u", 0), ("original_u_start", "c", 0),
                          ("original_u_end", "c", 0), ("original_v_start", "c", 0),
                          ("original_v_end", "c", 0), ("extended_u_start", "c", 0),
                          ("extended_u_end", "c", 0), ("extended_v_start", "c", 0),
                          ("extended_v_end", "c", 0), ("analytic_form_type", "c", 0),
                          ("swept_form_type", "c", 0), ("spun_form_type", "c", 0),
                          ("blend_form_type", "c", 0), ("analytic_form", "p", 0),
                          ("swept_form", "p", 0), ("spun_form", "p", 0),
                          ("blend_form", "p", 0)]),
    126: ("NURBS_SURF", [("u_periodic", "l", 0), ("v_periodic", "l", 0),
                        ("u_degree", "n", 0), ("v_degree", "n", 0),
                        ("n_u_vertices", "d", 0), ("n_v_vertices", "d", 0),
                        ("u_knot_type", "u", 0), ("v_knot_type", "u", 0),
                        ("n_u_knots", "d", 0), ("n_v_knots", "d", 0), ("rational", "l", 0),
                        ("u_closed", "l", 0), ("v_closed", "l", 0),
                        ("surface_form", "u", 0), ("vertex_dim", "n", 0),
                        ("bspline_vertices", "p", 0), ("u_knot_mult", "p", 0),
                        ("v_knot_mult", "p", 0), ("u_knots", "p", 0), ("v_knots", "p", 0)]),
    127: ("KNOT_MULT", [("mult", "n", 1)]),
    128: ("KNOT_SET", [("knots", "f", 1)]),
    130: ("PE_CURVE", _CURVE + [("type", "c", 0), ("data", "p", 0), ("tf", "p", 0),
                                ("internal_geom", "p", 1)]),
    133: ("TRIMMED_CURVE", _CURVE + [("basis_curve", "p", 0), ("point_1", "v", 0),
                                     ("point_2", "v", 0), ("parm_1", "f", 0),
                                     ("parm_2", "f", 0)]),
    134: ("B_CURVE", _CURVE + [("nurbs", "p", 0), ("data", "p", 0)]),
    135: ("CURVE_DATA", [("self_int", "u", 0), ("analytic_form", "p", 0)]),
    136: ("NURBS_CURVE", [("degree", "n", 0), ("n_vertices", "d", 0), ("vertex_dim", "n", 0),
                         ("n_knots", "d", 0), ("knot_type", "u", 0), ("periodic", "l", 0),
                         ("closed", "l", 0), ("rational", "l", 0), ("curve_form", "u", 0),
                         ("bspline_vertices", "p", 0), ("knot_mult", "p", 0),
                         ("knots", "p", 0)]),
    137: ("SP_CURVE", _CURVE + [("surface", "p", 0), ("b_curve", "p", 0),
                                ("original", "p", 0), ("tolerance_to_original", "f", 0)]),
    141: ("GEOMETRIC_OWNER", [("owner", "p", 0), ("next", "p", 0), ("previous", "p", 0),
                              ("shared_geometry", "p", 0)]),
    163: ("HELIX_CU_FORM", [("axis_pt", "v", 0), ("axis_dir", "v", 0), ("point", "v", 0),
                           ("hand", "c", 0), ("turns", "i", 0), ("pitch", "f", 0),
                           ("tol", "f", 0)]),
    184: ("HELIX_SU_FORM", [("axis_pt", "v", 0), ("axis_dir", "v", 0), ("hand", "c", 0),
                           ("turns", "i", 0), ("pitch", "f", 0), ("gap", "f", 0),
                           ("tol", "f", 0)]),
}


class Field:
    __slots__ = ("name", "type", "n_elts", "ptr_class", "xmt")

    def __init__(self, name, type_, n_elts, ptr_class=0, xmt=True):
        self.name, self.type, self.n_elts, self.ptr_class, self.xmt = name, type_, n_elts, ptr_class, xmt

    def __repr__(self):
        return f"{self.name}:{self.type}{'' if self.n_elts == 0 else '[]' if self.n_elts == 1 else f'[{self.n_elts}]'}"


class Node:
    __slots__ = ("type", "name", "index", "fields", "offset")

    def __init__(self, type_, name, index, fields, offset):
        self.type, self.name, self.index, self.fields, self.offset = type_, name, index, fields, offset

    def __getitem__(self, k):
        return self.fields[k]

    def get(self, k, d=None):
        return self.fields.get(k, d)

    def __repr__(self):
        return f"{self.name}#{self.index} {self.fields}"


class XTError(Exception):
    pass


class Reader:
    def __init__(self, data):
        self.b = data
        self.p = 0

    def need(self, n):
        if self.p + n > len(self.b):
            raise XTError(f"truncated at {self.p} (+{n})")

    def u8(self):
        self.need(1)
        v = self.b[self.p]
        self.p += 1
        return v

    def i16(self):
        self.need(2)
        v = struct.unpack_from(">h", self.b, self.p)[0]
        self.p += 2
        return v

    def i32(self):
        self.need(4)
        v = struct.unpack_from(">i", self.b, self.p)[0]
        self.p += 4
        return v

    def f64(self):
        self.need(8)
        v = struct.unpack_from(">d", self.b, self.p)[0]
        self.p += 8
        return v

    def raw(self, n):
        self.need(n)
        v = self.b[self.p:self.p + n]
        self.p += n
        return bytes(v)

    def ptr(self):
        """Pointer index / 'positive integer': short n+1, or (-(n%32767+1), n//32767)."""
        r = self.i16()
        q = 0
        if r < 0:
            q = self.i16()
            r = -r
        return q * 32767 + r - 1

    def sstr(self):
        n = self.u8()
        return self.raw(n).decode("latin-1")


NULL_REAL = -3.14158e13
NULL_INT = -32764


def _val(r, t):
    if t == "u" or t == "l":
        return r.u8()
    if t == "c":
        return chr(r.u8())
    if t == "n" or t == "w":
        return r.i16()
    if t == "d" or t == "t":
        return r.i32()
    if t == "p":
        return r.ptr()
    if t == "f":
        return r.f64()
    if t in ("v", "h"):
        return (r.f64(), r.f64(), r.f64())
    if t == "i":
        return (r.f64(), r.f64())
    if t == "b":
        return tuple(r.f64() for _ in range(6))
    raise XTError(f"unknown field type {t!r}")


class XTFile:
    def __init__(self, data):
        self.data = data
        self.schemas = {}          # node type -> (name, [Field])
        self.schema_log = {}       # node type -> description of how it was obtained
        self.nodes = {}            # index -> Node
        self.order = []
        self._parse()

    # -- header --------------------------------------------------------------
    def _parse(self):
        r = Reader(self.data)
        magic = r.raw(4)
        if magic != b"PS\0\0":
            raise XTError(f"not neutral binary: {magic!r}")
        self.modeller = r.raw(r.i16()).decode()
        self.schema_key = r.raw(r.i32()).decode()
        parts = self.schema_key.split("_")
        self.embedded = len(parts) >= 4
        self.max_node_type = r.i16() if self.embedded else None
        self.userfield_size = r.i32()
        self.kind = ("partition" if "(partition)" in self.modeller else
                     "deltas" if "(deltas)" in self.modeller else "part")
        self.header_end = r.p
        self.r = r
        if self.kind == "deltas":
            self._parse_deltas(r)
        else:
            self._parse_nodes(r)

    # -- embedded schema -----------------------------------------------------
    def _read_field(self, r):
        name = r.sstr()
        ptr_class = r.i16()
        n_elts = r.ptr()
        type_ = "p" if ptr_class else r.sstr()
        xmt = True
        if n_elts == 1:
            xmt = bool(r.u8())
        return Field(name, type_, n_elts, ptr_class, xmt)

    def _schema_for(self, ntype, r):
        if ntype in self.schemas:
            return self.schemas[ntype]
        if not self.embedded:
            if ntype not in BASE:
                raise XTError(f"unknown node type {ntype} at {r.p}")
            name, fl = BASE[ntype]
            self.schemas[ntype] = (name, [Field(*f) for f in fl])
            return self.schemas[ntype]
        start = r.p
        if ntype not in BASE:
            nf = r.u8()
            name = r.sstr()
            desc = r.sstr()
            fields = [self._read_field(r) for _ in range(nf)]
            self.schema_log[ntype] = ("new", desc)
            self.schemas[ntype] = (name, fields)
            return self.schemas[ntype]
        name, base = BASE[ntype]
        base = [Field(*f) for f in base]
        flag = r.u8()
        if flag == 0xFF:
            self.schemas[ntype] = (name, base)
            self.schema_log[ntype] = ("same",)
            return self.schemas[ntype]
        n_cur = flag
        out = []
        bi = 0
        ops = []
        while True:
            op = chr(r.u8())
            ops.append(op)
            if op == "C":
                out.append(base[bi])
                bi += 1
            elif op == "D":
                bi += 1
            elif op in ("I", "A"):
                out.append(self._read_field(r))
            elif op == "Z":
                break
            else:
                raise XTError(f"bad schema op {op!r} for type {ntype} at {r.p - 1}")
        if len(out) != n_cur:
            raise XTError(f"schema for {name}: {len(out)} fields != declared {n_cur}")
        self.schemas[ntype] = (name, out)
        self.schema_log[ntype] = ("edit", "".join(ops), bi, len(base))
        return self.schemas[ntype]

    # -- nodes ---------------------------------------------------------------
    def _read_node(self, r, ntype, flagged=False):
        """One node.  In delta files every pointer value is followed by a flag byte
        (1 = reference to another tracked node, 0 = owned sub-data such as knots,
        NURBS data or attribute values); pointers then come back as (index, flag)."""
        off = r.p - 2
        name, fields = self._schema_for(ntype, r)
        var = None
        if any(f.n_elts == 1 for f in fields):
            var = r.i32()
        index = r.ptr()
        vals = {}

        def val(t):
            if flagged and t == "h":
                # delta records hold the hvec as in memory: position, the parameters on the
                # two surfaces, the tangent and one more double (11 in all); keep the position
                v = tuple(r.f64() for _ in range(11))
                return v[:3]
            v = _val(r, t)
            if flagged and t == "p":
                return (v, r.u8())
            return v

        for f in fields:
            if not f.xmt:
                continue
            if f.n_elts == 0:
                vals[f.name] = val(f.type)
            elif f.n_elts == 1:
                if f.type == "c":
                    vals[f.name] = r.raw(var).decode("latin-1")
                else:
                    vals[f.name] = [val(f.type) for _ in range(var)]
            else:
                vals[f.name] = [val(f.type) for _ in range(f.n_elts)]
        if self.userfield_size:
            vals["_userfield"] = [r.i32() for _ in range(self.userfield_size)]
        return Node(ntype, name, index, vals, off)

    def _parse_nodes(self, r):
        while True:
            ntype = r.i16()
            if ntype == 1:
                self.terminator_index = r.ptr()  # always 0
                break
            n = self._read_node(r, ntype)
            self.nodes[n.index] = n
            self.order.append(n.index)
        self.end = r.p

    # -- deltas (reverse engineered, not in the public reference) --------------
    def _special(self, r, ntype):
        """Node types 3 and 4 exist only in delta files.  They are part of the base
        schema, so they are always announced with the 0xFF 'unchanged' flag; their
        layout was inferred from the samples."""
        if ntype not in self.schemas:
            flag = r.u8()
            if flag != 0xFF:
                raise XTError(f"delta node type {ntype}: unexpected schema flag {flag}")
            self.schemas[ntype] = ({3: "DELTA_ROOT", 4: "PMARK"}[ntype], [])
            self.schema_log[ntype] = ("same",)
        if ntype == 3:
            return Node(3, "DELTA_ROOT", r.ptr(), {"current_pmark": r.ptr(), "highest_id": r.i32()}, r.p)
        return Node(4, "PMARK", r.ptr(), {
            "previous": r.ptr(), "next": r.ptr(), "branch": r.ptr(), "ptr4": r.ptr(),
            "n_created": r.i32(), "n_deleted": r.i32(), "count2": r.i32(), "count3": r.i32(),
            "flag": r.u8(), "id": r.i32()}, r.p)

    def _parse_deltas(self, r):
        self.pmarks = []
        t = r.i16()
        if t != 3:
            raise XTError(f"delta file must start with node type 3, got {t}")
        self.delta_root = self._special(r, 3)
        while True:
            t = r.i16()
            if t == 1:
                self.terminator_index = r.ptr()
                break
            if t != 4:
                raise XTError(f"expected PMARK (4) at {r.p - 2}, got {t}")
            pm = self._special(r, 4)
            pm.fields["record"] = None
            # a pmark carries an undo record unless it is immediately followed by
            # another pmark or by the file terminator (which is the last 4 bytes)
            nxt = r.b[r.p:r.p + 2]
            if not (nxt == b"\0\4" or r.p + 4 == len(r.b)):
                deleted = []                       # full images of nodes to recreate
                while True:
                    t = r.i16()
                    if t == 1:
                        r.ptr()
                        break
                    deleted.append(self._read_node(r, t, flagged=True))
                created = []                       # (index, type) of nodes to destroy
                while True:
                    i = r.ptr()
                    if i == 0:
                        break
                    created.append((i, r.i16()))
                modified = [self._read_node(r, r.i16(), flagged=True) for _ in range(r.i32())]
                t = r.i16()
                if t != 1 or r.ptr() != 0:
                    raise XTError(f"pmark record not terminated at {r.p}")
                pm.fields["record"] = {"deleted": deleted, "created": created, "modified": modified}
            self.pmarks.append(pm)
        self.end = r.p

    # -- helpers -------------------------------------------------------------
    def of_type(self, name):
        return [self.nodes[i] for i in self.order if self.nodes[i].name == name]

    def deref(self, i):
        return self.nodes.get(i)


def _jsonable(v):
    if isinstance(v, Node):
        return {"type": v.name, "type_id": v.type, "index": v.index,
                "fields": {k: _jsonable(x) for k, x in v.fields.items()}}
    if isinstance(v, (list, tuple)):
        return [_jsonable(x) for x in v]
    if isinstance(v, dict):
        return {k: _jsonable(x) for k, x in v.items()}
    if isinstance(v, float) and v == NULL_REAL:
        return None
    return v


def to_json(x):
    out = {"kind": x.kind, "modeller": x.modeller, "schema": x.schema_key,
           "schemas": {str(t): {"name": n, "how": x.schema_log.get(t, ("base",))[0],
                                "fields": [repr(f) for f in fl]}
                       for t, (n, fl) in sorted(x.schemas.items())}}
    if x.kind == "deltas":
        out["root"] = _jsonable(x.delta_root)
        out["pmarks"] = [_jsonable(p) for p in x.pmarks]
    else:
        out["nodes"] = [_jsonable(x.nodes[i]) for i in x.order]
    return out


def main():
    path = sys.argv[1]
    data = open(path, "rb").read()
    x = XTFile(data)
    if "--json" in sys.argv:
        json.dump(to_json(x), sys.stdout, indent=1)
        return
    print(x.kind, x.modeller, x.schema_key, "maxtype", x.max_node_type, "userfield", x.userfield_size)
    print("consumed", x.end, "of", len(data))
    if x.kind == "deltas":
        print(x.delta_root)
        for p in x.pmarks:
            rec = p["record"]
            f = {k: v for k, v in p.fields.items() if k != "record"}
            print(" PMARK", p.index, f, None if rec is None else
                  {k: len(v) for k, v in rec.items()})
    else:
        counts = {}
        for i in x.order:
            counts[x.nodes[i].name] = counts.get(x.nodes[i].name, 0) + 1
        print("nodes", len(x.nodes), counts)
    if "--schema" in sys.argv:
        for t, (n, f) in sorted(x.schemas.items()):
            print(t, n, x.schema_log.get(t), f)
    if "--nodes" in sys.argv:
        for i in x.order:
            print(x.nodes[i])


if __name__ == "__main__":
    main()
