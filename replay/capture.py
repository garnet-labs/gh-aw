#!/usr/bin/env python3
"""Capture bookkeeping only; never infer DNS semantics from profile fields."""
import argparse
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
import threading
import time

ROOT = Path(__file__).resolve().parents[1]
DEST = ROOT / "evidence/garnet"
PINS = json.loads((ROOT / "replay/pins.json").read_text())


def run(args, timeout=20):
    try:
        r = subprocess.run(args, timeout=timeout, capture_output=True, text=True)
        return r.returncode, r.stdout.strip(), r.stderr.strip()
    except subprocess.TimeoutExpired:
        return 124, "", "timeout"
    except OSError:
        return 127, "", "command unavailable"


UNIT_FIELDS = ("ActiveState", "SubState", "InvocationID", "MainPID", "NRestarts",
               "Result", "ExecMainCode", "ExecMainStatus")


def unit_state():
    args = ["systemctl", "show", "jibril.service"]
    for field in UNIT_FIELDS:
        args += ["-p", field]
    code, text, _ = run(args, 5)
    values = dict(line.split("=", 1) for line in text.splitlines() if "=" in line)
    return {"wall_ns": time.time_ns(), "mono_ns": time.monotonic_ns(),
            "query_ok": code == 0 and all(k in values for k in UNIT_FIELDS), **values}


def active_unit(unit):
    import re
    return (unit.get("query_ok") is True and unit.get("ActiveState") == "active"
            and unit.get("SubState") == "running"
            and bool(re.fullmatch(r"[a-f0-9]{32}", unit.get("InvocationID", "")))
            and str(unit.get("MainPID", "")).isdigit() and int(unit["MainPID"]) > 0
            and str(unit.get("NRestarts", "")).isdigit())


def same_invocation(first, current):
    return (active_unit(first) and active_unit(current)
            and all(first.get(k) == current.get(k)
                    for k in ("InvocationID", "MainPID", "NRestarts")))


def save_status(status):
    DEST.mkdir(parents=True, exist_ok=True)
    temp = DEST / "capture-status.tmp"
    temp.write_text(json.dumps(status, indent=2) + "\n")
    temp.replace(DEST / "capture-status.json")


def monitor_window(stop_event):
    """Host lifecycle samples, not Garnet profile events or DNS ground truth."""
    DEST.mkdir(parents=True, exist_ok=True)
    with (DEST / "unit-samples.jsonl").open("a") as f:
        while True:
            f.write(json.dumps(unit_state(), sort_keys=True) + "\n")
            f.flush()
            if stop_event.wait(2):
                f.write(json.dumps(unit_state(), sort_keys=True) + "\n")
                f.flush()
                return


def main(mode):
    DEST.mkdir(parents=True, exist_ok=True)
    status_path = DEST / "capture-status.json"
    status = json.loads(status_path.read_text()) if status_path.exists() else {}
    if mode == "start":
        initial = unit_state()
        status.update(active_before_workload=active_unit(initial), initial_unit=initial,
                      checked_ns=time.time_ns(), action_pin=PINS["garnet_action"],
                      expected_jibril_version=PINS["jibril_version"])
        # Read only the installed binary, never the service environment/token file.
        binary = shutil.which("jibril") or "/usr/local/bin/jibril"
        code, digest, _ = run(["sudo", "sha256sum", binary])
        actual = digest.split()[0] if code == 0 and digest else None
        status["binary_sha256"] = actual
        status["binary_digest_matches"] = actual == PINS["jibril_sha256"]
        status["startup_valid"] = status["active_before_workload"] and status["binary_digest_matches"]
        save_status(status)
        if not status["startup_valid"]:
            raise RuntimeError("Garnet startup/digest invalid; workload must not begin")
    else:
        # Fixture cleanup happens BEFORE stopping capture. Service stop flushes
        # profile to disk. Action's later post hook can read the same profile.
        status["before_stop_unit"] = unit_state()
        status["active_before_stop"] = active_unit(status["before_stop_unit"])
        status["stable_invocation_before_stop"] = same_invocation(
            status.get("initial_unit", {}), status["before_stop_unit"])
        save_status(status)
        try:
            code, _, err = run(["sudo", "timeout", "45", "systemctl", "stop", "jibril.service"], 50)
            status.update(stop_completed=code == 0, stop_code=code, stop_error=err,
                          stopped_ns=time.time_ns(), forced_stop=code != 0)
            if code != 0:
                run(["sudo", "systemctl", "kill", "--signal=SIGKILL", "jibril.service"], 10)
            status["final_unit"] = unit_state()
            final = status["final_unit"]
            status["clean_termination"] = (
                final.get("query_ok") is True and final.get("ActiveState") == "inactive"
                and final.get("Result") == "success" and final.get("ExecMainStatus") == "0"
                and final.get("ExecMainCode") in ("1", "exited")
                and not status["forced_stop"])
            save_status(status)
            status["copies"] = {}
            for name in ("jibril.profile.json", "jibril.profiler.out",
                         "jibril.log", "jibril.err", "jibril.out"):
                dest = DEST / name
                record = {"complete": False}
                try:
                    code, stamp, _ = run(["sudo", "stat", "-c", "%Y", "/var/log/" + name], 5)
                    record["source_mtime_ns"] = int(stamp) * 1_000_000_000 if code == 0 else None
                    with dest.open("wb") as f:
                        result = subprocess.run(["sudo", "cat", "/var/log/" + name],
                                                stdout=f, stderr=subprocess.DEVNULL, timeout=10)
                    record["complete"] = result.returncode == 0
                except (OSError, ValueError, subprocess.TimeoutExpired):
                    record["error"] = "copy unavailable or timed out; partial bytes retained"
                finally:
                    record["copied_ns"] = time.time_ns()
                    status["copies"][name] = record
                    save_status(status)
            status["profile_exists"] = (DEST / "jibril.profile.json").exists()
        finally:
            save_status(status)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("mode", choices=["start", "stop"])
    main(p.parse_args().mode)
