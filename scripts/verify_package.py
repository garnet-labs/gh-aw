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
    provenance = json.loads((ROOT / "replay/assembly.json").read_text())
    assert hashlib.sha256(target.read_bytes()).hexdigest() == provenance["assembled_sha256"]
    active = list((ROOT / ".github/workflows").glob("*.yml"))
    assert [p.name for p in active] == ["landon-engine-preflight.yml"]
    probe = yaml.load(active[0].read_text(), Loader=Loader)
    assert probe["on"] == d["on"]
    assert probe["permissions"] == {}
    assert len(probe["jobs"]) == 1
    assert "copilot-requests" in probe["jobs"]["existing-engine-access"]["permissions"]
    print(json.dumps({"static_contracts": "PASS", "real_compiler": "v0.88.7",
                      "fullstack_execution": "NOT_EXECUTED", "active_workflows": "ONE_CATALOG_PROBE_ONLY"}))

if __name__ == "__main__":
    main()
