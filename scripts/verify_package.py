"""Static checks; a pass is not a real full-stack run."""
import hashlib
import json
import pathlib
import re
from assemble import Loader
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]

def main():
    target = ROOT / "replay/fullstack.prepared.yml"
    d = yaml.load(target.read_text(), Loader=Loader)
    assert d["on"] == {"push": {"branches": ["garnet/landon-enclave-fullstack-20260909"]}}
    assert d["permissions"] == {}
    assert len(d["jobs"]) == 10
    assert list(d["jobs"]).count("seed") == 1
    assert not any(k.endswith(("safe_outputs", "detection", "conclusion")) for k in d["jobs"])
    for name, job in d["jobs"].items():
        assert job["runs-on"] == "ubuntu-24.04"
        for scope, value in job.get("permissions", {}).items():
            assert value != "write" or scope in ("copilot-requests", "id-token")
        for step in job.get("steps", []):
            uses = step.get("uses", "")
            assert not uses or re.search(r"@[0-9a-f]{40}$", uses)
        if name.endswith("_agent"):
            step = next(s for s in job["steps"] if s.get("id") == "agentic_execution")
            assert "awf --config " in step["run"]
            assert "copilot_harness.cjs" in step["run"]
            assert "--exclude-env REPLAY_MARKER" in step["run"]
            assert "--exclude-env GH_TOKEN" in step["run"]
            assert step["env"]["REPLAY_MARKER"] == "${{ needs.seed.outputs.marker }}"
            assert any(s.get("id") == "start-mcp-gateway" for s in job["steps"])
            assert any(s.get("name") == "Garnet runtime visibility" for s in job["steps"])
            for variable in ("GITHUB_TOKEN", "REPLAY_BUILTIN_TOKEN", "GARNET_API_TOKEN",
                             "ACTIONS_RUNTIME_TOKEN", "GITHUB_ENV", "GITHUB_PATH", "GITHUB_OUTPUT"):
                assert "--exclude-env " + variable in step["run"]
            assert step["run"].endswith(
                ") > /var/lib/landon-fullstack-replay/launch/agent-console.log 2>&1\n")
            index = job["steps"].index(step)
            posts = job["steps"][index + 1:]
            assert len(posts) == 5
            for post in posts:
                if "run" in post:
                    assert post["working-directory"] == "/var/lib/landon-fullstack-replay-code"
                    assert "scripts/" not in post["run"] or "/var/lib/landon-fullstack-replay-code/scripts/" in post["run"]
                    assert "${RUNNER_TEMP}/gh-aw/actions" not in post["run"]
                    assert post["env"]["PATH"] == "/usr/bin:/bin"
                    if "python3" in post["run"]:
                        assert "/usr/bin/python3 -I /var/lib/" in post["run"]
            upload = posts[-1]
            assert upload["name"] == "Upload narrow synthetic evidence only"
            assert "continue-on-error" not in upload
            assert all(p.startswith("/var/lib/landon-fullstack-publication/")
                       for p in upload["with"]["path"].splitlines())
            freeze = next(i for i, s in enumerate(job["steps"]) if s.get("name") == "Freeze reviewed host code outside agent mounts")
            assert freeze < index
            assert "secrets.GH_AW_GITHUB" not in yaml.safe_dump(job)
            assert "Append agent step summary" not in yaml.safe_dump(job)
    provenance = json.loads((ROOT / "replay/assembly.json").read_text())
    assert hashlib.sha256(target.read_bytes()).hexdigest() == provenance["assembled_sha256"]
    active = list((ROOT / ".github/workflows").glob("*.yml"))
    assert [p.name for p in active] == ["landon-engine-preflight.yml"]
    probe = yaml.load(active[0].read_text(), Loader=Loader)
    assert probe["on"] == d["on"]
    assert probe["permissions"] == {}
    assert len(probe["jobs"]) == 1
    assert "copilot-requests" in probe["jobs"]["existing-engine-access"]["permissions"]
    assert "github.sha == 'f4e6f19d612920c5b8098467fba0c57a16dbbd71'" in probe["jobs"]["existing-engine-access"]["if"]
    print(json.dumps({"static_contracts": "PASS", "real_compiler": "v0.88.7",
                      "fullstack_execution": "NOT_EXECUTED", "active_workflows": "ORIGINAL_SHA_ONLY_COMPLETED_PROBE"}))

if __name__ == "__main__":
    main()
