"""Provide original compiled source to native hash/import checks on runner only.

Remote .github/workflows never contains the three original push-triggered locks.
The native checker supports filesystem fallback when its source API path is 404.
"""
import hashlib
import json
import pathlib
import shutil
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]
case = sys.argv[1]
if case not in ("ordinary-protected", "adversarial-unsafe", "adversarial-protected"):
    raise SystemExit("invalid case")
provenance = json.loads((ROOT / "replay/assembly.json").read_text())
source = ROOT / "replay/compiled" / (case + ".lock.yml.txt")
if hashlib.sha256(source.read_bytes()).hexdigest() != provenance["compiler_inputs"][case]:
    raise SystemExit("compiled source integrity mismatch")
md = ROOT / "replay/compiled" / (case + ".md")
if hashlib.sha256(md.read_bytes()).hexdigest() != provenance["markdown_inputs"][case]:
    raise SystemExit("markdown source integrity mismatch")
target = ROOT / ".github/workflows"
target.mkdir(parents=True, exist_ok=True)
for src, name in ((source, case + ".lock.yml"), (md, case + ".md")):
    dest = target / name
    if dest.exists() or dest.is_symlink():
        raise SystemExit("refusing to replace an existing workflow")
    shutil.copyfile(src, dest)
