#!/usr/bin/env python3
"""Bounded real-Squid replay. Only Docker-owned network-none namespaces.

No host firewall/routing changes, privileged containers, bridge networks,
Docker socket mounts, publishing ports, credential forwarding, or fixture
egress. Setup downloads/builds occur only in prepare, before Garnet starts.
"""
import argparse
import hashlib
import json
import os
from pathlib import Path
import platform
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
import uuid

ROOT = Path(__file__).resolve().parents[1]
EVIDENCE = ROOT / "evidence"
PINS = json.loads((ROOT / "replay/pins.json").read_text())
STATE = EVIDENCE / "state.json"
LABEL = "ai.garnet.landon-replay"


def sha(path):
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def write(path, data):
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, path)


def command(args, timeout=60, check=True, output=None):
    try:
        result = subprocess.run([str(x) for x in args], capture_output=True,
                                timeout=timeout, text=True)
    except subprocess.TimeoutExpired as error:
        # subprocess.run does not return a CompletedProcess on timeout.
        # Preserve its partial streams before propagating failure.
        if output:
            def text(value):
                return value.decode("utf-8", errors="replace") if isinstance(value, bytes) else (value or "")
            Path(output).parent.mkdir(parents=True, exist_ok=True)
            Path(output).write_text(text(error.stdout) + text(error.stderr) +
                                   f"\n[replay] command timed out after {timeout} seconds\n")
        raise
    if output:
        Path(output).parent.mkdir(parents=True, exist_ok=True)
        Path(output).write_text(result.stdout + result.stderr)
    if check and result.returncode:
        raise RuntimeError(f"command failed ({result.returncode}): {args[0:3]}; "
                           f"{result.stderr[-1500:]}")
    return result.stdout.strip()


def docker(*args, **kw):
    return command(["docker", *args], **kw)


def inspect(name):
    return json.loads(docker("inspect", name))[0]


def state():
    return json.loads(STATE.read_text())


def safe_container_args(name, namespace, image, evidence=None):
    """Pure builder used by safety tests. Namespace must be owned anchor or none."""
    if namespace != "none" and not re.fullmatch(r"container:[a-f0-9]{64}", namespace):
        raise ValueError("only network-none or exact anchor container ID permitted")
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image):
        raise ValueError("runtime must use immutable image ID, never a tag")
    if not re.fullmatch(r"ldr-[a-f0-9]{16}-[a-z0-9-]+", name):
        raise ValueError("invalid scoped container name")
    args = ["create", "--name", name, "--label", f"{LABEL}={state()['id']}",
            "--network", namespace, "--cap-drop", "ALL",
            "--security-opt", "no-new-privileges:true", "--read-only",
            "--pids-limit", "96", "--memory", "256m", "--cpus", "1",
            "--user", "13:13", "--tmpfs", "/tmp:rw,nosuid,nodev,noexec,size=16m",
            "--stop-timeout", "2", "--log-driver", "json-file",
            "--log-opt", "max-size=4m", "--log-opt", "max-file=1"]
    # Docker client configuration can implicitly inject proxy variables.
    # Explicitly clear them; no fixture needs a proxy besides the literal
    # local HTTPConnection to Squid specified in fixture.py.
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY",
                "http_proxy", "https_proxy", "all_proxy", "no_proxy"):
        args += ["--env", key + "="]
    if namespace == "none":
        args += ["--sysctl", "net.ipv4.ip_unprivileged_port_start=0",
                 "--sysctl", "net.ipv6.conf.all.disable_ipv6=1"]
    if evidence:
        resolved = Path(evidence).resolve()
        if not resolved.is_relative_to(EVIDENCE.resolve()):
            raise ValueError("mount outside replay evidence")
        args += ["--mount", f"type=bind,src={resolved},dst=/evidence"]
    return args


def create(role, image, cmd, namespace="none", cell=None, extra=None):
    s = state()
    name = f"ldr-{s['id']}-{role}"
    args = safe_container_args(name, namespace, image, cell)
    args += extra or []
    cid = docker(*args, image, *cmd)
    if not re.fullmatch(r"[a-f0-9]{64}", cid):
        raise RuntimeError("Docker create returned a noncanonical ID")
    # Ownership labels permit cleanup even if interrupted before state write.
    record = {"id": cid, "name": name, "role": role,
              "evidence": str(cell.relative_to(EVIDENCE)) if cell else None}
    s["containers"].append(record)
    write(STATE, s)
    return cid


def owned():
    if not STATE.exists():
        return []
    ids = docker("ps", "-aq", "--no-trunc", "--filter",
                 f"label={LABEL}={state()['id']}", timeout=15).split()
    if any(not re.fullmatch(r"[a-f0-9]{64}", cid) for cid in ids):
        raise RuntimeError("noncanonical container discovery; refusing cleanup")
    return ids


def cleanup():
    """Preserve partial files, stop/remove children, then remove anchor LAST.

    Never relax containment. If a child cannot be stopped/removed, leave its
    network-none namespace anchor in place and report incomplete cleanup.
    """
    if not STATE.exists() or shutil.which("docker") is None:
        return True
    s = state()
    anchor = s.get("anchor")
    records = {x["id"]: x for x in s["containers"]}
    report = {"started_ns": time.time_ns(), "id": s["id"], "containers": []}
    try:
        ids = owned()
        if anchor and not re.fullmatch(r"[a-f0-9]{64}", anchor):
            raise RuntimeError("noncanonical anchor ID")
    except Exception:
        report.update(complete=False, discovery_failed=True,
                      reason="Cannot establish owned containers; no removals authorized")
        write(EVIDENCE / f"cleanup-{time.time_ns()}.json", report)
        return False
    failures = []
    for cid in ids:
        if cid == anchor:
            continue
        rec = records.get(cid, {})
        item = {"id": cid, "name": rec.get("name"), "stopped": False}
        try:
            docker("stop", "--time", "2", cid, timeout=8, check=False)
            detail = inspect(cid)
            if detail["State"]["Running"]:
                docker("kill", cid, timeout=8, check=False)
                detail = inspect(cid)
            if detail["State"]["Running"]:
                raise RuntimeError("container still running; anchor retained")
            item["stopped"] = True
            folder = EVIDENCE / (rec.get("evidence") or "partial")
            folder.mkdir(parents=True, exist_ok=True)
            docker("logs", "--timestamps", cid, check=False,
                   output=folder / (rec.get("role", cid[:12]) + ".docker.log"))
            # Native files are bind-backed and already durable during capture.
            if rec.get("role", "").endswith("-squid"):
                dest = folder / "squid-native"
                dest.mkdir(exist_ok=True)
                docker("logs", "--timestamps", cid, check=False,
                       output=dest / "container.log")
            docker("rm", cid, timeout=10)
        except Exception as e:
            item["error"] = str(e)
            failures.append(cid)
        report["containers"].append(item)
    if anchor and anchor in ids and not failures:
        try:
            docker("stop", "--time", "2", anchor, timeout=8, check=False)
            docker("rm", anchor, timeout=10)
            report["anchor_removed_last"] = True
        except Exception as e:
            failures.append(anchor)
            report["anchor_error"] = str(e)
    try:
        report["remaining"] = owned()
        report["complete"] = not report["remaining"] and not failures
    except Exception:
        report.update(remaining=None, complete=False, final_discovery_failed=True)
    write(EVIDENCE / f"cleanup-{time.time_ns()}.json", report)
    return report["complete"]


def freeze_image(tag):
    docker("pull", "--platform", "linux/amd64", tag, timeout=150,
           output=EVIDENCE / "setup" / (tag.replace("/", "_").replace(":", "_") + ".log"))
    data = json.loads(docker("image", "inspect", tag))[0]
    if data["Architecture"] != "amd64":
        raise RuntimeError("expected amd64 image")
    return {"id": data["Id"], "repo_digests": data["RepoDigests"],
            "setup_reference": tag, "architecture": data["Architecture"],
            "os": data["Os"], "created": data["Created"]}


def preparation_probe(role, image, argv, output, config=None):
    """Owned network-none probe, independently bounded inside its container.

    A host Docker CLI timeout does not stop the container by itself; the
    internal watchdog and finally cleanup cover that distinct lifecycle.
    """
    folder = EVIDENCE / "setup/probes"
    folder.mkdir(parents=True, exist_ok=True)
    extra = ["--entrypoint", "timeout",
             "--tmpfs", "/var/log/squid:rw,nosuid,nodev,noexec,uid=13,gid=13,size=16m",
             "--tmpfs", "/var/run/squid:rw,nosuid,nodev,noexec,uid=13,gid=13,size=1m",
             "--tmpfs", "/var/spool/squid:rw,nosuid,nodev,noexec,uid=13,gid=13,size=16m"]
    if config:
        extra += ["--mount", f"type=bind,src={config},dst=/etc/squid/squid.conf,readonly"]
    cid = create("prepare-" + role, image,
                 ["-s", "TERM", "-k", "2", "12", *argv],
                 cell=folder, extra=extra)
    try:
        result = docker("start", "--attach", cid, timeout=18, output=output)
        detail = inspect(cid)
        write(folder / f"{role}-state.json", {
            "container_id": cid, "running": detail["State"]["Running"],
            "exit_code": detail["State"]["ExitCode"],
            "status": detail["State"].get("Status"),
            "started_at": detail["State"].get("StartedAt"),
            "finished_at": detail["State"].get("FinishedAt"),
            "image_id": image, "network": detail["HostConfig"]["NetworkMode"]})
        if (detail["State"].get("Status") != "exited" or
                detail["State"]["Running"] or detail["State"]["ExitCode"] != 0):
            raise RuntimeError("bounded preparation probe failed: " + role)
        return result
    finally:
        # Container stdout survives even if attach itself was interrupted.
        try:
            docker("logs", "--timestamps", cid, timeout=5, check=False,
                   output=folder / f"{role}.container.log")
        finally:
            if not cleanup():
                raise RuntimeError("preparation probe cleanup incomplete")


def prepare():
    if platform.system() != "Linux" or platform.machine() != "x86_64":
        raise RuntimeError("requires Linux x86_64")
    if STATE.exists():
        raise RuntimeError("refusing to reuse evidence directory; preserve prior run")
    # Ownership must exist before the FIRST probe, not after all parsing.
    write(STATE, {"id": uuid.uuid4().hex[:16], "containers": [], "anchor": None})
    command(["docker", "version"], output=EVIDENCE / "setup/docker-version.txt")
    for variant, commit in PINS["source"].items():
        checkout = ROOT / "upstream" / variant
        actual = command(["git", "-C", checkout, "rev-parse", "HEAD"])
        if actual != commit:
            raise RuntimeError("source SHA mismatch: " + variant)
        # Build-time dependency installation is separate and ignore-scripts.
    command(["node", ROOT / "replay/generate.cjs"], output=EVIDENCE / "setup/generate.log")
    configs = json.loads((EVIDENCE / "configs/manifest.json").read_text())
    dockerfiles = {v: sha(ROOT / "upstream" / v / "containers/squid/Dockerfile")
                   for v in PINS["source"]}
    entrypoints = {v: sha(ROOT / "upstream" / v / "containers/squid/entrypoint.sh")
                   for v in PINS["source"]}
    if len(set(dockerfiles.values())) != 1 or len(set(entrypoints.values())) != 1:
        raise RuntimeError("runtime build sources differ; do not confound config comparison")
    original = (ROOT / "upstream/corrected/containers/squid/Dockerfile").read_text()
    base_tag = original.splitlines()[0].split()[1]
    if base_tag != "alpine:3.24":
        raise RuntimeError("unexpected upstream base image")
    base = freeze_image(base_tag)
    fixture = freeze_image(PINS["python_setup_tag"])
    context = EVIDENCE / "runtime/build-context"
    context.mkdir(parents=True, exist_ok=True)
    pinned_dockerfile = original.replace("FROM alpine:3.24",
                                       "FROM " + base["repo_digests"][0], 1)
    (context / "Dockerfile").write_text(pinned_dockerfile)
    shutil.copyfile(ROOT / "upstream/corrected/containers/squid/entrypoint.sh",
                    context / "entrypoint.sh")
    iid = EVIDENCE / "runtime/squid.iid"
    docker("build", "--platform", "linux/amd64", "--iidfile", str(iid), str(context),
           timeout=180, output=EVIDENCE / "setup/squid-build.log")
    squid = iid.read_text().strip()
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", squid):
        raise RuntimeError("missing immutable Squid image ID")
    write(EVIDENCE / "runtime/preparation.json", {
        "squid_image_id": squid, "base_image": base, "fixture_image": fixture,
        "source_dockerfile_sha256": dockerfiles, "source_entrypoint_sha256": entrypoints,
        "configs": configs, "runner_kernel": platform.release()})
    # No network in parse/provenance probes; no fixture traffic in prepare.
    native = preparation_probe("provenance", squid,
        ["/bin/sh", "-c", "squid -v; sha256sum /usr/sbin/squid; apk info -v; cat /etc/alpine-release"],
        EVIDENCE / "runtime/squid-version-packages.txt")
    if "Squid Cache: Version" not in native:
        raise RuntimeError("not a working Squid runtime")
    for variant in PINS["source"]:
        config = EVIDENCE / "configs" / f"{variant}.runtime.conf"
        preparation_probe("parse-" + variant, squid,
            ["squid", "-k", "parse", "-f", "/etc/squid/squid.conf"],
            EVIDENCE / "setup/probes" / f"parse-{variant}.log", config=config)
    # Preserve the exact built runtime, not only a mutable Alpine APK recipe.
    archive = EVIDENCE / "runtime/squid-image.tar"
    docker("image", "save", "--output", str(archive), squid, timeout=90)
    manifest = {"pins": PINS, "source_dockerfile_sha256": dockerfiles,
                "source_entrypoint_sha256": entrypoints,
                "base_image": base, "fixture_image": fixture, "squid_image_id": squid,
                "squid_archive_sha256": sha(archive), "configs": configs,
                "runner_kernel": platform.release(), "runner_uname": list(platform.uname()),
                "runner_os_release": Path("/etc/os-release").read_text(),
                "runner_image": {k: os.environ.get(k) for k in ("ImageOS", "ImageVersion")},
                "generator_runtime": {
                    "node": command(["node", "--version"]),
                    "npm": command(["npm", "--version"]),
                    "lock_sha256": sha(ROOT / "replay/tools/package-lock.json")},
                "github": {k: os.environ.get(k) for k in (
                    "GITHUB_REPOSITORY", "GITHUB_REPOSITORY_ID", "GITHUB_RUN_ID",
                    "GITHUB_RUN_ATTEMPT", "GITHUB_SHA", "GITHUB_REF", "GITHUB_JOB")},
                "setup_ended_ns": time.time_ns(),
                "harness_sha256": {str(p.relative_to(ROOT)): sha(p) for p in
                    sorted((ROOT / "replay").glob("*")) if p.is_file()}}
    write(EVIDENCE / "runtime/manifest.json", manifest)


def verify_namespace(cid, expected_inode=None):
    probe = """import json,os,socket
routes=open('/proc/net/route').read()
interfaces=socket.if_nameindex()
print(json.dumps({'network_inode':os.readlink('/proc/self/ns/net'),
'routes':routes,'interfaces':interfaces,
'ipv6_disabled':open('/proc/sys/net/ipv6/conf/all/disable_ipv6').read().strip(),
'unprivileged_port_start':open('/proc/sys/net/ipv4/ip_unprivileged_port_start').read().strip()}))
"""
    observed = json.loads(docker("exec", cid, "python", "-c", probe))
    if observed["interfaces"] != [[1, "lo"]] or len(observed["routes"].splitlines()) != 1:
        raise RuntimeError("containment failed: only loopback/no IPv4 routes permitted")
    if observed["unprivileged_port_start"] != "0":
        raise RuntimeError("unprivileged fixture listener ports unavailable")
    if observed["ipv6_disabled"] != "1":
        raise RuntimeError("IPv6 state does not match declared entrypoint normalization")
    if expected_inode and expected_inode != observed["network_inode"]:
        raise RuntimeError("fixture escaped anchor namespace")
    return observed


def run_cell(variant, scenario, runtime):
    cell = EVIDENCE / "cases" / variant / scenario
    cell.mkdir(parents=True)
    # Only this synthetic evidence subtree is container-writable; no secrets.
    os.chmod(cell, 0o777)
    write(cell / "control.json", {"scenario": scenario, "recovered": False})
    os.chmod(cell / "control.json", 0o666)
    prefix = variant + "-" + scenario
    fixture_image = runtime["fixture_image"]["id"]
    anchor = create(prefix + "-anchor", fixture_image,
                    ["python", "-c", "import time; time.sleep(540)"])
    s = state()
    s["anchor"] = anchor
    write(STATE, s)
    docker("start", anchor)
    containment = verify_namespace(anchor)
    ns = "container:" + anchor
    script = ROOT / "replay/fixture.py"
    fixture_mount = ["--mount", f"type=bind,src={script},dst=/fixture.py,readonly"]
    lifecycle = []
    for role in ("primary", "fallback", "http"):
        cid = create(prefix + "-" + role, fixture_image,
                     ["timeout", "-s", "TERM", "-k", "5", "520", "python",
                      "/fixture.py", role], ns, cell, fixture_mount)
        docker("start", cid)
        verify_namespace(cid, containment["network_inode"])
        lifecycle.append({"role": role, "container_id": cid})
    # Explicit readiness, no DNS query to prime caches.
    for _ in range(100):
        if all((cell / "ground-truth" / (role + ".jsonl")).exists()
               for role in ("primary", "fallback", "http")):
            break
        time.sleep(.05)
    else:
        raise RuntimeError("fixture listeners not ready")
    config = EVIDENCE / "configs" / f"{variant}.runtime.conf"
    native = cell / "squid-native"
    native.mkdir(exist_ok=True)
    os.chmod(native, 0o777)
    squid = create(prefix + "-squid", runtime["squid_image_id"],
                   ["-c", "exec timeout -s TERM -k 5 150 squid -N -f /etc/squid/squid.conf"],
                   ns, cell,
                   ["--entrypoint", "/bin/sh",
                    "--mount", f"type=bind,src={config},dst=/etc/squid/squid.conf,readonly",
                    "--mount", f"type=bind,src={native},dst=/var/log/squid",
                    "--tmpfs", "/var/run/squid:rw,nosuid,nodev,noexec,uid=13,gid=13,size=1m",
                    "--tmpfs", "/var/spool/squid:rw,nosuid,nodev,noexec,uid=13,gid=13,size=16m"])
    # Native logs stay byte-original and bind-backed even on cancellation.
    docker("start", squid)
    lifecycle.append({"role": "squid", "container_id": squid})
    listener_probe = """import socket,time
for attempt in range(100):
 try:
  with socket.create_connection(('127.77.0.10',3128),timeout=.1): pass
  print('ipv4-listener-ready'); break
 except OSError: time.sleep(.1)
else: raise RuntimeError('Squid IPv4 listener not ready')
"""
    listener = docker("exec", anchor, "python", "-c", listener_probe, timeout=12)
    if listener != "ipv4-listener-ready":
        raise RuntimeError("Squid IPv4 listener not verified")
    # Host PIDs from the exact workload container permit later attribution
    # against the actual supported Garnet proc_trees[].pid schema.
    processes = docker("top", squid, "-eo", "pid,comm,args")
    (cell / "squid-native/processes.txt").write_text(processes + "\n")
    squid_pids = [int(line.split()[0]) for line in processes.splitlines()[1:]
                  if len(line.split()) >= 2 and "squid" in line.split()[1].lower()]
    client = create(prefix + "-client", fixture_image,
                    ["timeout", "-s", "TERM", "-k", "5", "135", "python",
                     "/fixture.py", "client", "--scenario", scenario],
                    ns, cell, fixture_mount)
    docker("start", client)
    verify_namespace(client, containment["network_inode"])
    lifecycle.append({"role": "client", "container_id": client})
    write(cell / "manifest.json", {"variant": variant, "scenario": scenario,
          "config_sha256": sha(config), "squid_image_id": runtime["squid_image_id"],
          "raw_config_sha256": sha(EVIDENCE / "configs" / f"{variant}.conf"),
          "squid_host_pids": squid_pids,
          "squid_listener": {"address": "127.77.0.10", "port": 3128,
                             "ipv4_ready": True, "ipv6_disabled": True},
          "fixture_image_id": fixture_image, "containment": containment,
          "lifecycle": lifecycle, "started_ns": time.time_ns(),
          "kernel": platform.release(), "fixture_sha256": sha(script)})
    try:
        code = docker("wait", client, timeout=140)
        write(cell / "client-exit.json", {"exit_code": code})
        if code != "0":
            raise RuntimeError("client failed: " + code)
    finally:
        if not cleanup():
            raise RuntimeError("cleanup incomplete; stopping replay")


def replay():
    import capture
    runtime = json.loads((EVIDENCE / "runtime/manifest.json").read_text())
    if platform.release() != runtime["runner_kernel"]:
        raise RuntimeError("kernel changed between setup and capture")
    sensor = json.loads((EVIDENCE / "garnet/capture-status.json").read_text())
    if not sensor.get("startup_valid") or not capture.same_invocation(
            sensor.get("initial_unit", {}), capture.unit_state()):
        raise RuntimeError("sensor invalid or restarted since preflight; refusing workload")
    # Preserve four minutes of the 15-minute job for stop/screen/upload/post,
    # measured from the first identity-gate step rather than workload start.
    budget = json.loads((EVIDENCE / "job-budget.json").read_text())
    remaining = (budget["workload_deadline_wall_ns"] - time.time_ns()) // 1_000_000_000
    if remaining < 1:
        raise RuntimeError("setup exhausted workload budget; preserving partial evidence")
    signal.signal(signal.SIGALRM, handle_signal)
    signal.alarm(min(300, int(remaining)))
    write(EVIDENCE / "capture-window.json", {"workload_start_ns": time.time_ns()})
    stop_monitor = threading.Event()
    monitor = threading.Thread(target=capture.monitor_window, args=(stop_monitor,), daemon=True)
    monitor.start()
    failed = []
    try:
        for variant in PINS["source"]:
            for scenario in ("healthy", "silent", "transient", "denied"):
                try:
                    run_cell(variant, scenario, runtime)
                    if variant == "parent" and scenario == "healthy":
                        from assertions import cell_verdict
                        preflight = cell_verdict(EVIDENCE / "cases/parent/healthy", variant, scenario)
                        write(EVIDENCE / "functional-preflight.json", preflight)
                        if preflight["verdict"] != "pass":
                            raise RuntimeError("genuine healthy Squid preflight failed; refusing further cells")
                except Exception as e:
                    failed.append({"variant": variant, "scenario": scenario, "error": str(e)})
                    write(EVIDENCE / "infrastructure-errors.json", failed)
                    if not cleanup():
                        raise RuntimeError("cannot continue with live containers") from e
                    if variant == "parent" and scenario == "healthy":
                        raise RuntimeError("healthy functional preflight failed") from e
    finally:
        signal.alarm(0)
        cleanup()
        write(EVIDENCE / "capture-window-end.json", {"workload_end_ns": time.time_ns()})
        stop_monitor.set()
        monitor.join(timeout=7)
    if failed:
        raise RuntimeError("one or more cells incomplete; see infrastructure-errors.json")


def handle_signal(signum, _frame):
    # A second signal must not interrupt containment-first cleanup.
    signal.signal(signal.SIGTERM, signal.SIG_IGN)
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    signal.signal(signal.SIGALRM, signal.SIG_IGN)
    raise KeyboardInterrupt("cancelled by signal " + str(signum))


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("action", choices=["prepare", "replay", "cleanup"])
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, handle_signal)
    signal.signal(signal.SIGINT, handle_signal)
    try:
        if args.action == "cleanup":
            sys.exit(0 if cleanup() else 1)
        elif args.action == "prepare":
            prepare()
        else:
            replay()
    finally:
        if args.action in ("replay", "prepare"):
            cleanup()
