#!/usr/bin/env python3
"""Behavior assertions consume only client, native Squid, and fixture truth.

Garnet capture availability is a separate result. A nonempty JSON document is
not evidence of DNS fields, event attribution, or useful diagnostic content.
"""
import argparse
from datetime import datetime
import hashlib
import json
from pathlib import Path
import sys
import capture

ROOT = Path(__file__).resolve().parents[1]


def rows(path):
    if not path.exists():
        return []
    result = []
    for line in path.read_text(errors="replace").splitlines():
        try:
            result.append(json.loads(line))
        except json.JSONDecodeError:
            # Partial write is recorded by the caller as incomplete evidence.
            result.append({"partial_line": line})
    return result


def cell_verdict(cell, variant, scenario):
    req = rows(cell / "client/requests.jsonl")
    primary = rows(cell / "ground-truth/primary.jsonl")
    fallback = rows(cell / "ground-truth/fallback.jsonl")
    http = rows(cell / "ground-truth/http.jsonl")
    controller = rows(cell / "ground-truth/controller.jsonl")
    access = (cell / "squid-native/access.log")
    native = access.read_text(errors="replace") if access.exists() else ""
    errors = []
    def require(condition, why):
        if not condition:
            errors.append(why)
    require(bool(req), "missing client outcomes")
    require((cell / "client-exit.json").exists(), "missing client completion")
    if (cell / "client-exit.json").exists():
        require(json.loads((cell / "client-exit.json").read_text())["exit_code"] == "0",
                "client process did not complete successfully")
    require(bool(native), "missing native Squid access log (not fixture substitute)")
    require((cell / "squid-native/cache.log").exists(), "missing native Squid cache log")
    require(not any("partial_line" in r for r in req+primary+fallback+http+controller),
            "partial/malformed evidence record")
    denied = [r for r in req if r.get("hostname") == "denied.replay.test"]
    require(len(denied) >= 2, "denied control not exercised before and after")
    require(all(r.get("status") == 403 for r in denied), "denied request not HTTP 403")
    require("TCP_DENIED" in native and "denied.replay.test" in native,
            "no native denial evidence")
    require(not any(r.get("qname") == "denied.replay.test" for r in primary+fallback),
            "denied name unexpectedly reached a resolver")
    require(not any(r.get("host") == "denied.replay.test" for r in http),
            "denied request reached HTTP destination")
    allowed = [r for r in req if r.get("hostname", "").endswith(".allowed.replay.test")]
    success = [r for r in allowed if r.get("status") == 200 and r.get("fixture_body")]
    if scenario in ("healthy", "denied"):
        require(bool(success), "healthy allowed request did not reach fixture")
        require(any(r.get("event") == "response_sent" and r.get("rcode") == 0 for r in primary),
                "healthy primary response not recorded")
    if scenario == "silent":
        require(any(r.get("action") == "drop" for r in primary), "no injected primary drop")
        require(not any(r.get("event") == "response_sent" for r in primary),
                "silent primary unexpectedly sent a reply")
        if variant == "corrected":
            require(bool(success), "corrected Squid did not complete silent-primary request")
            require(any(r.get("event") == "response_sent" and r.get("rcode") == 0 for r in fallback),
                    "corrected fallback response missing")
    recovery = next((r for r in controller if r.get("event") == "recovery_enabled"), None)
    recovery_seconds = None
    if scenario == "transient":
        first = next((r for r in req if r.get("request_id") == "allowed-first"), {})
        require(first.get("status") == 503, "transient first outcome was not Squid HTTP 503")
        require(any(r.get("event") == "response_sent" and r.get("rcode") == 2
                    for r in primary), "primary SERVFAIL was not sent")
        require(recovery is not None, "missing fixture recovery marker")
        recovered_success = [r for r in success if r["request_id"].startswith("recovery-")]
        if recovered_success and recovery:
            # All containers share host CLOCK_MONOTONIC; include final response.
            r = recovered_success[0]
            recovery_seconds = ((r["start_mono_ns"] - recovery["mono_ns"]) / 1e9
                                + r["elapsed_seconds"])
        if variant == "corrected":
            require(recovery_seconds is not None, "corrected recovery not observed in 75s")
            require(recovery_seconds is not None and recovery_seconds <= 12,
                    "corrected recovery exceeded declared 12-second observation threshold")
    # Successful HTTP must have independently logged fixture arrival.
    for r in success:
        require(any(h.get("path") == "/" + r["request_id"] for h in http),
                "client 200 lacks matching local endpoint log")
    workload_name = f"{scenario}.allowed.replay.test"
    pqueries = [r for r in primary if r.get("qname") == workload_name and "action" in r]
    fqueries = [r for r in fallback if r.get("qname") == workload_name and "action" in r]
    fallback_delay = None
    if pqueries and fqueries:
        fallback_delay = (fqueries[0]["mono_ns"] - pqueries[0]["mono_ns"]) / 1e9
    return {"variant": variant, "scenario": scenario, "verdict": "pass" if not errors else "fail",
            "errors": errors, "allowed_outcomes": [
                {k: r.get(k) for k in ("request_id", "status", "elapsed_seconds", "error")}
                for r in allowed],
            "first_fallback_query_after_primary_seconds": fallback_delay,
            "recovery_after_fixture_transition_seconds": recovery_seconds,
            "recovery_censored_at_75_seconds": scenario == "transient" and recovery_seconds is None,
            "denied_requests": len(denied), "primary_queries": len(pqueries),
            "fallback_queries": len(fqueries),
            "note": "Initial failure is a hypothesis, NOT an assertion; measured successes are retained."}


def validate_profile_content(profile, evidence, sensor):
    """Only the pinned action's actual raw schema is accepted.

    Supported observed schema: scenarios.github, timestamp, and
    network.egress.peers[].proc_trees[].pid/process/executable. No DNS query
    names, RCODEs, loss, or per-request times are inferred from these fields.
    """
    failures = []
    runtime_path = evidence / "runtime/manifest.json"
    start_path = evidence / "capture-window.json"
    end_path = evidence / "capture-window-end.json"
    if not all(p.exists() for p in (runtime_path, start_path, end_path)):
        return {"valid": False, "errors": ["missing run/window provenance"]}
    runtime = json.loads(runtime_path.read_text())
    start = json.loads(start_path.read_text())["workload_start_ns"]
    end = json.loads(end_path.read_text())["workload_end_ns"]
    expected = runtime["github"]
    if not isinstance(profile, dict):
        return {"valid": False, "errors": ["profile root is not an object"]}
    github = profile.get("scenarios", {}).get("github", {}) if isinstance(profile.get("scenarios"), dict) else {}
    if not isinstance(github, dict):
        github = {}
    for field, envkey in (("run_id", "GITHUB_RUN_ID"), ("repository", "GITHUB_REPOSITORY"),
                          ("sha", "GITHUB_SHA"), ("run_attempt", "GITHUB_RUN_ATTEMPT"),
                          ("job", "GITHUB_JOB")):
        if not expected.get(envkey) or str(github.get(field, "")) != str(expected[envkey]):
            failures.append("profile current-run binding mismatch: " + field)
    copied = sensor.get("copies", {}).get("jibril.profile.json", {})
    if not copied.get("complete"):
        failures.append("raw profile copy incomplete")
    if not copied.get("source_mtime_ns") or copied["source_mtime_ns"] + 1_000_000_000 < end:
        failures.append("profile was not written through workload end")
    try:
        stamp = int(datetime.fromisoformat(profile["timestamp"].replace("Z", "+00:00")).timestamp() * 1e9)
        if not runtime["setup_ended_ns"] <= stamp <= copied.get("copied_ns", 0) + 1_000_000_000:
            failures.append("profile timestamp outside current capture interval")
    except (KeyError, ValueError, AttributeError, TypeError):
        failures.append("missing or invalid supported profile timestamp")
    initial = sensor.get("initial_unit", {})
    before = sensor.get("before_stop_unit", {})
    samples = rows(evidence / "garnet/unit-samples.jsonl")
    lifecycle = [initial] + samples + [before]
    if not samples or not all(capture.same_invocation(initial, s) for s in lifecycle):
        failures.append("missing/interrupted/restarted sensor lifecycle")
    stamps = sorted(s.get("wall_ns", 0) for s in lifecycle)
    if not stamps or stamps[0] > start or stamps[-1] < end:
        failures.append("sensor lifecycle does not cover full workload window")
    if any(b-a > 10_000_000_000 for a, b in zip(stamps, stamps[1:])):
        failures.append("sensor lifecycle sampling gap exceeds 10 seconds")
    pids = set()
    for manifest in (evidence / "cases").glob("*/*/manifest.json"):
        pids.update(json.loads(manifest.read_text()).get("squid_host_pids", []))
    matches = []
    network = profile.get("network", {})
    egress = network.get("egress", {}) if isinstance(network, dict) else {}
    peers = egress.get("peers", []) if isinstance(egress, dict) else []
    if not isinstance(peers, list):
        peers = []
    for peer in peers:
        if not isinstance(peer, dict) or peer.get("remote_address") not in (
                "127.77.0.53", "127.77.0.54", "127.77.0.80"):
            continue
        trees = peer.get("proc_trees", [])
        if not isinstance(trees, list):
            continue
        for tree in trees:
            if not isinstance(tree, dict):
                continue
            try:
                pid = int(tree.get("pid", -1))
            except (TypeError, ValueError):
                continue
            executable = str(tree.get("executable", "")) + " " + str(tree.get("process", ""))
            if pid in pids and "squid" in executable.lower() and peer.get("protocol") in ("TCP", "UDP"):
                matches.append({"pid": pid, "remote_address": peer["remote_address"],
                                "protocol": peer["protocol"]})
    if not matches:
        failures.append("no current-workload Squid PID and fixture-peer observation in supported schema")
    return {"valid": not failures, "errors": failures,
            "attributed_process_peer_observations": matches,
            "coverage_basis": "stable sampled systemd invocation plus current-run profile, flush timestamp, and workload host PID match; not per-packet coverage"}


def capture_verdict(evidence):
    path = evidence / "garnet/jibril.profile.json"
    status_file = evidence / "garnet/capture-status.json"
    sensor = json.loads(status_file.read_text()) if status_file.exists() else {}
    out = {"availability": "missing", "diagnostic_utility": "unassessed",
           "abc_evaluation": "blocked", "sensor": sensor,
           "reason": "No inspected, attributable captured C observation; no uplift claim."}
    profile = None
    if path.exists():
        data = path.read_bytes()
        out.update(profile_bytes=len(data), profile_sha256=hashlib.sha256(data).hexdigest())
        try:
            profile = json.loads(data)
            if profile:
                out["availability"] = "json_present_unvalidated"
                out["top_level_shape"] = (sorted(profile.keys())
                                         if isinstance(profile, dict) else type(profile).__name__)
            else:
                out["availability"] = "empty_json"
        except (json.JSONDecodeError, UnicodeDecodeError):
            out["availability"] = "invalid_json"
    content = validate_profile_content(profile, evidence, sensor)
    out["content_and_window_validation"] = content
    out["capture_prerequisites_pass"] = (
        sensor.get("binary_digest_matches") is True
        and sensor.get("startup_valid") is True
        and sensor.get("active_before_workload") is True
        and sensor.get("active_before_stop") is True
        and sensor.get("stable_invocation_before_stop") is True
        and sensor.get("stop_completed") is True
        and sensor.get("clean_termination") is True
        and sensor.get("forced_stop") is False
        and out["availability"] == "json_present_unvalidated"
        and content["valid"])
    out["capture_validity"] = "validated" if out["capture_prerequisites_pass"] else "incomplete_or_invalid"
    # Never treat metadata-only profiles or destination sets as DNS semantics.
    return out


def main(evidence, enforce=False):
    evidence = Path(evidence)
    cells = [cell_verdict(evidence / "cases" / v / c, v, c)
             for v in ("parent", "initial", "corrected")
             for c in ("healthy", "silent", "transient", "denied")]
    global_errors = []
    if (evidence / "infrastructure-errors.json").exists():
        global_errors.append("infrastructure errors recorded; replay incomplete")
    runtime_file = evidence / "runtime/manifest.json"
    if not runtime_file.exists():
        global_errors.append("missing exact runtime manifest")
    else:
        runtime = json.loads(runtime_file.read_text())
        for result in cells:
            path = evidence / "cases" / result["variant"] / result["scenario"] / "manifest.json"
            if not path.exists():
                global_errors.append(f"missing cell manifest: {result['variant']}/{result['scenario']}")
                continue
            m = json.loads(path.read_text())
            if m["squid_image_id"] != runtime["squid_image_id"]:
                global_errors.append("Squid image drift between cells")
            if m["fixture_image_id"] != runtime["fixture_image"]["id"]:
                global_errors.append("fixture image drift between cells")
            if m["kernel"] != runtime["runner_kernel"]:
                global_errors.append("kernel drift between cells")
            expected = runtime["configs"]["configs"][result["variant"]]["runtime_sha256"]
            if m["config_sha256"] != expected:
                global_errors.append("adapted runtime config drift")
            if m.get("raw_config_sha256") != runtime["configs"]["configs"][result["variant"]]["sha256"]:
                global_errors.append("raw generated config drift")
            if m["fixture_sha256"] != runtime["harness_sha256"]["replay/fixture.py"]:
                global_errors.append("fixture implementation drift")
    cleanups = sorted(evidence.glob("cleanup-*.json"))
    if not cleanups or not json.loads(cleanups[-1].read_text()).get("complete"):
        global_errors.append("complete containment-first cleanup not established")
    behavior = {"verdict": "pass" if not global_errors and
                all(c["verdict"] == "pass" for c in cells) else "fail",
                "global_errors": global_errors, "cells": cells}
    capture = capture_verdict(evidence)
    result = {"behavior": behavior, "capture": capture,
              "historical_incident_attribution": "not established",
              "diagnostic_uplift": "not measured"}
    evidence.mkdir(parents=True, exist_ok=True)
    (evidence / "verdicts.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result, indent=2))
    if enforce and (behavior["verdict"] != "pass" or not capture["capture_prerequisites_pass"]):
        return 1
    return 0


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--evidence", default=str(ROOT / "evidence"))
    p.add_argument("--enforce", action="store_true")
    args = p.parse_args()
    sys.exit(main(args.evidence, args.enforce))
