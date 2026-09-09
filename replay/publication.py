#!/usr/bin/env python3
"""Fail-closed artifact staging. Raw evidence is NEVER directly uploaded.

Reads known step-only tokens and Jibril's runtime-issued token into memory
solely to screen publication candidates. Never writes, logs, hashes, or
publishes token values or the service environment file. Uncertifiable raw
capture stays quarantined in evidence/garnet on the ephemeral runner.
"""
import base64
import gzip
import hashlib
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
from urllib.parse import quote

ROOT = Path(__file__).resolve().parents[1]
SENSITIVE_NAME = re.compile(r"(TOKEN|PASSWORD|SECRET|CREDENTIAL|API_KEY|AUTHORIZATION|COOKIE)", re.I)
SUSPECT = re.compile(rb"(?:Bearer\s+[A-Za-z0-9._~+/=-]{12,}|"
                     rb"gh[pousr]_[A-Za-z0-9]{20,}|"
                     rb"github_pat_[A-Za-z0-9_]{20,}|Basic\s+[A-Za-z0-9+/=]{12,})", re.I)
SAFE_TOP = {
    "verdicts.json", "capture-window.json", "capture-window-end.json",
    "job-budget.json", "infrastructure-errors.json", "functional-preflight.json",
}


def variants(secret):
    if not secret:
        return set()
    raw = secret.encode()
    return {raw, base64.b64encode(raw), base64.urlsafe_b64encode(raw),
            quote(secret, safe="").encode(),
            json.dumps(secret)[1:-1].encode(), raw.hex().encode()}


def contains_secret(data, secrets, scan_patterns=True):
    if any(v in data for s in secrets for v in variants(s)):
        return True
    if scan_patterns and SUSPECT.search(data):
        return True
    # Unknown credentials in structured capture must also cause quarantine.
    if scan_patterns:
        try:
            obj = json.loads(data)
        except (ValueError, UnicodeDecodeError):
            obj = None
        def visit(value):
            if isinstance(value, dict):
                for key, child in value.items():
                    if SENSITIVE_NAME.search(str(key)) and isinstance(child, str):
                        if child and child not in ("***", "[REDACTED]", "<redacted>"):
                            return True
                    if visit(child):
                        return True
            elif isinstance(value, list):
                return any(visit(child) for child in value)
            return False
        if visit(obj):
            return True
    return False


def credentials():
    api = os.environ.get("REPLAY_GARNET_TOKEN", "")
    github = os.environ.get("REPLAY_GITHUB_TOKEN", "")
    known = [s for s in (api, github) if s]
    step_ready = bool(api and github and min(len(api), len(github)) >= 8)
    runtime_ready = False
    try:
        result = subprocess.run(["sudo", "cat", "/etc/default/jibril"],
                                capture_output=True, timeout=10, text=True)
        values = {}
        if result.returncode == 0:
            for line in result.stdout.splitlines():
                if "=" not in line or line.startswith("#"):
                    continue
                key, value = line.split("=", 1)
                if SENSITIVE_NAME.search(key):
                    values[key] = value.strip().strip("\"'")
                    if values[key]:
                        known.append(values[key])
            runtime_ready = (values.get("GARNET_API_TOKEN") == api
                             and values.get("GITHUB_TOKEN") == github
                             and bool(values.get("GARNET_AGENT_TOKEN")))
        # The envfile content is never returned, written, printed, or uploaded.
    except (OSError, subprocess.TimeoutExpired):
        pass
    return set(known), step_ready, runtime_ready


def safe_candidate(relative):
    parts = relative.parts
    if len(parts) == 1:
        return relative.name in SAFE_TOP or relative.name.startswith("cleanup-")
    if parts[0] == "configs":
        return len(parts) == 2 and relative.suffix in (".conf", ".json")
    if parts[0] == "runtime":
        return str(relative) in ("runtime/manifest.json",
                                  "runtime/preparation.json",
                                  "runtime/squid-version-packages.txt")
    if parts[0] == "setup":
        return (len(parts) == 3 and parts[1] == "probes"
                and relative.suffix in (".log", ".json"))
    if parts[0] == "garnet":
        return str(relative) in ("garnet/capture-status.json", "garnet/unit-samples.jsonl")
    if parts[0] == "cases":
        return (len(parts) >= 4 and parts[1] in ("parent", "initial", "corrected")
                and parts[2] in ("healthy", "silent", "transient", "denied")
                and (parts[3] in ("ground-truth", "client", "squid-native")
                     or relative.name in ("manifest.json", "client-exit.json")))
    return False


def archive_clear(path, expected_sha256, known):
    """Inspect Docker-save members, including gzip blobs, without extraction.

    Only known credential values are meaningful in binary packages; generic
    token examples in installed software are not secrets. Also require the
    exact archive hash recorded BEFORE sensor/token creation.
    """
    if hashlib.sha256(path.read_bytes()).hexdigest() != expected_sha256:
        return False
    budget = 512 * 1024 * 1024
    try:
        with tarfile.open(path, "r:*") as archive:
            for member in archive:
                if not member.isfile():
                    continue
                if member.size > budget:
                    return False
                data = archive.extractfile(member).read()
                budget -= len(data)
                if contains_secret(data, known, scan_patterns=False):
                    return False
                if data.startswith(b"\x1f\x8b"):
                    import io
                    with gzip.GzipFile(fileobj=io.BytesIO(data)) as compressed:
                        expanded = compressed.read(budget + 1)
                    if len(expanded) > budget:
                        return False
                    budget -= len(expanded)
                    if contains_secret(expanded, known, scan_patterns=False):
                        return False
        return True
    except (OSError, tarfile.TarError, ValueError):
        return False


def stage(evidence, safe_dir, raw_dir, known, step_ready, runtime_ready):
    evidence, safe_dir, raw_dir = map(Path, (evidence, safe_dir, raw_dir))
    # Refuse existing stage directories rather than accidentally re-uploading
    # stale unreviewed files after a failed prior invocation.
    if safe_dir.exists() or raw_dir.exists():
        raise RuntimeError("artifact staging already exists; refusing reuse")
    safe_dir.mkdir(parents=True)
    report = {"known_step_credentials_available": step_ready,
              "runtime_credential_set_available": runtime_ready,
              "safe_files": 0, "safe_blocked_files": 0,
              "raw_capture": "quarantined", "raw_files": 0,
              "raw_reason": "runtime credential set unavailable",
              "raw_runtime_archive": "quarantined"}
    if step_ready:
        for path in sorted(evidence.rglob("*")):
            if not path.is_file() or path.is_symlink():
                continue
            rel = path.relative_to(evidence)
            if not safe_candidate(rel):
                continue
            data = path.read_bytes()
            if contains_secret(data, known):
                report["safe_blocked_files"] += 1
                continue
            dest = safe_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
            report["safe_files"] += 1
        archive = evidence / "runtime/squid-image.tar"
        manifest = evidence / "runtime/manifest.json"
        if archive.exists() and manifest.exists():
            expected = json.loads(manifest.read_text()).get("squid_archive_sha256")
            if expected and archive_clear(archive, expected, known):
                dest = safe_dir / "runtime/squid-image.tar"
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(archive, dest)
                report["raw_runtime_archive"] = "pre-capture hash verified; members screened for known credentials"
                report["safe_files"] += 1
    candidates = [p for p in sorted((evidence / "garnet").glob("*"))
                  if p.is_file() and not p.is_symlink()
                  and p.name in ("jibril.profile.json", "jibril.profiler.out",
                                 "jibril.log", "jibril.err", "jibril.out")]
    if step_ready and runtime_ready and candidates:
        clean = all(not contains_secret(p.read_bytes(), known) for p in candidates)
        if clean:
            raw_dir.mkdir(parents=True)
            for p in candidates:
                shutil.copyfile(p, raw_dir / p.name)
            report.update(raw_capture="cleared_for_publication", raw_reason="known values and credential patterns absent",
                          raw_files=len(candidates))
        else:
            report["raw_reason"] = "credential match or unclassified credential-shaped content"
    elif not candidates:
        report["raw_reason"] = "no capture files"
    report["publication_verdict"] = ("pass" if step_ready and
                                     report["safe_blocked_files"] == 0 else "blocked")
    # This fixed-schema report contains no values, offsets, excerpts, or
    # credential fingerprints, including on all failure paths.
    (safe_dir / "publication-report.json").write_text(json.dumps(report, indent=2) + "\n")
    return report


if __name__ == "__main__":
    known, ready, runtime_ready = credentials()
    result = stage(ROOT / "evidence", ROOT / "publication-safe",
                   ROOT / "publication-capture", known, ready, runtime_ready)
    print(json.dumps(result, indent=2))
    raise SystemExit(0 if result["publication_verdict"] == "pass" else 1)
