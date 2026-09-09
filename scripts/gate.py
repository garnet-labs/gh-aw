"""No credential reads, external writes, or inference about engine entitlement."""
import json
import os
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[1]

def runtime_errors(approval, env):
    errors = []
    expected = {
        "GITHUB_REPOSITORY": "garnet-labs/gh-aw",
        "GITHUB_REPOSITORY_ID": "1206359398",
        "GITHUB_REF": "refs/heads/garnet/landon-enclave-fullstack-20260909",
        "GITHUB_EVENT_NAME": "push",
        "GITHUB_RUN_ATTEMPT": "1",
    }
    for key, value in expected.items():
        if env.get(key) != value:
            errors.append(f"unexpected {key}")
    for key in ("execute", "synthetic_source_substitution_accepted",
                "engine_auth_observed", "garnet_remote_telemetry_approved"):
        if approval.get(key) is not True:
            errors.append(f"approval missing: {key}")
    sha = approval.get("reviewed_commit")
    if not isinstance(sha, str) or not re.fullmatch("[0-9a-f]{40}", sha):
        errors.append("reviewed commit missing")
    # This SHA syntax check and env flag are NOT crypto/authentication. Parent's
    # detached guard must bind the complete activation source/tree and delta,
    # workflow, repo ID/ref/event and one-shot scope before any publication.
    if env.get("REPLAY_SIGNED_PREFLIGHT_VERIFIED") != "true":
        errors.append("parent signed-preflight verification not supplied")
    stack = json.loads((ROOT / "replay/stack.json").read_text())
    if not stack["gateway"]["image_digest"]:
        errors.append("gateway image digest unresolved")
    return errors

if __name__ == "__main__":
    approval = json.loads((ROOT / "replay/approval.json").read_text())
    errors = runtime_errors(approval, os.environ)
    if errors:
        print(json.dumps({"status": "BLOCKED_NOT_EXECUTED", "reasons": errors}, indent=2))
        sys.exit(2)
    print('{"status":"prerequisites_accepted_not_execution_evidence"}')
