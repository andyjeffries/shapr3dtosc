"""The shapr3dtosc command line."""
import collections
import json
import os
import shutil
import sys
import tempfile

from .convert import Converter

# --------------------------------------------------------------------------- command line
USAGE = """Convert a Shapr3D project (.shapr) into a SolidCraft design (.sc), keeping it editable:
sketches (lines, splines, dimensions, constraints), extrusions, fillets, chamfers, face
offsets, moves and deletes are rebuilt as SolidCraft features, in Shapr3D's order and names."""


def main(argv=None):
    import argparse
    ap = argparse.ArgumentParser(prog="shapr3dtosc", description=USAGE)
    ap.add_argument("input", help="the .shapr file")
    ap.add_argument("-o", "--output", help="the .sc to write (default: next to the input, same name)")
    ap.add_argument("--script", help="also write the SolidCraft command script that builds the design")
    ap.add_argument("--keep-temp", action="store_true", help="keep the working folder (step scripts, checkpoints)")
    ap.add_argument("--cli", default=os.environ.get("SOLIDCRAFT_CLI", "solidcraft-cli"),
                    help="the solidcraft-cli to use")
    ap.add_argument("-f", "--force", action="store_true", help="overwrite the output if it exists")
    ap.add_argument("-v", "--verbose", action="store_true")
    a = ap.parse_args(argv)

    src = os.path.abspath(a.input)
    out = os.path.abspath(a.output or os.path.splitext(src)[0] + ".sc")
    if os.path.exists(out) and not a.force:
        print(f"shapr3dtosc: {out} exists (use -f to overwrite)", file=sys.stderr)
        return 2
    if shutil.which(a.cli) is None:
        print(f"shapr3dtosc: {a.cli} not found", file=sys.stderr)
        return 2
    work = tempfile.mkdtemp(prefix="shapr3dtosc-work-")
    conv = None
    try:
        conv = Converter(src, work, a.cli, a.verbose)
        conv.run()
        if conv.sc.ck is None:
            print("shapr3dtosc: nothing could be converted", file=sys.stderr)
            return 1
        shutil.copyfile(conv.sc.ck, out)
        if a.script:
            with open(a.script, "w") as f:
                json.dump({"commands": conv.sc.script}, f, indent=1)
        counts = collections.Counter(s for _f, s, _d in conv.report)
        print(f"wrote {out}")
        print("  " + ", ".join(f"{n} {k}" for k, n in sorted(counts.items())))
        bad = [(f, s, d) for f, s, d in conv.report if s not in ("ok",)]
        for f, s, d in bad:
            print(f"  {f}: {s}{' - ' + d if d else ''}")
        return 0 if not any(s in ("failed", "unsupported", "mismatch") for _f, s, _d in bad) else 3
    finally:
        if conv is not None:
            conv.ws.close()
        if a.keep_temp:
            print(f"working files kept in {work}", file=sys.stderr)
        else:
            shutil.rmtree(work, ignore_errors=True)


if __name__ == "__main__":
    sys.exit(main())
