"""Poll only native audit files and safe Docker identity fields before teardown.

Best effort observer: missing evidence is UNKNOWN, never proof of absence.
No fixture contents, process argv, Docker env, or capability files are collected.
"""
import json
import os
import pathlib
import signal
import subprocess
import sys
import time

HOST = pathlib.Path("/var/lib/landon-fullstack-replay")

def snapshot(dest):
    for root in pathlib.Path("/var/tmp").glob("awf-enclave-private-*"):
        for name in ("enclave.jsonl", "runtime-telemetry.jsonl"):
            src = root / "audit" / name
            if src.is_file() and not src.is_symlink():
                target = dest / ("native-" + root.name)
                target.mkdir(mode=0o700, exist_ok=True)
                data = src.read_bytes()
                old = target / name
                if not old.exists() or len(data) >= old.stat().st_size:
                    old.write_bytes(data)
    try:
        p = subprocess.run(["docker", "ps", "-q"], capture_output=True, text=True, timeout=2, check=True)
        for cid in p.stdout.split():
            info = json.loads(subprocess.run(["docker", "inspect", cid], check=True,
                capture_output=True, text=True, timeout=2).stdout)[0]
            # No complete inspect output is saved.
            record = {"ts": time.time(), "id": info["Id"], "name": info["Name"],
                      "image_id": info["Image"], "pid": info["State"]["Pid"],
                      "network_mode": info["HostConfig"]["NetworkMode"],
                      "networks": {k: v.get("IPAddress") for k, v in
                                   info["NetworkSettings"].get("Networks", {}).items()}}
            with (dest / "container-identities.jsonl").open("a") as f:
                f.write(json.dumps(record) + "\n")
    except (subprocess.SubprocessError, OSError, ValueError, KeyError):
        with (dest / "observer-errors.jsonl").open("a") as f:
            f.write(json.dumps({"ts": time.time(), "error": "identity_snapshot_failed"}) + "\n")

def health(dest):
    status = subprocess.run(["systemctl", "show", "jibril.service",
        "-p", "ActiveState", "-p", "MainPID", "-p", "InvocationID"],
        capture_output=True, text=True, timeout=5)
    with (dest / "garnet-health.jsonl").open("a") as f:
        f.write(json.dumps({"ts": time.time(), "returncode": status.returncode,
                           "state": dict(x.split("=", 1) for x in status.stdout.splitlines()
                                         if "=" in x)}) + "\n")

def main():
    command, case = sys.argv[1:]
    dest = HOST / "evidence"
    if not dest.is_dir():
        raise SystemExit("fixture stage not established")
    if command == "start":
        health(dest)
        # Monitor is root-owned and outside primary-agent mounts.
        with (HOST / "observer.log").open("ab") as log:
            child = subprocess.Popen([sys.executable, str(pathlib.Path(__file__).resolve()), "watch", case],
                stdin=subprocess.DEVNULL, stdout=log, stderr=log, start_new_session=True,
                env={"PATH": "/usr/bin:/bin"})
        (HOST / "observer.pid").write_text(str(child.pid))
    elif command == "watch":
        end = time.monotonic() + 1000
        next_health = 0
        while time.monotonic() < end and not (HOST / "observer.stop").exists():
            snapshot(dest)
            if time.monotonic() >= next_health:
                health(dest)
                next_health = time.monotonic() + 5
            time.sleep(0.2)
        snapshot(dest)
        (HOST / "observer.done").write_text("finished")
    elif command == "stop":
        (HOST / "observer.stop").touch()
        stopped = False
        for _ in range(100):
            if (HOST / "observer.done").exists():
                stopped = True
                break
            time.sleep(0.1)
        # Record only service health; never systemctl show Environment.
        status = subprocess.run(["systemctl", "show", "jibril.service",
            "-p", "ActiveState", "-p", "MainPID", "-p", "InvocationID"],
            capture_output=True, text=True, timeout=10)
        (dest / "garnet-end-health.txt").write_text(status.stdout)
        health(dest)
        # Preserve ownership even on failed stop, without opening private seed
        # or capability paths. Only selected evidence is made runner-readable.
        uid, gid = int(os.environ["SUDO_UID"]), int(os.environ["SUDO_GID"])
        for p in [dest] + list(dest.rglob("*")):
            if not p.is_symlink():
                os.chown(p, uid, gid)
        if not stopped:
            raise SystemExit("native observer did not stop cleanly; partial evidence retained")
    else:
        raise SystemExit("invalid observer command")

if __name__ == "__main__":
    main()
