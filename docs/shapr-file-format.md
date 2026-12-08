# The Shapr3D `.shapr` file format

A reverse-engineered description of the native Shapr3D project file, written for
interoperability (importing the complete design — parametric history, sketches,
exact B-rep geometry, names, folders, materials and drawings — rather than the
lossy STEP/3MF exports).

**Sources.** Three sample projects (`Baby Ballard Cake Pop`, `Circular saw
guide`, `Shed storage`), each with the `.step` and `.3mf` that Shapr3D exported
from the same state. Every claim below was checked against those files. Where
something is an inference rather than an observation it is marked
**(inferred)**; where a value was never seen in the samples it is marked
**(unobserved)**. The writer versions seen are Shapr3D 26.180 (STEP header),
workspace schema 272, history version 102, Parasolid 38.0.198 → 39.0.161,
D-Cubed DCM 79.0.0.

**Units.** Everything in the file is SI: lengths in **metres**, angles in
**radians**. (STEP/3MF exports are in millimetres; multiply by 1000.)

---

## 1. Layering at a glance

```
foo.shapr                         ZIP archive (deflate)
├── .metadata                     JSON: cloud project id + revision
├── workspace                     SQLite 3 database  ◄── everything that matters
│   ├── Settings                    versions, timestamps, UI state (text/JSON)
│   ├── HistoryTreeNodes            parametric feature timeline (MessagePack)
│   ├── PersistedCalls              cached result of every feature (MessagePack)
│   ├── HistoryNames …              persistent topological naming (JSON)
│   ├── Sketch* / Constraint* …     2-D sketches + constraints (JSON)
│   ├── BodyRevisionBlocks          exact B-rep: Parasolid partition transmit (binary XT)
│   ├── BodyRevisionDeltas          Parasolid partition deltas (rollback)
│   ├── HistoryImportedPrototypes   imported/unlinked bodies: Parasolid body transmit
│   ├── Metadata / MetadataAssignments   body names, material assignment
│   ├── Material* / VisualEnvironment* / Decal*   appearance
│   ├── HistoryFolders              Items-panel folder tree (JSON)
│   ├── Drawings / Paperspace*      2-D drawings (MessagePack)
│   └── CDC_*                       change-data-capture for cloud sync
└── drawings/<ResourceID>[_dark].png   128×128 drawing thumbnails (only if drawings exist)
```

The design has two complementary representations, and an importer can use either
or both:

1. **The evaluated model** — exact boundary-representation solids stored as
   Siemens **Parasolid** binary transmit data (§9). This is what STEP is
   generated from and is sufficient on its own for a faithful geometry import.
2. **The recipe** — the feature history (§5), sketches (§8) and persistent names
   (§7) that Shapr3D replays through Parasolid and the D-Cubed 2D DCM sketch
   solver to regenerate (1). Needed only if you want an editable, parametric
   import.

Where to start: §13 (finding the live bodies and their names/materials/folders)
and §14 (import recipe). §15 answers whether decoding `.shapr` is worth it
compared with STEP/3MF. Reference tools are in `tools/` (Appendix A).

---

## 2. The ZIP container

Standard ZIP, entries stored with deflate, "version made by" 0.0, no archive
comment, no encryption. Entry order observed: `workspace`, then any
`drawings/*.png`, then `.metadata`. Timestamps are the save time.

| Entry | Content |
|---|---|
| `workspace` | SQLite 3 database (the whole design). 0.8–4 MB uncompressed in the samples, compresses ~80 %. |
| `.metadata` | One-line JSON, e.g. `{"remoteID":"00000000-0000-0000-0000-000000000000","revisionID":4,"changeSeqNo":0}`. `remoteID` = Shapr3D cloud project UUID, `revisionID` = cloud revision counter, `changeSeqNo` mirrors `CDC_Metadata.ChangeSeqNo`. Not needed for import. |
| `drawings/<ResourceID>.png`, `drawings/<ResourceID>_dark.png` | 128×128 RGB thumbnails of a drawing sheet (light and dark UI theme). `<ResourceID>` = `Drawings.ResourceID`. |

No model thumbnail, no mesh cache and no tessellation is stored: the displayed
mesh is regenerated from the Parasolid data on load.

To read: unzip `workspace` to a temporary file and open it with any SQLite
library. Open it **read-only** — the database header says WAL journal mode
(header bytes 18–19 = `02 02`), the zip never contains a `-wal` file (it is
checkpointed before saving), and a read-write open would create one.

---

## 3. The `workspace` SQLite database — conventions

* SQLite 3.53.1 writer, page size 4096, UTF-8, `journal_mode=wal`,
  `user_version=0`, `application_id=0`. 66 user tables in every sample
  (identical schema across all three files, including the oldest one, which was
  created by an earlier Shapr3D and has been migrated) plus 3 `CDC_*` tables.
  All tables are present even when empty; an importer should treat missing tables
  as empty for forward-compatibility.
* Column types are mostly `INTEGER`, `DOUBLE`, `BOOL` (0/1), `VARCHAR`/`TEXT`
  and `BLOB`. **"BLOB" columns hold one of five encodings**; the encoding is
  fixed per column:

| Encoding | Recognise by | Used in |
|---|---|---|
| UTF-8 text | plain ASCII | `Settings.SettingName`, all `…Name`, `FolderName`, 32-hex-char IDs |
| JSON | `{` or `[` | sketches, constraints, `HistoryNames`, folders, `Metadata.Data` … |
| MessagePack | first byte `0x90–0x9F`/`0xDC` etc. | `HistoryTreeNodes`, `PersistedCalls`, material/visual-environment properties, imported-body transforms, all `Paperspace*` geometry |
| Parasolid binary transmit | starts `50 53 00 00 00` (`PS\0\0\0`) | `BodyRevisionBlocks`, `BodyRevisionDeltas`, `HistoryImportedPrototypes` |
| PNG | `89 50 4E 47` | (`Images`, `MaterialTextures`, `Decals` — unobserved, inferred from names) |

* **32-hex-character IDs** (`ConstraintID`, `SymbolID`, `FolderID`, `ShapeID`
  …) are random 128-bit identifiers stored as lowercase hex *text* in a BLOB
  column, e.g. `7ffbebd4a23223fbffac9529b27fd762`.
* **Integer IDs** are allocated from a single per-document counter shared by
  many tables (history tree node IDs, sketch curve IDs, drawing object IDs …),
  so IDs are unique across those tables but not dense.
* Timestamps: `Settings` uses ISO-8601 UTC strings; `Drawings.Created/LastChanged`
  are Unix epoch seconds as `DOUBLE`.

The MessagePack used is standard (big-endian; `fixarray`, `array16`,
`float32`/`float64`, `uint8/16/32`, `fixstr`, `true/false/nil`). No extension
types and almost no maps occur — structures are encoded as **positional
arrays**, so field meaning comes from position (documented below). A
dependency-free decoder is in `tools/mp.py`.

---

## 4. `Settings`

Key/value table: `SettingName` (text in a BLOB), `SettingValue` (BLOB; small
integers are stored as SQLite *integers*, the rest as text/JSON).

| SettingName | Example | Meaning |
|---|---|---|
| `WorkspaceSchemaVersion` | `272` | Version of this SQLite schema. Gate your importer on it. |
| `SchemaVersion` | `311000` | App data-model version. |
| `HistoryVersion` | `102` | Version of the history-tree encoding (cf. per-node version 77/78 in §5). |
| `CurrentVisualEnvironmentInstanceID` | `1` | → `VisualEnvironmentInstances.InstanceID`. |
| `CurrentVisualEnvironmentGroundPlaneType` | `1` | Viewport ground plane style. |
| `CurrentVisualEnvironmentObjectShadowEnabled` | `1` | Viewport shadows. |
| `IsolationSettings` | `{"isIsolating":false}` | UI isolate mode. |
| `HistorySuppressedNodes` | `{"nodes":[]}` | History node IDs that are **suppressed** (skipped on replay). An importer replaying history must honour this. |
| `HistoryIsolateSessionNodes` | `{"nodes":[]}` | UI state. |
| `UISerialization` | empty | UI state. |
| `Persistence_CommitHash` | 40-hex git SHA | Build that last *saved* the file. |
| `Persistence_ProjectVersion` | `260000` | App version that saved (26.0.000 style). |
| `Persistence_SaveTimestamp` | `2026-04-17T08:41:03Z` | |
| `Create_ParasolidVersion` / `Latest_ParasolidVersion` | `38.0.198` / `39.0.161` | Parasolid kernel at creation / latest open. The transmit data's schema is the *creation* one (§9). |
| `Create_DCMVersion` / `Latest_DCMVersion` | `79.0.0` | Siemens D-Cubed 2D DCM (sketch constraint solver) version. |
| `Create_Date`, `Latest_Date`, `Create_CommitHash`, `Latest_CommitHash` | | Provenance. |
| `ProjectStateNonce` | UUID | Changes on every save (cache invalidation). |

---

## 5. The parametric history: `HistoryTreeNodes`

```sql
HistoryTreeNodes(HistoryTreeNodeID INTEGER PK, HistoryTreeNodeType BIGINT, Properties BLOB /*MessagePack*/)
```

The timeline is a tree of nodes with four types:

| Type | Role | `Properties` (MessagePack array) |
|---|---|---|
| 0 | **Root** (exactly one) | `["<root>", [childNodeID, …]]` — the children, **in timeline order**, are the features. |
| 2 | **Feature / operation** | `[versionA, versionB, displayName, operationType, [paramNodeID, …]]` |
| 3 | **Parameter value** | `[[typedValue]]` — a one-element array holding one typed value (outer array allows multi-valued params; only length 1 observed) |
| 1 | **Placeholder parameter** | `[[]]` — empty; occurs only as parameter 2 of `MaterializeSketchPlane` (inferred: reserved slot for sketch contents, which live in the sketch tables instead) |

`versionA`/`versionB` are equal and are the encoding version of that feature:
`77` for features created by older builds (most of *Shed storage*), `78` for newer
ones. Both versions decode identically in the samples.

`displayName` is the user-visible name ("Extrusion 03", "Movement/Rotation 12",
"Unlinked Copy 01"); `operationType` is the internal operation name
(`Extrude`, `Transform`, `MaterializeImportedBodies`). **Parameters are
positional**: the meaning of the *n*th child depends only on `operationType`.

Example (Circular saw guide, node 2323, hex → decoded):

```
95 4E 4E AC "Extrusion 01" A7 "Extrude" 9F CD091A CD091B … CD9258
[78, 78, "Extrusion 01", "Extrude", [2330, 2331, 2332, 2333, 2334, 2336, 2337, 2335,
                                     2338, 2339, 2340, 2341, 2342, 2343, 37464]]
```

Note the parameter list order is *not* ID order (2336 before 2335): always use
the list order, never sort.

### 5.1 Typed values

Every parameter is a small array `[tag]` or `[tag, payload]`:

| Tag | Type | Payload | Example |
|---|---|---|---|
| 0 | null / not set | — | `[0]` |
| 1 | bool | `true`/`false` | `[1, false]` |
| 2 | int / enum | integer | `[2, 3]` |
| 4 | struct | flat array alternating `key, [typedValue]` | `[4, ["coordinates", [[5,[0,0,1]]], "type", [[2,0]]]]` |
| 5 | 3-vector | `[x, y, z]` float64 | `[5, [0.0, 0.35, 0.0]]` |
| 7 | **name reference** | `HistoryNames.NameID` (§7) — how features refer to faces/edges/bodies/sketch regions | `[7, 18]` |
| 9 | list | array of `[typedValue]` (each element wrapped in its own one-element array) | `[9, [[[7, 545]], [[7, 546]]]]` |
| 10 | sketch reference | `SketchControllers.SketchID` | `[10, 1]` |
| 11 | imported body reference | `HistoryImportedBodies.ImportedBodyID` | `[11, 0]` |
| 12 | quantity | `[[dimension, 1], value]`: dimension 1 = length (m), 2 = angle (rad) | `[12, [[1, 1], 0.005]]` = 5 mm |

Tags 3, 6 and 8 were not observed. Struct keys observed: `type`, `coordinates`,
`axis`, `center`, `referenceDirection`, `position`, `topologiesArray`,
`facesArray`, `face`, `edge`, `pointDerivedData`, `pointDerivedType`,
`relativePosition`.

### 5.2 Operation catalogue

Operations seen in the samples, their parameter positions, and observed values.
Meaning of each slot is derived from comparing values with the resulting
geometry and the PersistedCalls; confidence is noted.

**`MaterializeSketchPlane`** — a sketch (4 params)

| # | Value | Meaning |
|---|---|---|
| 0 | `[10, sketchID]` | The sketch (→ `SketchControllers`, §8). |
| 1 | `[7, name]` or `[0]` | Planar face / datum the sketch is attached to. `[0]` = free plane, use the plane stored in `SketchControllers`. Datum names chain down to type-16 names (`{"kind":0..3}` = built-in origin planes, inferred). |
| 2 | type-1 placeholder | — |
| 3 | `[9, [...]]` | Extra referenced topology (projected edges), usually empty. |

A sketch feature produces no solid; it fixes where the sketch sits in the
timeline (which faces it can reference).

**`Extrude`** (15 params)

| # | Observed | Meaning |
|---|---|---|
| 0 | list of names | Profiles: sketch regions (name types 19→3) or planar faces to extrude. **(verified)** |
| 1 | length | Distance (signed; negative = opposite to sketch normal). **(verified against STEP)** |
| 2 | angle, always 0 | Draft/taper angle **(inferred)** |
| 3 | list of names | "Up to" target face or vertex. **Only used when param 4 is 1**: a feature switched back to a distance keeps its old target here (Drone Extrusion 19). **(verified)** |
| 4 | enum 0/1 | Extent type: 0 = distance, 1 = up to the param-3 target. **(verified)** |
| 5 | enum 0/1/3 | **Boolean mode**: 0 = new body, 1 = union with targets, 3 = subtract from targets (all 3 cuts have negative distance; 2 = intersect, unobserved). **(verified by result bodies)** |
| 6 | list of names | Target bodies for the boolean (empty when mode 0). |
| 7, 8 | false | Symmetric / thin-wall flags **(inferred)** |
| 9 | enum 0/1 | Second side: 1 = two sides. With param 13 zero the second side mirrors the first, so the extrusion spans twice param 1, centred on the sketch (seven Dashboard extrusions). **(verified by result bodies)** |
| 10, 11 | enum, length | Start: param 10 = 1 starts the extrusion param 11 along the sketch normal from the sketch plane (Drone Extrusion 19: start 9 mm, distance 5 mm, result 9–14 mm). **(verified)** |
| 13 | length | Second side's own distance (always 0 in the samples) **(inferred)** |
| 12, 14 | null | Optional references **(inferred)** |

**`Fillet`** (9 params): 0 = edges (list of names); 3 = radius; 1, 2, 5, 8 =
enums (0); 6 = `true` (tangent-chain propagation, inferred); 7 = `false`;
4 = null.

**`Chamfer`** (7 params): 0 = edges; 1, 2 = names of the two faces defining which
side the distances apply to; 3 = distance; 4 = null (second distance /
angle, inferred); 5 = `true`; 6 = enum 0 (equal-distance type, inferred).

**`OffsetFace`** (5 params): 0 = faces; 1 = offset distance; 2, 3 = enums
(0/0 for a simple offset, 1/3 when param 4 holds a reference); 4 = reference face
list (offset "to" a face, inferred).

**`ReplaceFace`** (3 params): 0 = faces to replace; 1 = replacement face name;
2 = bool (keep/extend option).

**`Delete`** (1 param): 0 = bodies or faces to delete.

**`Transform`** — "Movement/Rotation" (6 params)

| # | Meaning |
|---|---|
| 0 | Bodies to move (list of names). |
| 1, 2 | Extra selections (sketches/points), usually empty. |
| 3 | **From** frame (struct) |
| 4 | **To** frame (struct) |
| 5 | bool **copy** — `true` keeps the original and creates a moved copy ("Body 88 (n)" duplicates in *Shed storage*). |

The rigid transform is the one mapping frame 3 onto frame 4. A frame struct is
`{axis, center, referenceDirection}`, each a struct with a `type` enum and a
payload:

| Sub-struct `type` | Payload | Meaning |
|---|---|---|
| 0 | `coordinates` (vec) | Explicit direction |
| 1 | `pointDerivedData {face, pointDerivedType}` | Direction derived from a face (normal) |
| 3 | `position` (vec) | Explicit point |
| 5 | `coordinates` | Explicit direction (alignment target) |
| 9 | `edge` (name) | Point derived from an edge |
| 10 | `face` (name) | Point derived from a face (centre) |
| 11 | `position` | Explicit point (alignment target) |
| 12 | `topologiesArray` (names) | Centre of the selection's bounding box (inferred) |

**`Align`** (5 params): 0 = bodies; 1 = from frame; 2 = to frame; 3 = null;
4 = optional extra frame (offset). Same frame structs as `Transform`.

**`MaterializeImportedBodies`** — "Unlinked Copy" (1 param): 0 = `[9, [[[11,
importedBodyID]]]]`. Instantiates a body stored in `HistoryImportedPrototypes`
(§9; a single-body Parasolid "part" transmit) — this is how geometry pasted/imported from another project or a STEP
file enters the history without its own recipe.

Not represented in the samples (but certainly existing in the app): revolve,
sweep, loft, shell, boolean as a standalone feature, split, pattern, mirror,
scale, mesh import. They follow the same node layout; their parameter slots
would need fresh samples to map.

### 5.3 Replay semantics

Replaying the root's children in order, skipping IDs in
`HistorySuppressedNodes`, reproduces the model. Each feature's selections are
names (§7) resolved against the model state *before* that feature. Because the
cached result of each feature is stored (§6) and the final geometry is stored
(§9), an importer that only wants geometry **does not need to replay anything**.

---

## 6. `PersistedCalls` — cached feature results

```sql
PersistedCalls(RowID PK, CallKey BLOB UNIQUE /*msgpack*/, CallData BLOB /*msgpack*/)
```

* `CallKey` = `[historyTreeNodeID, [entropy…]]`. A feature makes one or more
  modelling *calls*; `entropy` disambiguates them. An `Extrude` in mode 0 makes
  one call (`[0]`); in union/subtract mode it makes two — `[0]` builds the tool
  body, `[1]` performs the boolean. A `Transform` makes three.
* `CallData` = `[0, [0], [success, payload], [false], [false], [false]]`. For a
  sketch feature `success` is `false` and there is no payload. `Transform` calls
  `[0]` and `[1]` evaluate the from/to frames (`CallData[1] = [5, [[origin],[z],[x]]]`);
  call `[2]` moves the bodies and its payload starts with `[[0, [16 floats]]]`, the
  4×4 transform matrix in column-major order (translation in elements 12–14, metres).
  A move of a construction plane is different: `CallData[2]` is empty and the matrix
  is in `CallData[3]`, as `[true, [[16 floats], [[242, [false], [true, 0]]]]]`.

Payload of a solid-producing call: `[[sketchFrames…], [[partitionID, result]],
[[i, 0, [false]]]]`:

* `sketchFrames`: for extrusions, the two profile frames
  `[1, [[origin], [normal], [xDir]]]` at start and end of the extrusion (metres).
* `partitionID`: the `BodyRevisionBlocks.PartitionID` the call wrote into (§9.7).
  A call can list several partitions (a boolean lists the target *and* the tool).
  Each partition entry is `[ok, result]`; `[false]` alone means "listed but no
  result recorded" and must be skipped.
  E.g. Circular saw guide: Extrusion 01 → partition 0; Extrusion 02 call 0 →
  partition 8 (tool body), call 1 → partition 0 (boolean result).
* `result[0..1]` = `[true, pmarkBefore]`, `[true, pmarkAfter]` — the Parasolid
  partition marks (§9.6) around the call. **`[false]` in the second slot means the
  call left no body in that partition** (a tool body consumed by a boolean, or a
  deleted body). This is how live bodies are found (§13).
* `result = [true, [[true, pmarkBefore], [true, pmarkAfter], [createdTags…],
  [createdNameIDs…], count, [[kind, [], [tags…]], …], [mapping…]]]` — the
  **bridge between Parasolid and persistent names**: Parasolid entity tags of the
  created faces/edges/bodies (e.g. `[0, 94, 92, 90, 88, 1, 50]`) paired position-
  by-position with the `HistoryNames.NameID`s minted for them (e.g.
  `[19, 21, 23, 25, 27, 28, 29]`). The tags are Parasolid **`node_id`s** (§9.5);
  `0` denotes the body itself, so the NameID paired with tag 0 is the body's
  generated name. The trailing mapping
  `[[newTag, [sourceTags], [[1,[oldTag]]]], …]` records which pre-existing
  entities each result entity descends from (Parasolid "tracking").
  `sourceTags` are in the entry's own partition. In `[k, [oldTags]]`, `k` is an
  index into the partitions the same call writes (its entries, in order, the
  entry itself included), continued by those written by earlier calls of the
  same feature and then by the feature's input bodies that the call reads
  without changing (an Extrude's join takes the tool's faces with `k = 0`, the
  tool partition's entry; a Mirror copy's faces come from `k = 1`, the mirrored
  body, which has no entry in the call). When a call reads several input bodies,
  they are not numbered in parameter order: in the Drone sample they run in
  descending partition ID, in the Dashboard sample in no order we can derive, so
  the converter matches each `k` to the input whose entities have the same kind
  and surface type. A source in a partition the call leaves unchanged is
  *copied*: the copy (a mirror or pattern instance) gets names of its own (the
  entry's created names), and existing names stay with the original only.
  [verified on Mirror, Subtract and Union in Shapr3D's own sample models]
- **Boolean results in new partitions.** A boolean can write its result to a
  partition that did not exist before and drop the input's. In the Drone sample,
  Boolean 07 moves its target from partition 2373 to 2338 and its tool from 2348
  to 2372. The input's own body name, resolved after the call, says which new
  partition carries which input.
- **Every body in one slot.** Newer Union features leave parameters 0 and 1 (target,
  tools) empty and list all the bodies in parameter 6. The target is the one whose
  partition the call writes and keeps (its entry's `after` is not `[false]`).

- **Stale generated names.** A feature that is evaluated again (its sketch was
  edited) mints new generated names; references made before still use the old
  ones, which then have no `PersistedCalls` entry. Such a name is matched to the
  current name with the same `callKey` and qualifier whose `sourceTopologyNames`
  are made from the same sketch curves.
- **Body edges in sketch regions.** A region (type 3) may name a body edge (type 7)
  among its fins: Shapr3D cuts a sketch's regions with model edges that lie in
  the sketch plane. One edge name can stand for several pieces of one curve (the
  edge was split), and then the region lists it once per piece: which piece each
  fin means follows from where the fin before it ends.
- **Stale regions.** A feature can keep a region name from before its sketch was
  edited, and that region can name a curve the edit deleted (no `SketchCurves`
  row). Shapr3D still extrudes the area: the region's remaining curves bound it,
  with the deleted curve's gap closed by the curves around it now.

For an importer this table is optional; it is what lets Shapr3D re-attach names
to geometry without a full regeneration.

---

## 7. Persistent topological naming

Features never store raw face/edge indices. They store **names** — rows in
`HistoryNames` — which describe *how* a topological entity came to exist, so the
reference survives upstream edits.

```sql
HistoryNames(NameID INTEGER PK, Type INT, Data BLOB /*JSON*/, Version INT /* 77/78 */)
HistoryNameAnchoringPoints(AnchoredNameID PK → HistoryNames, HistoryTreeNodeID)
HistoryMissingNamedTopologies(HistoryTreeNodeID, NameID, BodyData /*Parasolid*/)   -- empty in samples
```

### 7.1 Name types

| Type | JSON | Meaning |
|---|---|---|
| 0 | `{"callKey":{"nodeID":2323,"entropy":[0]},"qualifier":q,"sourceTopologyNames":[…]}` | **Generated** entity: created by call `callKey`, from the listed source names. For Extrude, `qualifier` 0 = side face (from a profile edge), 1 = end cap, 4 = the body (2/3 inferred: start cap / lateral edge). |
| 1 | `{"callKeyPrefix":{"nodeID":…,"entropyPrefix":[]},"qualifier":q}` | Wildcard: "whatever call(s) of node N produced, with qualifier q" — used e.g. for "the body made by Extrusion 01" as a boolean target. |
| 2 | `{"curveID":2199}` | A sketch curve (→ `SketchCurves.CurveID`). |
| 3 | `{"fins":[{"originalEdgesWithSense":[{"originalEdgeOrCurve":12,"sense":true,"startParam":null,"endParam":null}, …]}, …], "finsOfInnerLoops":[…]}` | A **sketch region** (closed profile), as an ordered loop of sketch curves/edges with orientation; inner loops = holes. |
| 4 | `{"filling":16,"fin":{…}}` | One boundary segment of region `filling`. |
| 5 | `{"originals":[19,56,156]}` | Merge of several originals (a body after booleans). |
| 6 | `{"originals":[28]}` | Same entity carried through a modifying feature. |
| 7 | `{"originals":[],"neighborFaceOriginals0":[27],"neighborFaceOriginals1":[28]}` | **Edge** named by its two adjacent faces. |
| 8 | `{"weakName":n,"faceNames":[…]}` | **Body** named by a weak name, or failing that by its faces: the body most of the listed faces lie on. |
| 9 | `{"weakName":34,"corners":[[73,79],…],"unsortedEdges":[],"parentBodyName":80,"originalCenterOfGravity":null}` | Face named by its corner edge-pairs within a body (fallback "weak" name). |
| 10 | `{"weakName":78,"fins":[{"originalFace":34,"nextFinEdge":83,"prevFinEdge":77},…],"parentBodyName":80,…}` | Edge named by its fins' faces and neighbouring edges. |
| 11 | `{"bodyID":0,"identifier":94}` | Entity inside an imported body, by Parasolid entity identifier (`null` = the body itself). |
| 13 | `{"originals":[],"neighborEdges":[],"neighborFaces":[106,109,110]}` | **Vertex** named by adjacent faces. |
| 16 | `{"kind":3}` | Built-in datum: kind 3/4/5 = the XY/XZ/YZ planes (verified against sketch normals Z/Y/X); 0/1/2 = the X/Y/Z axes (inferred). User construction planes and axes are instead partitions of their own (a sheet), named like any other face. |
| 17 | `{"sketchPlaneID":3,"sourceTopologyNames":[175]}` | Sketch plane derived from topology. |
| 18 | `{"callKey":{…},"nameToAnchor":30}` | **Anchored name**: a stable identity for a body (or other object) that survives later edits; `HistoryNameAnchoringPoints` records the feature node that anchored it. Body-level metadata (name, material) is attached to type-18 names. |
| 19 | `{"wrappedName":1,"kind":k}` | Selection wrapper around another name; k=0 region/face, k=1 plane/face use, k=2 other (inferred). Wrappers nest: a region can sit two deep. |
| 20 | `{"weakName":n,…,"localCenters":[{"centerOfBBox":{…}}]}` | A piece of a region that later curves cut up, with the centre of its bounding box. |
| 21 | `{"sketchPlaneID":0,"sourceTopologyName":4}` | Sketch curve projected from model topology ("managed" curve). |
| 24 | `{"sketchPlaneID":0,"standalonePointID":382}` | Standalone sketch point. |
| 25 | `{"curveName":38,"pointKind":1,"splineInnerPointIndex":0}` | Point on a sketch curve: kind 0 = start, 1 = end (inferred), spline control point by index. |

Types 12, 14, 15, 22, 23 were not observed.

Resolving a name to geometry means walking this graph down to sketch curves
and generated entities and matching against the `PersistedCalls` tag↔name
tables. An importer that only needs geometry can ignore all of this; one that
wants editable features must reimplement it (or convert names to explicit
selections at import time using the stored PersistedCalls mapping).

---

## 8. Sketches

Sketches are 2-D, solved by **Siemens D-Cubed 2D DCM**; the tables are close to a
DCM model dump. Coordinates are sketch-plane `(x, y)` in metres.

### 8.1 `SketchControllers` — one row per sketch

| Column | Meaning |
|---|---|
| `SketchID` | Referenced by `[10, id]` in history and by every sketch table. |
| `Name` | "Sketch 01" (text in BLOB). |
| `IsHidden` | Visibility. |
| `OrderInList` | UI order (0 in samples). |
| `PlaneCenter{X,Y,Z}` | Plane origin, world metres. |
| `PlaneNorm{X,Y,Z}` | Plane normal (= sketch +Z). |
| `PlaneUDir{X,Y,Z}` | Sketch +X axis in world. Sketch +Y = normal × U. |

World point of sketch point (x, y) = `Center + x·U + y·(N×U)`. Verified: the
saw guide's Sketch 02 sits at z = 0.005, the top cap of Extrusion 01.

### 8.2 `SketchCurves`

```sql
SketchCurves(CurveID PK, SketchID, Data JSON, IsMissingReference BOOL, ManagedCurveType INT NULL)
```

`Data.type`:

* **0 — line segment**
  `{"type":0,"start":{"id":1,"x":0.0,"y":0.0},"end":{"id":2,"x":0.031,"y":0.0},"isDirectionFlipped":false}`
  Endpoint `id`s are sketch-local **point IDs**; coincident points have
  different IDs and are tied together by `ConstraintPointProperties` groups.
* **3 — NURBS spline**
  `{"type":3,"controlPoints":[{"id":1,"x":…,"y":…},…],"knots":[0.0,0.294…,1.0],"multiplicities":[3,2,2,2,2,2,3],"weights":[],"degree":2,"periodic":false}`
  Knots are given as distinct values + multiplicities (expand for a full knot
  vector: here 13 control points, degree 2 → 16 knots). Empty `weights` =
  non-rational.
* Types 1, 2 (presumably circle and arc) and ellipse/conic types were
  **unobserved** — none of the samples' sketches contain circles.

`ManagedCurveType` non-null marks a curve that Shapr3D generates rather than the
user drew (projected edges/axes, inferred; values 0, 1, 3 seen). Example: the
saw guide's curve 385 is a "line" from (0,0) to (499.9, 0) — a projected
construction axis, not real geometry. **Skip managed curves when importing
user sketch geometry**; see `HistoryManagedSketchCurves` below.

### 8.3 Points, coincidence and constraints

| Table | Content |
|---|---|
| `ConstraintPointProperties(SketchID, Data)` | `{"locked":[pointIDs],"groups":[{"id":1,"points":[17,14],"isBroken":false},…]}` — each group is a set of **coincident** point IDs (shared vertices). `locked` = fixed points. |
| `StandaloneConstraintPoints(PointID, SketchID, Data, Type)` | Free points: `{"x":0.0,"y":0.0}`; Type 1 = sketch origin, 3 = user point (inferred). |
| `Constraints(ConstraintID hex, SketchID, Data, IsBroken)` | Dimensional/geometric constraints (below). |
| `ConstraintVisualMementos(ConstraintID, SketchID, Data)` | Label placement: `{"offsetX":…,"offsetY":-0.165,"offsetRelativeTo":[1617,1621]}`. |
| `Symbols(SymbolID hex, SketchID, Data)` | Grouped primitives: `{"type":0,"lines":[2198,2199,2200,2201],"center":{"id":21,"x":…,"y":…},"subtype":0}` = a **rectangle** made of four line curves; subtype 0 = centre-point rectangle, 1 = two-corner rectangle (inferred from centre values). |
| `ConstructionSketches(SketchID, ConstructionCurves)` | `{"elements":[curveIDs]}` — curves toggled to construction (not profile-forming). |
| `SketchCurveSuccessors`, `SketchPatternCurveTracking`, `BrokenCurveIDToSourceName`, `MissingReferenceNamesToCurves`, `ConstraintsToMissingReferencePoints` | Curve splitting/pattern tracking and broken-reference bookkeeping; empty in samples. |

`Constraints.Data.type` observed:

| type | JSON | Meaning |
|---|---|---|
| 3 | `{"point1":6,"point2":5,"distance":0.13,"distanceType":2}` | Point-to-point distance; `distanceType` 2 = aligned/true distance (0/1 presumably horizontal/vertical). |
| 5 | `{"curve":385,"point":2}` | Point on curve (incidence). |
| 30 | `{"offsetPairing":[{"parent":1617,"offset":1621},…],"offsetDistance":0.005,"signFlipFlags":[…],"helpPoints":[{},…]}` | Offset-curve constraint (curves offset from parents). |

Other DCM constraint types (parallel, perpendicular, tangent, radius, angle,
equal, horizontal/vertical, symmetric, fixed…) were unobserved; they will use
other `type` numbers with the same JSON style.

### 8.4 History-side sketch tables

These link sketch entities to persistent names so constraints to model
geometry survive edits:

| Table | Content |
|---|---|
| `HistoryManagedSketchCurves(NameID, SketchID, CurveType, MaterializedCurves JSON, IsConstructionSketch)` | A curve projected into the sketch from named topology; `MaterializedCurves` = `[CurveID…]` it became. |
| `HistoryManagedSketchPoints(ManagedPointID, SketchID, Type, MaterializedPointID, Data)` | Projected points, e.g. `{"faceName":515}` (face centre) or `{}`. |
| `HistorySketchConstraints(DescriptorID, SketchID, ConstraintType, MaterializedOrBrokenConstraintID, Data)` | Constraints to external references, e.g. type 8 `{"curve":{"variant":0,"value":5},"point":{"variant":0,"pointID":2},"param":null}`; → `Constraints.ConstraintID`. |
| `HistorySketchPointCoincidences(DescriptorID, SketchID, MaterializedPointID, Data)` | `{"managedPoint":6,"sketchPoints":[1]}` |
| `HistorySketchDescriptorOrder(OrderID, SketchID, ConstraintDescriptorID, PointCoincidenceDescriptorID)` | Order in which external descriptors are applied. |
| `MaterializedCurveNameToCurveID`, `MaterializedPointNameToPointID` | NameID → curve/point ID lookups. |

### 8.5 From sketch to profile

Extrude profiles are **regions** (name type 3): closed loops of sketch curves
(`originalEdgeOrCurve` = the name of a type-2 curve name or an edge), each with a
`sense`. To rebuild a profile in another CAD system: take the region's `fins`
in order, look up each `curveID`, orient by `sense`, and add
`finsOfInnerLoops` as holes; transform by the sketch plane.

---

## 9. Exact geometry: Parasolid binary transmit blobs

Every piece of B-rep geometry in a `.shapr` workspace is a **Parasolid "neutral
binary" transmit stream**, the same encoding as an `.x_b` / `.p_b` file, stored as
a SQLite BLOB. Shapr3D uses Siemens Parasolid as its modelling kernel. The
`Settings` table records the kernel versions (`Create_ParasolidVersion` 38.0.198,
`Latest_ParasolidVersion` 39.0.161), and every blob says it was written by modeller
version `3800198` with schema key `SCH_3800198_37102_13006`.

Three columns hold Parasolid data:

| Table.column | Header text | Root node | What it is |
|---|---|---|---|
| `BodyRevisionBlocks.Block` | `: TRANSMIT FILE (partition) created by modeller version 3800198` | `WORLD` (index 1) | A whole Parasolid **partition** in its current state: one or more bodies plus attribute definitions |
| `BodyRevisionDeltas.Delta` | `: TRANSMIT FILE (deltas) created by modeller version 3800198` | `DELTA_ROOT` (type 3) | The **rollback history** (pmarks plus undo records) for the partition with the same `PartitionID` |
| `HistoryImportedPrototypes.BodyData` | `: TRANSMIT FILE created by modeller version 3800198` | `BODY` (index 1) | A single **part** (body) transmit, used for imported bodies |

The public *Parasolid XT Format Reference* (Siemens, 2006, 123 pp.) documents the
partition and part encodings. It is still accurate for the parts it covers, but
modern files embed schema edits against the V13 base schema; that mechanism is
documented and is decoded below. The delta format is **not** publicly documented.
Everything about it below was reverse engineered from the 218 delta blobs in the
three samples.

Status labels used below:

- **[verified]**: the decoder consumes every byte of every sample blob under this
  rule, and the results match the STEP export.
- **[doc]**: taken from the XT Format Reference; consistent with the samples but not
  independently exercised.
- **[inferred]**: reverse engineered from the samples; consistent everywhere, but
  the meaning is a best guess.

Decoder: `tools/xt.py` (no dependencies, Python 3). `python -I xt.py blob.bin
[--schema] [--nodes] [--json]`. `tools/xtmodel.py` walks the topology into bodies.

---

### 9.1 Primitive encodings (all big-endian) [verified]

| Schema type code | Meaning | Binary encoding |
|---|---|---|
| `u` | unsigned byte / enum | 1 byte |
| `c` | char | 1 byte (ASCII). Senses are `'+'` 0x2B and `'-'` 0x2D; region type `'S'` (solid) / `'V'` (void); `'?'` = unset |
| `l` | logical | 1 byte, 0 or 1 |
| `n` | short | 2 bytes, signed |
| `w` | unicode char | 2 bytes [doc] |
| `d` | int | **4 bytes**, signed |
| `t` | tag | 4 bytes [inferred, not seen] |
| `p` | pointer (node index) | 2 or 4 bytes, see below |
| `f` | double | 8 bytes IEEE-754 |
| `i` | interval | 2 doubles (low, high) |
| `v` | vector | 3 doubles (x, y, z) |
| `b` | box | 6 doubles [doc, not seen] |
| `h` | hvec | **3 doubles** in a transmit file (only the position is transmitted). In a **delta** record it is the in-memory form, **11 doubles**: position, the parameters on the two surfaces (2 + 2), the tangent (3) and one more. [verified on Parasolid 38.1 deltas] |

**Pointer / "positive integer" encoding.** Index `n` is written as a signed short
`n+1` when `n < 32767`. Larger values are written as two shorts,
`-(n % 32767 + 1)` followed by `n / 32767` [doc; no sample exceeds 32766]. Decode:

```
r = i16(); q = 0
if r < 0: q = i16(); r = -r
n = q*32767 + r - 1
```

So `00 01` is the null pointer (0), `00 02` is index 1, `03 f8` is index 1015. The
same encoding is used for node indices and for the `n_elts` counts in embedded
schemas.

**Null values.** An unset double is `-3.14158e13` (`c2 bc 92 8f 99 6e 00 00`); an
unset integer is `-32764` [doc; the double is seen on every FACE/EDGE/VERTEX
`tolerance`]. Units are **metres** and radians. STEP exports are in millimetres, so
multiply by 1000.

**Short string** (only in schema records): 1-byte length, then the bytes, with no
terminator.

### 9.2 File header [verified]

```
50 53 00 00                    "PS\0\0"  neutral-binary magic
00 3f                          i16 length of modeller string (63)
": TRANSMIT FILE (partition) created by modeller version 3800198"
00 00 00 17                    i32 length of schema key (23)
"SCH_3800198_37102_13006"      schema key = SCH_<modeller>_<schema>_<base>
00 ef                          i16 max node type (239). Present only because the key has a
                               third number (base schema 13006 => embedded-schema format)
00 00 00 00                    i32 user-field size (always 0 here)
```

Header length is 0x63 bytes for partitions and 0x60 / 0x5d for delta and part files
(shorter modeller string). There is no `**PARASOLID…` text preamble; Shapr3D stores
the raw stream that the frustrum would write after that header.

The modeller string selects the payload type: `(partition)` gives a node stream
rooted at WORLD; `(deltas)` gives the pmark/undo format (§9.6); neither gives a part,
rooted at BODY.

### 9.3 Node stream [verified]

After the header comes an unordered sequence of nodes, ending with the terminator
`00 01 00 01` (node type 1, then index 0 in pointer encoding). Each node is:

```
i16   node type
[...] embedded-schema record (only the FIRST time this node type appears, §9.4)
i32   variable-length count (only if the node type has a variable-length field)
ptr   node index (1-based, unique in the file; index 1 is the root)
...   transmitted fields, in schema order
```

Field values use §9.1. A fixed array `x[n]` is `n` consecutive values. The
variable-length field (always the last field, `n_elts == 1`) holds `count` values;
for `c` it is a raw string of `count` bytes. A pointer that names an index not
present in the file means null [doc].

Example: the first POINT in Circular saw guide partition 8, at offset 1114:

```
00 1d                      type 29 POINT
ff                         schema record: identical to base
00 0a                      index 9
00 00 00 4f                node_id = 79
00 01                      attributes_groups = null
00 16                      owner = 21 (VERTEX)
00 17                      next = 22
00 01                      previous = null
bf b0 a3 d7 0a 3d 70 a2    x = -0.065
bf a8 10 62 4d d2 f1 b6    y = -0.047
3f 74 7a e1 47 ae 14 7b    z =  0.005
```

The next POINT omits the `ff`, because the schema is sent only once per type:
`00 1d 00 2c 00 00 00 16 …`.

Variable-length example, INT_VALUES: `00 52 | ff | 00 00 00 01 (count) | 00 79
(index 120) | 00 06 7b 3d (424765)`.

### 9.4 Embedded schema records [verified]

The field layout is not fixed. Each file describes its layout as differences from
the V13 base schema **SCH_13006**. On the first occurrence of each node type, the
following sits between the type and the count/index:

- **`ff`**: the layout is identical to the base schema.
- **`N` (byte < 0xff), then an edit script**: `N` is the number of effective fields
  in the file's schema. The script is a sequence of one-byte opcodes:
  - `C`: copy the next base field.
  - `D`: skip (delete) the next base field.
  - `I <field>`: insert a new field.
  - `A <field>`: append a new field (after the base fields are exhausted).
  - `Z`: end. Any unconsumed base fields are dropped.
- **Node type absent from the base schema**: `nfields (byte)`, `name (sstr)`,
  `description (sstr)`, then `nfields` field definitions.

A field definition is `name (sstr)`, `ptr_class (i16)`, `n_elts (ptr-encoded)`,
then `type (sstr)` only if `ptr_class == 0`, then `xmt (byte)` only if `n_elts == 1`.
A field with non-zero `ptr_class` has type `p`.

Example: the WORLD record in every partition (offset 0x66):

```
00 65 13  C C C C C C C
  I 04 "mesh"      03 ee 00 01          ptr_class 1006, scalar
  I 08 "polyline"  03 f0 00 01
  I 07 "lattice"   00 de 00 01
  C C
  I 0b "attdef_list" 00 4a 00 01
  C C
  A 10 "index_map_offset" 00 00 00 01 01 "d"   int
  A 09 "index_map" 00 52 00 01
  A 14 "schema_embedding_map" 00 52 00 01
  A 10 "mesh_offset_data" 00 ce 00 01
  Z
00 02  …fields of WORLD #1…
```

Example of a brand-new type, INTERSECTION_DATA (204), which is not in V13:

```
00 cc 02 11 "INTERSECTION_DATA" 11 "Intersection data"
   07 "uv_type" 00 00 00 01 01 "u"
   06 "values"  00 00 00 02 01 "f" 01      variable length, transmitted
00 00 00 40   count 64
02 36         index …
```

Correctness depends entirely on the **base schema**. `xt.py` hard-codes SCH_13006
(the `BASE` dict), reconstructed from the struct listings and field tables in the
XT Format Reference. Two corrections were needed: BODY has `nom_geom_state:u` after
`body_type` (it is in the reference's field table but missing from its struct
listing), and ELLIPSE has the common `sense:c` field. LINE's 6th field is
`geometric_owner`. Every type that occurs in the samples (list in §9.5) is therefore
verified by exact byte consumption. Types that never occur (TORUS, CONE,
BLENDED_EDGE, SWEPT_SURF, SPUN_SURF, OFFSET_SURF, TRIMMED_CURVE, SP_CURVE,
PE_*, ASSEMBLY, INSTANCE, TRANSFORM, GROUP, …) use the reference's layout
**unverified**. Their schema record will usually be `ff`, so a base-layout mistake
would show up as a parse failure, not as silently wrong data.

#### Schema edits seen in Shapr3D files (Parasolid 38.0)

| Type | Name | Record | Fields added vs SCH_13006 |
|---|---|---|---|
| 12 | BODY | edit | `lattice`, `mesh`, `polyline`, `boundary_lattice`, `boundary_mesh`, `boundary_polyline`, `index_map_offset:d`, `index_map`, `node_id_index_map`, `schema_embedding_map`, `child`, `lowest_node_id:d`, `mesh_offset_data`; `owner` re-declared with class 1040 |
| 19 | REGION | edit | `frame` (inserted before `type`), `owner` (appended) |
| 38 | INTERSECTION | edit | `intersection_data` → INTERSECTION_DATA |
| 41 | LIMIT | edit | `term_use:c` after `type` |
| 70 | LIST | edit | reordered: `node_id, list_type:u, notransmit:l, owner, next, previous, list_length, block_length, finger_index, finger_block, list_block` |
| 74 | POINTER_LIS_BLOCK | edit | `index_map_offset:d` after `n_entries` |
| 80 | ATTRIB_DEF | edit | `legal_owners` widened from `l[14]` to `l[17]` |
| 101 | WORLD | edit | as in the example above |
| 204 | INTERSECTION_DATA | new | `uv_type:u`, `values:f[]` |
| 3, 4 | DELTA_ROOT, PMARK | `ff` | delta-only types that exist in the base schema but are not in the reference (§9.6) |

All other types seen are `ff`: SHELL 13, FACE 14, LOOP 15, EDGE 16, FIN 17, VERTEX
18, POINT 29, LINE 30, CIRCLE 31, ELLIPSE 32, CHART 40, BSPLINE_VERTICES 45, PLANE
50, CYLINDER 51, SPHERE 53, ATT_DEF_ID 79, ATTRIBUTE 81, INT_VALUES 82, REAL_VALUES
83, CHAR_VALUES 84, B_SURFACE 124, SURFACE_DATA 125, NURBS_SURF 126, KNOT_MULT 127,
KNOT_SET 128, B_CURVE 134, CURVE_DATA 135, NURBS_CURVE 136, GEOMETRIC_OWNER 141.

### 9.5 Node field tables (as decoded from the samples)

Pointer fields are written `→TYPE`. Only nodes that occur in the samples are
listed; the rest are in the reference.

**WORLD (101)**, partition root: `assembly, attribute, body→BODY (head of body chain via BODY.next), transform, surface, curve, point, mesh, polyline, lattice, alive:l, attrib_def→ATTRIB_DEF chain, attdef_list, highest_id:d (highest pmark id), current_id:d (current pmark id), index_map_offset:d, index_map, schema_embedding_map, mesh_offset_data`

**BODY (12)**: `highest_node_id:d, attributes_groups→ATTRIBUTE, attribute_chains→LIST, lattice, surface, curve, point (construction geometry chains), mesh, polyline, key, res_size:f (1000), res_linear:f (1e-8), ref_instance, next→BODY, previous, state:u, owner→WORLD, body_type:u (1 solid, 2 wire, 3 sheet, 6 general), nom_geom_state:u, shell, boundary_lattice, boundary_surface (chain of all surfaces), boundary_curve (all curves), boundary_point (all points), boundary_mesh, boundary_polyline, region→REGION (the infinite void region first), edge, vertex, index_map_offset:d, index_map, node_id_index_map, schema_embedding_map, child, lowest_node_id:d, mesh_offset_data`

**REGION (19)**: `node_id:d, attributes_groups, body, next→REGION, previous, shell→SHELL, frame, type:c ('S' solid / 'V' void), owner`

**SHELL (13)**: `node_id, attributes_groups, body, next→SHELL, face→FACE, edge (wire edges), vertex (acorn vertices), region, front_face`

**FACE (14)**: `node_id, attributes_groups, tolerance:f, next→FACE, previous, loop→LOOP, shell, surface→surface, sense:c, next_on_surface, previous_on_surface, next_front, previous_front, front_shell`

**LOOP (15)**: `node_id, attributes_groups, fin→FIN, face, next→LOOP`

**FIN (17)** (half-edge; "halfedge" in the schema): `attributes_groups, loop, forward→FIN (next in loop), backward, vertex→VERTEX (end vertex of this fin), other→FIN (partner), edge→EDGE, curve (fin p-curve, usually null), next_at_vx, sense:c`

**EDGE (16)**: `node_id, attributes_groups, tolerance:f, fin→FIN, previous, next, curve→curve, next_on_curve, previous_on_curve, owner`

**VERTEX (18)**: `node_id, attributes_groups, fin, previous, next, point→POINT, tolerance:f, owner`

**POINT (29)**: `node_id, attributes_groups, owner, next, previous, pvec:v`

Curves share `node_id, attributes_groups, owner, next, previous, geometric_owner, sense:c`, followed by:

- **LINE (30)**: `pvec:v, direction:v`
- **CIRCLE (31)**: `centre:v, normal:v, x_axis:v, radius:f`
- **ELLIPSE (32)**: `centre:v, normal:v, x_axis:v, major_radius:f, minor_radius:f`
- **INTERSECTION (38)**: `surface:p[2], chart→CHART, start→LIMIT, end→LIMIT, intersection_data→INTERSECTION_DATA`
- **B_CURVE (134)**: `nurbs→NURBS_CURVE, data→CURVE_DATA`
- **TRIMMED_CURVE (133)**: `basis_curve, point_1:v, point_2:v, parm_1:f, parm_2:f`. The basis is a
  LINE, CIRCLE, ELLIPSE, INTERSECTION, B_CURVE or SP_CURVE; `parm_2 < parm_1` on a circle means
  the range runs on past the seam (add 2π).
- **SP_CURVE (137)**: `surface, b_curve→B_CURVE, original, tolerance_to_original:f`. A 2D
  B-curve in the surface's (u, v) space. **A tolerant edge has no curve of its own**
  (`EDGE.curve` null: about 6% of the Dashboard sample's edges); its shape is on its fins,
  as a TRIMMED_CURVE of an SP_CURVE per face. Evaluating it needs the surface's
  parameterisation (below); a fin on a BLENDED_EDGE surface can use its partner's instead.

Surfaces share the same 7-field prefix, followed by:

- **PLANE (50)**: `pvec:v, normal:v, x_axis:v`
- **CYLINDER (51)**: `pvec:v, axis:v, radius:f, x_axis:v`
- **CONE (52)**: `pvec:v, axis:v, radius:f, sin_half_angle:f, cos_half_angle:f, x_axis:v`
- **SPHERE (53)**: `centre:v, radius:f, axis:v, x_axis:v`
- **TORUS (54)**: `centre:v, axis:v, major_radius:f, minor_radius:f, x_axis:v`
- **B_SURFACE (124)**: `nurbs→NURBS_SURF, data→SURFACE_DATA`. Poles are stored u-major
  (index `i_u · n_v + i_v`).

Surface parameterisations, with Y = axis × X (for a plane, Y = normal × X) [verified: SP_CURVE
ends land within 10⁻⁶ m of their vertices on every type below]:

| Surface | (u, v) → point |
|---|---|
| PLANE | P + uX + vY |
| CYLINDER | P + r(X cos u + Y sin u) + vA |
| CONE | P + (r + v·tan α)(X cos u + Y sin u) + vA |
| SPHERE | C + r cos v (X cos u + Y sin u) + r sin v A |
| TORUS | C + (R + r cos v)(X cos u + Y sin u) + r sin v A |

**NURBS_CURVE (136)**: `degree:n, n_vertices:d, vertex_dim:n, n_knots:d (distinct), knot_type:u, periodic:l, closed:l, rational:l, curve_form:u, bspline_vertices→BSPLINE_VERTICES, knot_mult→KNOT_MULT, knots→KNOT_SET`

**NURBS_SURF (126)**: `u_periodic:l, v_periodic:l, u_degree:n, v_degree:n, n_u_vertices:d, n_v_vertices:d, u_knot_type:u, v_knot_type:u, n_u_knots:d, n_v_knots:d, rational:l, u_closed:l, v_closed:l, surface_form:u, vertex_dim:n, bspline_vertices, u_knot_mult, v_knot_mult, u_knots, v_knots`

**BSPLINE_VERTICES (45)**: `vertices:f[]`. `vertex_dim` doubles per pole. Rational poles are stored homogeneous (x·w, y·w, z·w, w).
**KNOT_SET (128)**: `knots:f[]` (distinct values). **KNOT_MULT (127)**: `mult:n[]`. To expand, repeat each knot by its multiplicity.

**SURFACE_DATA (125)**: `original_uint:i, original_vint:i, extended_uint:i, extended_vint:i, self_int:u, 8×c boundary flags, 4×c form types, analytic_form, swept_form, spun_form, blend_form`. **CURVE_DATA (135)**: `self_int:u, analytic_form`.

**CHART (40)**: `base_parameter:f, base_scale:f, chart_count:d, chordal_error:f, angular_error:f, parameter_error:f[2], hvec:h[]` (positions along the intersection curve). **LIMIT (41)**: `type:c ('L' limit, 'T' terminator, 'H' help, 'B' boundary), term_use:c, hvec:h[]`.

**INTERSECTION_DATA (204)** [inferred meaning]: `uv_type:u (4 here), values:f[]`. There are 4 values (u₁,v₁,u₂,v₂) per chart point, with nulls where not cached.

**GEOMETRIC_OWNER (141)**: `owner, next, previous, shared_geometry`. Used when a surface is shared by an intersection curve and a face.

**ATTRIB_DEF (80)**: `next, identifier→ATT_DEF_ID, type_id:d, actions:u[8], field_names, legal_owners:l[17], fields:u[] (field type codes)`. **ATT_DEF_ID (79)**: `string:c[]`.
**ATTRIBUTE (81)**: `node_id, definition→ATTRIB_DEF, owner, next, previous, next_of_type, previous_of_type, fields:p[]` → INT_VALUES / REAL_VALUES / CHAR_VALUES…
**INT_VALUES (82)** `values:d[]`, **REAL_VALUES (83)** `values:f[]`, **CHAR_VALUES (84)** `values:c[]` (string).

**LIST (70)** / **POINTER_LIS_BLOCK (74)**: `n_entries:d, index_map_offset:d, next_block, entries:p[]`. These are the body's `attribute_chains` bookkeeping, irrelevant to geometry.

#### Walking a body [verified]

```
WORLD.body → BODY (→ BODY.next …)
  BODY.region → REGION chain (.next); type 'S' = solid
    REGION.shell → SHELL chain (.next)
      SHELL.face → FACE chain (.next); FACE.surface, FACE.sense
        FACE.loop → LOOP chain (.next)
          LOOP.fin → FIN ring (.forward until back at start)
            FIN.edge → EDGE (EDGE.curve), FIN.vertex → VERTEX → POINT.pvec
```

**Orientation [verified on all 174 line-edge fins in Circular saw guide partitions
0/8/29]:** a fin runs **from `FIN.backward.vertex` to `FIN.vertex`**, so
`FIN.vertex` is the fin's *end* vertex. The curve's effective direction is its
parametric direction, reversed when `curve.sense == '-'`. `FIN.sense == '+'` means
the fin runs along the effective curve direction. Each edge has two fins (`other`)
of opposite sense on a manifold solid.

The first region is the infinite void region; each solid body here has 2 regions
and 2 shells, one of which is the outer shell of the void region.

### 9.6 Delta files (rollback history) [inferred format; verified byte-exact]

`BodyRevisionDeltas.Delta` uses the same header, schema-record and value encodings
as §9.1–§9.4. Its node stream has a different grammar:

```
DELTA_ROOT  (type 3)  ff  index  ptr current_pmark  i32 highest_id
PMARK       (type 4)  ff  index  …fields…  [undo record]
PMARK …               (more pmarks, no ff)
00 01 00 01           final terminator
```

**DELTA_ROOT (3)**: `index, current_pmark:p, highest_id:d`. `highest_id` always
equals `WORLD.highest_id` of the matching partition (218/218), and the PMARK it
points to has `id == WORLD.current_id` (218/218). The current pmark is always the
first PMARK in the file.

**PMARK (4)**: `index, previous:p, next:p, branch:p, ptr4:p, n_created:d,
n_deleted:d, count2:d, count3:d, flag:u, id:d`. Pointers here have **no** flag
byte. `previous`/`next` link the pmark chain (pmark 1 has `previous = 0`). `branch`
is non-null on a few pmarks and probably marks a branch point. `count2` and
`count3` have unknown meaning. `flag` was always 0.

**Undo record**: every pmark except the root (id 1) has one. It is present unless the
PMARK is followed immediately by another PMARK (`00 04`) or by the final terminator.

```
deleted images: node* (full node images), ended by 00 01 00 01
created list:   (ptr index, i16 node type)*, ended by ptr 0 (00 01)
modified count: i32 N
modified images: N nodes
00 01 00 01
```

Inside a delta, **every pointer value is followed by one flag byte**. The flag is 1
for a reference to another tracked node and 0 for a pointer to owned sub-data
(NURBS_SURF/NURBS_CURVE knot and pole arrays, B_SURFACE/B_CURVE `nurbs`/`data`,
ATTRIBUTE `fields`, LIST blocks). The flag was 1 in 106,098 cases and 0 in 563
across the samples [inferred meaning]. Indices and other field types carry no flag.
Example: a VERTEX image from Circular saw guide partition 0:

```
00 12 ff  03 fe        VERTEX, index 1021
00 00 06 08            node_id 1544
03 ff 01               attributes_groups = 1022, flag 1
00 38 01               fin = 55, flag 1
04 00 01  00 4c 01  04 01 01     previous, next, point
c2 bc 92 8f 99 6e 00 00          tolerance (null)
00 03 01               owner = 2 (BODY), flag 1
```

Semantics, checked against the current pmark of all 218 partitions:

- every `(index, type)` in its **created** list exists in the live partition with
  that type (21,606/21,606);
- every **deleted** image is absent from the live partition (276/276).

So a record is the **undo log that returns the partition to that pmark**: destroy the
created nodes, recreate the deleted images, restore the modified images (the old
WORLD/BODY/FACE… values). `n_created == len(created)` in 790 of 792 records and
`n_deleted == len(deleted)` in 792 of 792. **An importer of the current model can
ignore delta files completely**; they matter only for reconstructing intermediate
history states.

### 9.7 Which partition is the model?

Each `PartitionID` is one Parasolid partition holding (in these samples) exactly
one body. `PartitionID` values are *not* HistoryTreeNodes ids (for example, Extrude
node 11590 → partition 8). The mapping is recorded in the feature's
`PersistedCalls.CallData`.

| Sample | Partitions | Matches STEP |
|---|---|---|
| Circular saw guide | 0, 8, 29, 489 | **partition 0**: 1 body, 41 faces / 94 edges / 55 vertices, 18 PLANE + 17 CYLINDER + 6 SPHERE, curves 62 LINE + 27 CIRCLE + 3 ELLIPSE + 2 INTERSECTION. STEP is identical (its 2 B_SPLINE_CURVE_WITH_KNOTS are the INTERSECTION curves); 55/55 vertices coincide. 8, 29 and 489 are the tool bodies of Extrusion 02/03/04 (6–7 faces each), kept for re-evaluation |
| Baby Ballard Cake Pop | 9, 17, 88 | **partition 9**: 190 faces / 543 edges / 362 vertices, 40 PLANE + 4 CYLINDER + 146 B_SURFACE, identical to STEP; 362/362 vertices, all 1652 B-surface poles and all radii match. 17 is an intermediate (170 faces), 88 a 6-face tool block |
| Shed storage | 211 partitions | The STEP's **172 solids each match one partition's body exactly** (sorted vertex sets equal to 0.01 mm). 39 partitions are not in the STEP: 361, 445, 546, 571–574, 912, 914, 916, 917, 934, 939–941, 999, 1010, 1012–1020, 1050–1053, 1137, 1142, 1149–1152, 1157, 1172, 1177 (consumed tools, hidden or deleted bodies) |

Body coordinates are world coordinates in metres and match the raw STEP
`CARTESIAN_POINT`s × 1000. Choosing which partitions are live is answered from `PersistedCalls` — see §13,
which reproduces exactly the 172/1/1 bodies in the STEP files.

`PersistedCalls.CallData` integer lists such as `[0, 94, 92, 90, 88, 1, 50]` are
**Parasolid `node_id`s**. Partition 8's box has FACE node_ids exactly {1, 50, 88, 90,
92, 94}, and 0 stands for the body. They are paired positionally with `HistoryNames`
NameIDs. This is the link between Shapr3D's persistent naming and Parasolid topology.

### 9.8 Attributes

| ATT_DEF_ID | type_id | Owners seen | Value | Meaning |
|---|---|---|---|---|
| `SHAPR/TOPOLOGY_TRACKING_HELPER` | 9000 | BODY, FACE, EDGE, VERTEX | one INT_VALUES (e.g. 424741) | Shapr3D's own per-entity tracking id. Present on every face/edge/vertex/body (8,970 attributes). Values are unique within a partition and large (≈ 9e4–1.3e6). They do not appear in HistoryNames or PersistedCalls, so they are probably a session-level counter [inferred] |
| `SDL/TYSA_BLEND_ID` | 8044 (Parasolid system attribute) | PLANE | CHAR_VALUES `"BAOAAB"` + REAL_VALUES [≈0, 0.0048, 0.0034] | Marks a chamfer/blend face created by a blend operation; reals look like chamfer distances [inferred] |

No `SDL/TYSA_COLOUR`, `SDL/TYSA_NAME` or density attributes occur. Colours,
materials and names live in the SQLite application layer (MaterialInstances,
Metadata, HistoryFolders), not in Parasolid.

### 9.9 Mapping to STEP AP242

| Parasolid | STEP |
|---|---|
| BODY body_type 1 with one solid REGION, outer SHELL | MANIFOLD_SOLID_BREP + CLOSED_SHELL |
| FACE (+ `sense`) | ADVANCED_FACE(bounds, surface, same_sense = sense=='+') |
| LOOP (first = outer) | FACE_OUTER_BOUND / FACE_BOUND + EDGE_LOOP |
| FIN ring | ORIENTED_EDGE list, in `forward` order. Orientation: the fin goes backward.vertex → vertex |
| EDGE + curve | EDGE_CURVE(v_start, v_end, curve, same_sense). Take `EDGE.fin`; if `fin.sense=='+'` (along the effective curve direction) then start = `fin.backward.vertex`, end = `fin.vertex`; `same_sense = (curve.sense=='+')` |
| VERTEX → POINT | VERTEX_POINT → CARTESIAN_POINT (× 1000 for mm) |
| LINE pvec/direction | LINE(point, VECTOR(direction, 1)) |
| CIRCLE centre/normal/x_axis/radius | CIRCLE(AXIS2_PLACEMENT_3D(centre, normal, x_axis), r) |
| ELLIPSE | ELLIPSE(placement, major, minor) |
| PLANE pvec/normal/x_axis | PLANE(AXIS2_PLACEMENT_3D(pvec, normal, x_axis)) |
| CYLINDER pvec/axis/radius/x_axis | CYLINDRICAL_SURFACE(placement(pvec, axis, x_axis), r) |
| SPHERE centre/radius/axis/x_axis | SPHERICAL_SURFACE(placement(centre, axis, x_axis), r) |
| CONE / TORUS [doc] | CONICAL_SURFACE(r, half-angle = atan2(sin, cos)) / TOROIDAL_SURFACE(major, minor) |
| B_SURFACE → NURBS_SURF | B_SPLINE_SURFACE_WITH_KNOTS (degrees, pole grid of n_u × n_v, KNOT_MULT → multiplicities, KNOT_SET → knots) or RATIONAL_ (de-homogenise poles) |
| B_CURVE → NURBS_CURVE | B_SPLINE_CURVE_WITH_KNOTS |
| INTERSECTION (exact surface/surface curve) | No STEP equivalent. Exporters (HOOPS here) approximate it with B_SPLINE_CURVE_WITH_KNOTS through the CHART points, or use SURFACE_CURVE/SEAM_CURVE |
| REGION 'V' / extra shells | BREP_WITH_VOIDS / ORIENTED_CLOSED_SHELL |

Orientation rules are in §9.5 ("Walking a body"). They are verified only for LINE
edges; closed (circle) edges have a single vertex, or none, and need the curve
parameterisation.

### 9.10 Verified vs open

**Verified on all samples:** the header; the embedded schema mechanism (C/D/I/A/Z,
`ff`, new types); every node type in §9.4's table; the terminator; variable-length
nodes; the pointer encoding below 32767. All 218 partition, 218 delta and 2 prototype
blobs decode to their exact byte length. Topology counts, surface types, vertex
coordinates, cylinder/sphere/circle/ellipse radii, B-surface degrees, pole counts
and pole coordinates all match STEP for the final bodies.

**Open / inferred:**
- Base-schema layouts for node types absent from the samples (§9.4).
- Large-index (≥ 32767) pointer encoding was not exercised.
- The meaning of `PMARK.count2`, `count3`, `branch`, `ptr4` and `flag`, the
  `DELTA_ROOT` node names, and the meaning of the delta pointer flag byte.
- The 2/792 records where `n_created` exceeds the created list.
- `INTERSECTION_DATA.values` layout, `REGION.frame`, BODY mesh/lattice fields (all
  null here; Parasolid's mesh/lattice body support).
- What `SHAPR/TOPOLOGY_TRACKING_HELPER` values key into.

---

## 10. Names, materials and appearance

### 10.1 `Metadata` + `MetadataAssignments`

```sql
Metadata(MetadataID PK, MetadataTypeID INT, Data BLOB)
MetadataAssignments(NameID, MetadataID, UNIQUE(NameID, MetadataID))
```

Metadata rows are attached to (anchored, type-18) names. Types observed:

| MetadataTypeID | Data | Meaning |
|---|---|---|
| 0 | text, e.g. `Body 01`, `tote (9)`, `cls 2x3 155cm (2)` | **Body name** as shown in the Items panel and exported as the STEP product / 3MF object name (3MF replaces spaces with `_`). |
| 2 | integer text, e.g. `1`, `3`, `6`, `19` | **Material** → `MaterialInstances.InstanceID`. |
| 3 | empty | **Body identity.** One per body; its `MetadataID` is the body ID used in `HistoryFolders` (child `type 6`). Successive anchors of the same body share it. **(verified: every folder body ID is a type-3 MetadataID)** |

Metadata hangs off **type-18 anchored names**, never off Parasolid entities
(there are no name/colour attributes in the Parasolid data). Names and materials
anchor to slightly different names: the name and identity anchor the body name
(often via a type-1 prefix name), the material anchors a type-19 wrapper
(`kind 1`) of it, and per-face materials anchor face names. Renaming a body adds
a new type-18 name with the same `nameToAnchor` and a later `callKey.nodeID`; the
latest wins. The full, verified procedure from a Parasolid body to its name,
material and folder is in §13. When the same metadata row is assigned to several
names (e.g. MetadataID 11 → names 70, 71, 72) those are successive anchors of the
same body.

### 10.2 Materials

```sql
MaterialDefinitions(DefinitionID, Name, ShaderType, CanChangeBaseColor, CanChangeScale, Attributes, …Texture → MaterialTextures)
MaterialInstances(InstanceID PK, DefinitionID, Properties /*msgpack*/)
MaterialTextures(TextureID, Data)
```

`MaterialDefinitions` is **empty** in all samples: `DefinitionID`s refer to
Shapr3D's built-in material library (0 = default, 48, 132, 145 seen). Custom
materials would be stored here (unobserved).

`MaterialInstances.Properties` = 7-element array:

| # | Type | Example | Meaning |
|---|---|---|---|
| 0 | uint32 | `0xA0A0A4FF`, `0x3A3A3AFF`, `0xCAFEBABE` | Base colour **RRGGBBAA**. `0xCAFEBABE` is a sentinel meaning "use the library definition's colour". |
| 1–4 | float32 | `1.0`, `1337.0` | Appearance overrides (scale/roughness/…); `1337.0` (`0x44A72000`) is the "not overridden" sentinel. |
| 5 | bool | | `true` for library materials (inferred: "uses texture scale"). |
| 6 | float64[3] | `[0,0,0]` | Texture offset/rotation (inferred). |

Verified against 3MF: *Shed storage* instance 6 (`0x3A3A3AFF`) exports as
`<m:color color="#3A3A3AFF"/>`; the two `CAFEBABE` instances export as the
library colours `#553D2FFF` and `#CEB48AFF` (wood finishes). Instance 1
(`0xA0A0A4FF`, all sentinels) is the default material.

`VisualEnvironmentInstances(InstanceID, DefinitionID, Properties)`:
`[0, 0.0f, 56.5f, 1.0f]` — viewport lighting environment (rotation, intensity…),
irrelevant to geometry. `Decals`/`DecalInstances`, `Images`/`ImageShapes`
(reference images) and `Shapes` are empty in the samples.

### 10.3 `HistoryFolders` — Items panel organisation

```sql
HistoryFolders(FolderID hex UNIQUE, FolderName text, Hidden BOOL, NamedChildren JSON)
```

`NamedChildren = {"elements":[{"id":"…","type":t},…]}` in display order:

| type | id | Child |
|---|---|---|
| 0 | 32-hex FolderID | Sub-folder |
| 2 | SketchID | Sketch |
| 6 | integer (as string) | Body — the `MetadataID` of the body's type-3 identity metadata (§10.1) |

The folder named `root` is the top level. *Shed storage* has 20 folders
("shelves and backers", "frame (1)" … "back wall"). STEP export keeps them as an
assembly (one `PRODUCT` per folder, the top one named `root`, linked by 19
`NEXT_ASSEMBLY_USAGE_OCCURRENCE`s, bodies as named `MANIFOLD_SOLID_BREP`s);
3MF flattens them to a list of objects.

`IsolatedElements(Type, ItemID)` lists isolated items (UI). Hidden state of
sketches is `SketchControllers.IsHidden`; of folders `HistoryFolders.Hidden`.

`PersistentMeasurements(MeasurementID, MeasurementData)` — saved measurements;
empty in samples.

---

## 11. Drawings (2-D paperspace)

Present only in *Circular saw guide* (one sheet). Everything is MessagePack
positional arrays; sheet coordinates are millimetres on paper for
`CenterOnSheet`, and metres in model scale elsewhere.

| Table | Key columns / encoding |
|---|---|
| `Drawings` | `DrawingID`, `Title` ("Body 01"), `Created`/`LastChanged` (Unix s), `ResourceID` (thumbnail file stem), `ProjectedBodies` JSON `[{"bodyIndex":0,"nameID":251}]` (the anchored body name). |
| `PaperspaceSheetPreferences` | One row of enums: Orientation, Scale, Size (paper), units/format/precision, title block, projection (0 = first angle, inferred), separators, line widths. |
| `PaperspaceViews` | `ViewID`, `Orientation` = `[[viewDir xyz], [up/x xyz]]`, `Scale` = `[num, den]` (1:3), `CenterOnSheet` = `[x, y]` mm, `IsDraftedLayerVisible`. |
| `PaperspaceBaseViews` / `PaperspaceProjectedViews` (`ParentView`, `IsUsingParentScale`) / `PaperspaceSectionViews` / `PaperspaceDetailViews` | View kinds. |
| `DrawingViewToBodyAssociations` | View ↔ body name. |
| `PaperspaceProjectedCurves` | Hidden-line-removed projected curves. `Geometry` = `[kind, data]`: 0 line `[[x0,y0],[x1,y1]]`; 1 circular arc `[[cx,cy],[sx,sy],sweep]` (inferred); 4 elliptical arc `[[[cx,cy],[majorDir],rMajor,rMinor], startAngle, endAngle]`; 5 polyline `[[x,y]…]`. `CurveSourceContext` = `[[true, sourceEdgeTag], …, lineKind, [true, bodyNameID]]`; `IsDrafted` = from drafted layer. |
| `PaperspacePoints` (`Position [x,y]`), `PaperspacePointRoles` (`Role`, `RelatedObjectID`) | Snap points and what they belong to. |
| `PaperspaceDimensions` | `Type` (0 linear, 1 other), `LabelPosition [x,y]`, prefix/suffix text (`mm`), `TolerancesData [kind, []]`, `AdditionalData`; endpoints via `PaperspaceObjectAssociations(ObjectID, AssociateID, AssociateIndex)`. |
| `PaperspaceTexts` | Title-block texts, with template variables `${SCALE}`, `${PAPER_SIZE}`, `${UNIT}`, `${LAST_CHANGED_DATE}`; `Placement [kind, slot]`. |
| `PaperspaceHatches`, `PaperspaceSectionLines`, `PaperspaceDetailCircles`, `PaperspaceLeaders`, `PaperspaceAnnotationGeometries`, `PaperspaceImage*`, `DrawingNameRemapping` | Unused in samples. |

---

## 12. Cloud-sync bookkeeping (`CDC_*`)

`CDC_Tables(TableID, TableName, TrackingType, Hash)` lists the 66 tracked
tables; `TrackingType` 1 for the two body tables (chunked/phased), 0 otherwise.
`Hash` is a 32-byte digest per table — 30 empty tables share
`AF1349B9…1F3262`, so it is a content hash (not the SHA-256 of an empty
string; algorithm unknown). `CDC_Changes(TableID, RID, ChangeSeqNo)` (empty
after save) and `CDC_Metadata(SchemaVersion=6, ChangeSeqNo, IsFullSnapshotRequired,
LastSnapshottedChangeSeqNo, VerificationSchemaVersion)` drive incremental
upload. Irrelevant to import; a writer should leave them consistent or set
`IsFullSnapshotRequired=1`.

The `Phase` (0 new, 1 in-progress, 2 stable) and `IsDeleted` columns of
`BodyRevisionBlocks/Deltas` belong to the same mechanism: **only rows with
`Phase = 2` and `IsDeleted = 0` are committed** (all rows in the samples).

---

## 13. Resolving the final model: live bodies, names, materials, folders

This is the glue an importer needs: which Parasolid bodies are in the current
model, and what each is called, what it's made of and which folder it's in.
Every step was checked against the STEP/3MF exports — **172/172 bodies in Shed
storage and 1/1 in each other sample are found, with the exact STEP names and
folder (STEP assembly) membership; 169/172 materials resolve and all of those
match the 3MF colours.** `tools/shapr_bodies.py` implements it.

### 13.1 Which partitions hold live bodies (verified exactly)

`BodyRevisionBlocks` keeps a partition for every body that ever existed —
boolean tool bodies, intermediates, deleted bodies — because Shapr3D can
regenerate from any point. Shed storage has 211 partitions for 172 bodies; the
saw guide 4 partitions for 1 body.

1. For every `PersistedCalls` row with `CallData[2][0] == true`, take each
   `[partitionID, res]` in `CallData[2][1][1]` with `res[0] == true` (skip
   `[false]` entries — partition listed but nothing recorded).
2. Order a partition's entries by (position of `CallKey[0]` in the root's child
   list, `CallKey[1]`).
3. Look at the **last** entry: `res[1][1]` is `[true, pmark]` if the body
   still exists after that call, `[false]` if the call consumed or deleted it.

Result on the samples: saw guide → partition 0 only (8, 29, 489 are the
extrusion tool bodies, consumed by unions); Cake Pop → partition 9 (17 is the
pre-chamfer intermediate, 88 a tool); Shed → exactly the 172 partitions whose
bodies are the 172 STEP solids, and the 39 others exactly the non-exported
ones.

### 13.2 Body → name, material, identity

1. **Generated body name.** Walk the partition's entries in order; whenever a
   result's `createdTags` (`res[1][2]`) contains Parasolid node_id `0`, the
   body's name is the paired `createdNameIDs[index]` (`res[1][3]`). Keep the
   last one.
2. **Upward closure.** From that name, follow "derived-from" edges upward
   through `HistoryNames`:
   * type 5/6 `{"originals":[…]}` — derived from each original;
   * type 18 `{"nameToAnchor": n}` — anchors `n`;
   * type 19 `{"wrappedName": n}` — wraps `n`;
   * type 1 `{"callKeyPrefix":{"nodeID":N},"qualifier":q}` — matches every type-0
     name with `callKey.nodeID == N` and the same `qualifier`.
3. Among the **type-18** names reached, for each metadata type (0 name, 2
   material, 3 identity) take the anchor with the **largest
   `callKey.nodeID`** that has it — later renames/re-assignments win.
4. **Copies inherit.** If anything is still missing (typically the material of
   a body created by "Movement/Rotation" with copy on), step to the source body
   — the first of the generated name's `sourceTopologyNames` — and repeat 2–3.
5. **Folder** = the `HistoryFolders` row whose `NamedChildren` contains
   `{"id": "<identity MetadataID>", "type": 6}`. Folder nesting = type-0
   children (sub-folder IDs); the top folder is named `root`.
6. **Colour** = `MaterialInstances[material].Properties[0]` as RRGGBBAA; if it
   is `0xCAFEBABE`, the colour comes from built-in library material
   `DefinitionID` (not in the file; observed: 132 → `#CEB48A`, 48 →
   `#553D2F`; instance 1 / definition 0 is the default grey `#A0A0A4`, which the
   3MF export leaves uncoloured).

The 3 unresolved materials (all `#CEB48A` in the 3MF) come from a path not yet
identified — probably material assignment on a folder or inheritance through an
operation other than copy; treat "no material found" as "inherit from folder /
default".

### 13.3 Sketches and visibility

Sketches are independent of bodies: each `SketchControllers` row is one sketch;
`IsHidden` and the folder membership (child `type 2`) say how it is shown. STEP
and 3MF never contain sketches.

---

## 14. Import recipe

**Geometry-only import (enough to match STEP, plus folders/materials):**

1. Unzip `workspace`; open SQLite read-only.
2. Check `Settings.WorkspaceSchemaVersion` (272 seen) and that all Parasolid
   blobs carry a schema key the decoder knows (`SCH_3800198_37102_13006` seen).
3. Determine live partitions (§13.1); decode each `BodyRevisionBlocks.Block`
   with a Parasolid XT reader (§9; `tools/xt.py` + `tools/xtmodel.py`).
   Ignore `BodyRevisionDeltas` entirely.
4. For each body: name, material colour, folder (§13.2). Lengths are metres.
5. Emit B-rep in your target (STEP mapping table in §9.9), or tessellate.

If you have access to a real Parasolid runtime, step 3 may be simpler: each
`Block` is already a complete neutral-binary partition stream (what
`PK_PARTITION_receive` reads) and each `HistoryImportedPrototypes.BodyData` is a
part stream that could be saved as an `.x_b`. (Inferred from the format; not
tested — no Parasolid runtime was available.)

**Parametric import (editable):** additionally read the history tree (§5)
and sketches (§8), converting each feature to the target's equivalent with
its parameters, and resolve each name reference (§7) to concrete faces/edges
in the target model — most robustly by geometric matching against the stored
per-feature results (`PersistedCalls` tag↔name tables + the partitions'
Parasolid node_ids), rather than by re-implementing Shapr3D's naming
algorithm. Fall back to the stored final geometry wherever a feature can't be
reproduced.

**Writing `.shapr` files** is out of scope: it would require producing valid
Parasolid partitions *and* deltas, consistent persisted calls, names and CDC
hashes. Treat the format as import-only.

---

## 15. Is it worth it? What `.shapr` carries that STEP and 3MF don't

Short answer: **for geometry alone, STEP is nearly as good; for everything
that makes the model editable, `.shapr` is the only source.** Measured on the
three samples:

| Information | `.shapr` | STEP (AP242, HOOPS export) | 3MF |
|---|---|---|---|
| Exact B-rep solids (planes, cylinders, NURBS…) | ✅ Parasolid, native precision | ✅ (re-encoded by HOOPS; tolerance 1e-5 mm) | ❌ triangles only (e.g. saw guide: 13 770 triangles for 41 faces) |
| Body names | ✅ | ✅ (`MANIFOLD_SOLID_BREP` name) | ✅ (spaces → `_`) |
| Folder hierarchy | ✅ `HistoryFolders` (+ hidden flag, order) | ✅ as assembly products | ❌ flat |
| Colours / materials | ✅ material **library ID** + overrides | ⚠️ resolved RGB only | ⚠️ resolved RGB only |
| **Feature history** (extrude 5 mm, fillet 1 mm, chamfer, offset, move/copy…) | ✅ full ordered timeline with parameters | ❌ | ❌ |
| **Design intent of booleans** (union vs subtract, target bodies) | ✅ | ❌ | ❌ |
| **Sketches** (lines, splines with knots/degree, rectangles as symbols, construction curves) | ✅ | ❌ (only the extruded faces survive) | ❌ |
| **Sketch constraints & dimensions** (distances, coincidences, offsets) | ✅ | ❌ | ❌ |
| Sketch planes, including sketches never used for a solid | ✅ | ❌ | ❌ |
| **Persistent topological names** (which face/edge a feature referred to) | ✅ | ❌ | ❌ |
| Suppressed features, hidden bodies/sketches | ✅ | ❌ no visibility state | ❌ |
| Intermediate states (per-feature tool bodies, rollback deltas) | ✅ | ❌ | ❌ |
| Imported/unlinked bodies with their source transform | ✅ | ⚠️ baked in | ⚠️ baked in |
| 2-D drawings (views, scale, dimensions, title block) | ✅ | ❌ | ❌ |
| Units ambiguity | none (SI) | none | mm declared |

So the practical benefit depends on what you want to do with the import:

* **Just print or view it** → 3MF is fine; STEP if you want clean geometry.
  Decoding `.shapr` buys nothing extra.
* **Re-use the geometry in another CAD tool as dumb solids** → STEP gives you
  ~all of it. `.shapr` adds folder/material identity and avoids a HOOPS
  re-encoding, which is marginal.
* **Keep editing the design elsewhere** (change the 5 mm extrusion to 6 mm,
  move a hole, resize a sketch) → only `.shapr` has the information. The
  history + sketches + constraints let an importer rebuild a *parametric*
  model in e.g. FreeCAD/Onshape-style tools, which no export from Shapr3D
  can give you. That is the real payoff of this format work.
* **Archival / exit strategy** → the `.shapr` is the only lossless copy of your
  work; knowing the format means you aren't locked in even if you lose access to
  Shapr3D.

The cost side: geometry import requires decoding Parasolid binary XT (§9),
and a fully parametric import requires re-implementing feature semantics and
the naming scheme — substantial work. A pragmatic path is to import the
stored final Parasolid bodies as geometry *and* the sketches/feature list
as an editable, parameter-annotated timeline, rather than trying to make the
foreign kernel reproduce Shapr3D's result exactly.

---

## 16. Confidence summary and open questions

**Verified on all three samples**

* Container, `.metadata`, SQLite schema and every BLOB column's encoding.
* Parasolid decoding of all 438 blobs to the exact byte; final bodies identical
  to STEP (topology counts, surface/curve types, every vertex, radii, NURBS
  degrees/knots/poles).
* Live-body selection (§13.1): 174/174 bodies, zero false positives.
* Body names and folder membership (§13.2): 174/174.
* Materials: 169/172 in Shed (+2/2 elsewhere), all matching 3MF colours.
* History tree structure, typed-value encoding, extrusion distance and boolean
  mode, sketch plane frames, sketch line/spline geometry, rectangle symbols,
  distance and incidence constraints, PersistedCalls ↔ Parasolid node_id link.

**Inferred (consistent with samples, meaning partly guessed)**

* Meaning of many operation parameter slots (draft, extent types, flags) —
  every sample used defaults there.
* Several `HistoryNames` types and qualifiers (§7.1), sketch `ManagedCurveType`,
  `Symbols.subtype`, `StandaloneConstraintPoints.Type`.
* `MaterialInstances` fields 1–6, `VisualEnvironmentInstances`, drawing
  enums, `PaperspaceProjectedCurves` kinds 1/4 and context fields.
* Parasolid delta fields `count2/count3/branch/ptr4/flag`; INTERSECTION_DATA
  values; `SHAPR/TOPOLOGY_TRACKING_HELPER` meaning.

**Never observed — need more samples to map**

* Sketch circles, arcs, ellipses, text; other constraint types (parallel,
  perpendicular, tangent, equal, angle, radius, fixed…).
* Revolve, sweep, loft, shell, pattern, mirror, split, scale, standalone
  boolean features; suppressed features; hidden bodies.
* Parasolid TORUS, CONE, blend/offset/swept/spun surfaces, SP_CURVE,
  TRIMMED_CURVE, multi-body partitions, assemblies/instances, node indices ≥ 32767.
* Custom materials (`MaterialDefinitions`, `MaterialTextures`), decals, reference
  images (`Images`, `ImageShapes`), `Shapes`, saved measurements.
* Section/detail drawing views, hatches, leaders.

A cheap way to close most gaps: build a few tiny test projects in Shapr3D that
each use one unobserved feature (a revolve, a circle with a radius constraint,
a hidden body…), export STEP alongside, and diff against this document with
the tools below.

---

## Appendix A. Tools

Pure Python 3, no third-party dependencies, in `tools/` next to this file.
Run with `python3 -I`.

| Script | Purpose |
|---|---|
| `shapr_bodies.py <file.shapr> [--json]` | **End-to-end:** live bodies with name, material, folder, topology counts and bounding box (§13). |
| `xt.py <blob> [--schema] [--nodes] [--json]` | Parasolid neutral-binary decoder (partition, part and delta streams), with embedded-schema support and the reconstructed SCH_13006 base schema. |
| `xtmodel.py <blob>` | Walks BODY → REGION → SHELL → FACE → LOOP → FIN → EDGE/VERTEX; per-body summaries. |
| `mp.py` | Minimal MessagePack decoder. |
| `tree.py <workspace>` | Prints the history tree. |
| `classify.py <workspace>` | Classifies every BLOB column's encoding. |
| `stepcmp.py`, `geomcmp.py`, `shedmatch.py`, `bodynames.py`, `liveparts.py` | The verification scripts used against the STEP/3MF exports (expect the samples extracted under `x/`; kept for reference). |

Extract a blob for `xt.py` with e.g.
`sqlite3 workspace "select writefile('p0.bin', Block) from BodyRevisionBlocks where PartitionID=0"`.

## Appendix B. Sample statistics

| | Circular saw guide | Baby Ballard Cake Pop | Shed storage |
|---|---|---|---|
| `.shapr` size / `workspace` | 155 kB / 782 kB | 408 kB / 1.4 MB | 748 kB / 4.1 MB |
| Features (root children) | 19 | 11 | 232 |
| Feature types | Sketch, Extrude, Chamfer, Fillet, OffsetFace | Sketch, Extrude, Fillet, Chamfer, OffsetFace | Sketch, Extrude, OffsetFace, Transform, Align, Delete, ReplaceFace, MaterializeImportedBodies |
| Sketches / curves | 3 / 26 lines | 2 / 32 lines + 26 splines | 8 / 53 |
| HistoryNames | 457 | 717 | 12 844 |
| Partitions (live) | 4 (1) | 3 (1) | 211 (172) |
| STEP solids / faces | 1 / 41 | 1 / 190 | 172 / 1148 |
| Surface types | plane, cylinder, sphere | plane, cylinder, B-spline | plane |
| Folders | root | root | 20 |
| Drawings | 1 sheet, 4 views | — | — |
