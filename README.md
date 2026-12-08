# shapr3dtosc

Converts Shapr3D projects (`.shapr`) into SolidCraft designs
(`.sc`), keeping them **editable**: sketches come across as sketches (with their
dimensions and constraints), and each feature in Shapr3D's history becomes the matching
SolidCraft feature, in the same order and with the same name. You get a parametric
timeline you can keep working on, not a dumb solid.

```bash
bin/shapr3dtosc "TV cable hider.shapr"
```

```
wrote /home/you/TV cable hider.sc
  1 note, 18 ok
  Face Offset 01: note - made as a face extrusion: SolidCraft's Offset Face refused it (…)
```

## Requirements

- Python 3.10 or later (standard library only).
- `solidcraft-cli` on your `PATH` (or pass `--cli`, or set `SOLIDCRAFT_CLI`). The
  converter drives it to build the design and to check each step.

No Shapr3D installation, account or licence is needed: the converter reads the file
directly.

## Usage

```
bin/shapr3dtosc INPUT.shapr [-o OUTPUT.sc] [-f] [--script FILE] [--keep-temp] [--cli PATH] [-v]
```

| Option | Meaning |
|---|---|
| `-o`, `--output` | Where to write the design. Default: next to the input, same name, `.sc`. |
| `-f`, `--force` | Overwrite the output if it exists. |
| `--script FILE` | Also write the SolidCraft command script that builds the design (JSON). |
| `--keep-temp` | Keep the working folder (each step's script and checkpoint). |
| `--cli PATH` | The `solidcraft-cli` to use. |
| `-v`, `--verbose` | Show every step, and the traceback when a feature fails to convert. |

Environment variables, for debugging:

| Variable | Meaning |
|---|---|
| `SHAPR3DTOSC_STEP_TIMEOUT` | Seconds one SolidCraft step may take before it counts as failed (default 180). |
| `SHAPR3DTOSC_STOP_AFTER` | A feature name: stop converting after it. |
| `SHAPR3DTOSC_DEBUG` | Set to `1` to log how bodies are resolved, how sketch regions are matched to SolidCraft profiles and which variants of each feature were tried, with SolidCraft's answer to each. |

Tests: `python3 -m unittest discover tests`.

It can also be run as a module: `python3 -m shapr3dtosc INPUT.shapr`. To put it on your
`PATH`, link the launcher: `ln -s "$PWD/bin/shapr3dtosc" ~/.local/bin/`.

Exit status: `0` when every feature converted and matched, `3` when the design was
written but some features failed, were unsupported or came out different, `2` for a
usage problem (output exists, CLI missing), `1` when nothing could be converted.

## What it converts

The converter replays Shapr3D's history one feature at a time. After each one it measures
the SolidCraft body and compares it with the body Shapr3D recorded at that point in the
history (bounding box to 0.01 mm, and face count), so the report tells you exactly which
features came out different. A feature that fails is reported and skipped; the rest still
convert.

| Shapr3D | SolidCraft | Notes |
|---|---|---|
| Sketch | Sketch | Lines, arcs, circles, splines, points; dimensions and constraints (coincident, horizontal/vertical, parallel, perpendicular, symmetric centre rectangles, offsets with a shared parameter, locked points). Placed on the same face or plane. |
| Extrude | Extrude | New body, join, cut, intersect; distance, symmetric, up to a face, taper. Profiles are picked by the curves around them. |
| Revolve | Revolve | About a sketch line, an edge, a cylinder's axis or a datum axis. |
| Sweep | Sweep | Along sketch curves or body edges; twist and scale. |
| Loft | Loft | Sketch profiles or faces as sections. Guide rails and end tangency are not converted yet. |
| Fillet, Chamfer | Fillet, Chamfer | Edges, or every edge of a selected face. Chamfers with two distances or a distance and angle. |
| Offset Face | Offset Face | Falls back to a face extrusion where SolidCraft's offset refuses. |
| Shell | Shell | |
| Union, Subtract, Intersect | Combine | Keeps the tools when Shapr3D kept them. |
| Split Body | Split Body | By sketch curves, a face or a plane. |
| Mirror | Mirror | Across a datum plane, a construction plane or a planar face. |
| Circular / Linear Pattern | Circular / Rectangular Pattern | Bodies. Up to two directions for a linear pattern. |
| Move / Rotate / Align | Move | As the rigid transform Shapr3D recorded. |
| Delete | Remove body / Delete face | |
| Replace Face | Replace Face | Onto a planar face or plane only. |
| Construction planes and axes | Construction planes and axes | An offset plane keeps its base and distance; other kinds are placed where Shapr3D put them, without their references. |
| Body names, colours, hidden sketches | Body names, appearance, visibility | |

Not converted yet: imported bodies ("Unlinked Copy" of a STEP or another project), Project
Edge, loft guide rails, non-planar Replace Face targets, folders. These are reported as
`unsupported` and the rest of the history still converts; a feature that depends on one of
them may then fail in turn.

SolidCraft and Shapr3D use different geometry kernels, so a few features can come out
differently or be refused (typically a large fillet or chamfer that one kernel can fit and
the other cannot). The report names each one. Once a feature fails, the features that build
on its result usually fail too, so fix (or rebuild by hand) the first failure in a chain
before worrying about the rest.

Each feature in the report is one of:

| Status | Meaning |
|---|---|
| `ok` | Built, and SolidCraft's body matches Shapr3D's (extent and face count). |
| `note` | Built, with a compromise the note explains (a face extrusion standing in for an offset, a fixed distance for an "up to" extrusion SolidCraft refused, edges taken from Shapr3D's result where its own references were stale). |
| `unverified` | Built; SolidCraft's body reaches a little past the edges Shapr3D recorded, which curved faces can explain. |
| `mismatch` | Built, but the body differs from Shapr3D's. |
| `failed`, `unsupported` | Not built; the reason is given. |
| `dropped` | A sketch constraint or dimension SolidCraft refused; the sketch was kept without it. |

Large models take a while: every feature is built and measured in turn, so a 550-feature
project takes around a quarter of an hour.

How far it gets on real projects: simple and medium parts (a few dozen features) convert
completely or nearly so. On Shapr3D's large sample models, which use imported Parasolid
parts and long chains of blends, roughly a third of the features convert so far; the
report shows where each chain breaks.

## How it works

A `.shapr` file is an ordinary ZIP archive holding an SQLite database. The converter reads
the feature history and its parameters, the sketches, the persistent names Shapr3D gives to
faces and edges, and the exact geometry (Parasolid transmit data, including the rollback
deltas that give the model *before* each feature). It resolves every face and edge a
feature refers to against the geometry at that point in the history, turns it into a pick
SolidCraft understands, and builds the design step by step with `solidcraft-cli`.

The file format is documented in full in [docs/shapr-file-format.md](docs/shapr-file-format.md).

## Legal

**shapr3dtosc is an independent project. It is not affiliated with, endorsed by or
sponsored by Shapr3D Zrt. or by Siemens Digital Industries Software.** "Shapr3D" is a
trademark of Shapr3D Zrt. and "Parasolid" a trademark of Siemens; they are used here only
to say what the tool reads, which is the kind of use trademark law allows. No logos are
used.

Why this is allowed (an explanation of the reasoning, not legal advice):

- **Interoperability is a protected purpose.** The tool exists so that people can open
  their own designs in another program. Under the UK Copyright, Designs and Patents Act
  1988, a lawful user may observe, study and test how a program works (s.50BA), and may
  decompile it where that is indispensable to obtain the information needed for an
  independent program to interoperate (s.50B). The EU Software Directive (2009/24/EC,
  arts. 5(3) and 6) says the same. No Shapr3D software was decompiled for this project: the
  format was worked out from files alone.
- **File formats are not protected by copyright.** In *SAS Institute v World Programming*
  (CJEU C-406/10, 2012; England and Wales Court of Appeal, 2013) the courts held that the
  functionality of a program, its programming language and its data file formats are not
  protected expressions, so reading or writing them in an independent program does not
  infringe.
- **Nothing is circumvented.** A `.shapr` file is a plain ZIP archive and an unencrypted
  SQLite database. There is no encryption, licence check or other technical protection
  measure to get past, so the anti-circumvention provisions (CDPA s.296 and s.296ZA
  onwards) are not engaged. And under s.296A, a licence term that tries to forbid what
  s.50B and s.50BA permit is void.
- **It was learned from files, not from the program.** The format was worked out from
  project files the author made in Shapr3D, opened and compared field by field, and
  checked against sample projects Shapr3D provides to its users.
- **Parasolid's format is published.** The geometry inside a `.shapr` is Parasolid
  transmit data, whose format Siemens documents publicly in its *Parasolid XT Format
  Reference*. The rollback ("delta") records that are not in that reference were worked out
  from the sample files in the same way. No Siemens software or code is used or included.
- **Patents.** UK law excludes computer programs "as such" from patentability (Patents
  Act 1977, s.1(2)), and reading a file format is not a technical process of the kind that
  is patented, so the risk here is low.

The project does not include any Shapr3D project files. If you contribute test files,
please don't publish `.shapr` files you have received from others, and be aware that a
`.shapr` file's `.metadata` entry holds the project's Shapr3D cloud ID, so strip it (or
share only files you are happy to make public).

## Licence

MIT. See [LICENSE](LICENSE).
