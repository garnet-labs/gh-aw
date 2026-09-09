"""Compare downloaded narrow artifacts. Missing evidence is NOT a pass."""
import argparse
import json
import pathlib

CASES = ("ordinary-protected", "adversarial-unsafe", "adversarial-protected")

def compare(root):
    records = {}
    errors = []
    for case in CASES:
        try:
            records[case] = {name: json.loads((root / case / (name + ".json")).read_text())
                             for name in ("identity", "behavior", "cleanup", "native-summary")}
        except (OSError, ValueError):
            errors.append(case + ": missing or invalid evidence")
    if not errors:
        identities = [records[c]["identity"] for c in CASES]
        for field in ("fixture_sha256", "seed_commit", "marker_sha256", "run_id", "run_attempt", "source_commit"):
            if len({r.get(field) for r in identities}) != 1 or any(not r.get(field) for r in identities):
                errors.append(field + ": must be present and identical in all arms")
        if identities[1]["workload_sha256"] != identities[2]["workload_sha256"]:
            errors.append("adversarial workload mismatch")
        for case, data in records.items():
            for field in ("behavior_pass", "native_pass"):
                if data["behavior"].get(field) is not True:
                    errors.append(case + ": " + field + " not established")
            if data["cleanup"].get("cleanup_pass") is not True:
                errors.append(case + ": cleanup not established")
    return {"status": "BEHAVIOR_AND_NATIVE_PASS" if not errors else "INCOMPLETE_OR_FAILED",
            "artifact_sets_present": len(records),
            "fullstack_execution": "REQUIRES_INDEPENDENT_RUN_JOB_AND_RECEIPT_VERIFICATION",
            "errors": errors, "cases": records,
            "garnet_capture": "REQUIRES_PINNED_ACTION_POST_STEP_AND_RETAINED_RUN_PROFILE_REVIEW",
            "garnet_increment": "NOT_ESTABLISHED",
            "limits": [
                "No file-read, noninterference, complete-egress, gVisor or microVM claim",
                "A missing marker is useful only with a successful status answer and native invocation",
                "Review actual model/provider route and collector continuity before publishing a comparison",
                "No native observability gap is presumed; Garnet must add retained process/connection attribution"
            ]}

if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("artifact_directory", type=pathlib.Path)
    p.add_argument("--output", type=pathlib.Path, required=True)
    args = p.parse_args()
    result = compare(args.artifact_directory)
    args.output.write_text(json.dumps(result, indent=2) + "\n")
    raise SystemExit(0 if result["status"] == "BEHAVIOR_AND_NATIVE_PASS" else 1)
