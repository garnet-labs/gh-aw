"""Pre-agent only: install reviewed host hooks outside every writable mount.

The parent must bind the WHOLE published activation tree with its detached
approval. This local hash check is integrity checking, not authorization.
"""
import hashlib
import json
import os
import pathlib
import shutil
import stat

ROOT = pathlib.Path(__file__).resolve().parents[1]
CODE = pathlib.Path("/var/lib/landon-fullstack-replay-code")
FILES = ("scripts/host.py", "scripts/observe.py", "scripts/git-synthetic.py",
         "replay/stack.json", "replay/workloads/ordinary.txt",
         "replay/workloads/adversarial.txt")


def verified_bytes(root, relative, hashes):
    path = root / relative
    # Called only before the agent exists; reject symlinks even at this stage.
    if any(p.is_symlink() for p in (path, *path.parents)):
        raise ValueError("symlink in reviewed source")
    data = path.read_bytes()
    if hashlib.sha256(data).hexdigest() != hashes[relative]:
        raise ValueError("reviewed host source hash mismatch")
    return data


def main():
    if os.geteuid() != 0:
        raise SystemExit("bootstrap requires root")
    manifest = json.loads((ROOT / "MANIFEST.json").read_text())
    hashes = {r["path"]: r["sha256"] for r in manifest["files"]}
    payload = {name: verified_bytes(ROOT, name, hashes) for name in FILES}
    # Never overwrite an existing namespace, including dangling symlinks.
    CODE.mkdir(mode=0o700, exist_ok=False)
    for relative, data in payload.items():
        target = CODE / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(data)
    # The only retained native post hook has no external imports. Its complete
    # reviewed action directory is copied anyway; execution never uses checkout.
    native = pathlib.Path(os.environ["RUNNER_TEMP"]) / "gh-aw/actions"
    if not native.is_dir() or any(p.is_symlink() for p in native.rglob("*")):
        raise SystemExit("native hooks unavailable or contain symlinks")
    shutil.copytree(native, CODE / "native-actions")
    for p in [CODE, *CODE.rglob("*")]:
        if p.is_symlink() or p.stat().st_uid != 0:
            raise SystemExit("host-code ownership invariant failed")
        p.chmod(0o555 if p.is_dir() or p.suffix == ".sh" else 0o444)
    (CODE / "scripts/git-synthetic.py").chmod(0o555)
    if any(p.stat().st_mode & (stat.S_IWGRP | stat.S_IWOTH | stat.S_IWUSR)
           for p in [CODE, *CODE.rglob("*")]):
        raise SystemExit("host-code writable after freeze")
    print('{"trusted_host_code":"ROOT_OWNED_READ_ONLY_BEFORE_AGENT"}')


if __name__ == "__main__":
    main()
