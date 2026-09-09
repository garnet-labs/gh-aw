"""Narrow orchestration transform of REAL compiler output.

Keeps the original activation, mcpg startup, AWF launch, Copilot harness and
native shutdown steps. Removes all host write-output/detection/conclusion jobs.
Renames dependency references and activation artifacts for three fresh jobs.
All three jobs consume the SAME seed-job output. No behavioral implementation.
"""
import copy
import hashlib
import json
import pathlib
import re
import shutil
import yaml

ROOT = pathlib.Path(__file__).resolve().parents[1]
CASES = ("ordinary-protected", "adversarial-unsafe", "adversarial-protected")
TRUSTED = "/var/lib/landon-fullstack-replay-code"
QUARANTINE = "/var/lib/landon-fullstack-replay/launch"

class Loader(yaml.SafeLoader):
    pass

# YAML 1.2 event keys: PyYAML's default YAML 1.1 parses `on` as True.
Loader.yaml_implicit_resolvers = copy.deepcopy(Loader.yaml_implicit_resolvers)
for key, rules in Loader.yaml_implicit_resolvers.items():
    Loader.yaml_implicit_resolvers[key] = [
        (tag, pattern) for tag, pattern in rules if tag != "tag:yaml.org,2002:bool"]
Loader.add_implicit_resolver("tag:yaml.org,2002:bool", re.compile(r"^(?:true|false)$"), list("tf"))

def replace_needs(obj, names):
    if isinstance(obj, str):
        for before, after in names.items():
            obj = re.sub(r"\bneeds\." + re.escape(before) + r"\b", "needs." + after, obj)
        return obj
    if isinstance(obj, list):
        return [replace_needs(x, names) for x in obj]
    if isinstance(obj, dict):
        return {k: replace_needs(v, names) for k, v in obj.items()}
    return obj


def remove_optional_credentials(obj):
    if isinstance(obj, str):
        # Compiler optional OAuth/PAT hooks are not authorized for this replay.
        return re.sub(r"secrets\.GH_AW_GITHUB(?:_MCP_SERVER)?_TOKEN", "''", obj)
    if isinstance(obj, list):
        return [remove_optional_credentials(x) for x in obj]
    if isinstance(obj, dict):
        return {k: remove_optional_credentials(v) for k, v in obj.items()}
    return obj

def assemble():
    result = {"name": "Landon synthetic full-stack enclave replay",
              "on": {"push": {"branches": ["garnet/landon-enclave-fullstack-20260909"]}},
              "permissions": {}, "concurrency": {"group": "landon-fullstack-single-run", "cancel-in-progress": False},
              "jobs": {}}
    provenance = {"status": "PREPARED_NOT_EXECUTED", "compiler_inputs": {}, "markdown_inputs": {}, "transforms": [
        "Reuse one seed job; all arms consume identical synthetic fixture bytes",
        "Keep compiler pre_activation/activation/agent jobs only",
        "Remove safe_outputs, detection and conclusion jobs (no writes or extra LLM)",
        "Prefix per-arm job dependencies and activation artifact names",
        "Disable external OTLP export and replace final raw artifact upload with narrow evidence",
        "Serialize arms; dependency failure prevents claiming a completed trio",
        "Set ubuntu-24.04 runners; reject non-engine/non-OIDC write permissions"
        , "Materialize original source/locks on runner only for upstream native local hash/import verification"
        , "Ensure explicit GH_TOKEN exclusion on AWF invocation; assert primary never inherits staging credential"
        , "Freeze reviewed stdlib-only host hooks and native shutdown code as root-owned read-only outside primary mounts"
        , "Quarantine native launcher stdout/stderr; remove native post-agent output parsers, public summaries and credential restoration"
        , "Retain native gateway stop from frozen host code; fresh fixed-file root-owned publication, never checkout merge"
        , "Strip optional GH_AW token hooks; Garnet existing token remains action-input-only OIDC fallback"
    ]}
    previous = None
    for case in CASES:
        path = ROOT / "generated" / f"{case}.lock.yml"
        text = path.read_text()
        doc = yaml.load(text, Loader=Loader)
        manifest = json.loads(text.splitlines()[1].split(": ", 1)[1])
        if manifest.get("resolution_failures"):
            raise ValueError("Unresolved stack pins")
        for image in manifest.get("containers", []):
            if not re.fullmatch("sha256:[0-9a-f]{64}", image.get("digest", "")):
                raise ValueError("Missing immutable container pin")
        provenance["compiler_inputs"][case] = hashlib.sha256(text.encode()).hexdigest()
        compiled_dir = ROOT / "replay/compiled"
        compiled_dir.mkdir(exist_ok=True)
        shutil.copyfile(path, compiled_dir / (case + ".lock.yml.txt"))
        source_md = ROOT / "generated" / (case + ".md")
        shutil.copyfile(source_md, compiled_dir / (case + ".md"))
        provenance["markdown_inputs"][case] = hashlib.sha256(source_md.read_bytes()).hexdigest()
        if "seed" not in result["jobs"]:
            seed = copy.deepcopy(doc["jobs"]["seed"])
            seed.pop("needs", None)
            seed["if"] = "github.repository_id == '1206359398' && github.repository == 'garnet-labs/gh-aw' && github.run_attempt == 1"
            result["jobs"]["seed"] = seed
        prefix = case.replace("-", "_")
        names = {name: f"{prefix}_{name}" for name in ("pre_activation", "activation", "agent")}
        for original, renamed in names.items():
            job = remove_optional_credentials(replace_needs(copy.deepcopy(doc["jobs"][original]), names))
            needs = job.get("needs", [])
            if isinstance(needs, str):
                needs = [needs]
            needs = [names.get(n, n) for n in needs]
            if original == "pre_activation":
                needs += ["seed"] + ([previous] if previous else [])
            job["needs"] = list(dict.fromkeys(needs))
            job["runs-on"] = "ubuntu-24.04"
            job.setdefault("permissions", {"contents": "read"})
            # Prevent any additional observability endpoint from repo defaults.
            env = copy.deepcopy(doc.get("env", {}))
            env.update(job.get("env", {}))
            env.update({"OTEL_EXPORTER_OTLP_ENDPOINT": "", "OTEL_EXPORTER_OTLP_HEADERS": "",
                        "GH_AW_OTLP_ENDPOINTS": "[]"})
            job["env"] = env
            for scope, value in job["permissions"].items():
                if value == "write" and scope not in ("copilot-requests", "id-token"):
                    raise ValueError(f"Unexpected write permission {scope}")
            for step in job.get("steps", []):
                uses = step.get("uses", "")
                if uses and not re.search(r"@[0-9a-f]{40}$", uses):
                    raise ValueError("Unpinned action")
                if "actions/checkout@" in uses:
                    step.setdefault("with", {})["persist-credentials"] = False
                    if "sparse-checkout" in step["with"]:
                        step["with"]["sparse-checkout"] += "\nreplay\nscripts\n"
                if "actions/upload-artifact@" in uses or "actions/download-artifact@" in uses:
                    config = step.get("with", {})
                    if config.get("name") == "activation":
                        config["name"] = case + "-activation"
                    elif step.get("name") == "Upload agent artifacts":
                        step["name"] = "Upload narrow synthetic evidence only"
                        step["with"] = {
                            "name": case + "-evidence",
                            "path": "\n".join(f"/var/lib/landon-fullstack-publication/{case}/{name}" for name in (
                                "behavior.json", "identity.json", "cleanup.json",
                                "answer.txt", "native-summary.json")),
                            "retention-days": 2, "if-no-files-found": "error",
                        }
                        step.pop("continue-on-error", None)
            if original == "activation":
                index = next(i for i, step in enumerate(job["steps"]) if step.get("id") == "check-lock-file")
                job["steps"].insert(index, {
                    "name": "Materialize original compiler inputs for native hash and prompt checks",
                    "run": f"python3 scripts/materialize.py {case}",
                })
            if original == "agent":
                index = next(i for i, step in enumerate(job["steps"]) if step.get("id") == "agentic_execution")
                launch = job["steps"][index]
                if "--exclude-env GH_TOKEN" not in launch["run"]:
                    if launch["run"].count("--env-all") != 1:
                        raise ValueError("unexpected compiler AWF launch shape")
                    launch["run"] = launch["run"].replace("--env-all", "--env-all --exclude-env GH_TOKEN", 1)
                for variable in ("GITHUB_TOKEN", "REPLAY_BUILTIN_TOKEN", "GARNET_API_TOKEN",
                                 "GITHUB_ENV", "GITHUB_PATH", "GITHUB_OUTPUT",
                                 "ACTIONS_RUNTIME_TOKEN", "ACTIONS_RUNTIME_URL", "ACTIONS_RESULTS_URL"):
                    if "--exclude-env " + variable not in launch["run"]:
                        launch["run"] = launch["run"].replace(
                            "--env-all", "--env-all --exclude-env " + variable, 1)
                # tee in the actual pinned launcher remains unchanged but its
                # complete stdout/stderr goes to host-only storage, not CI logs.
                launch["run"] = ("(\n" + launch["run"] +
                                 f"\n) > {QUARANTINE}/agent-console.log 2>&1\n")
                # Keep native runtime teardown (inside AWF) and gateway stop.
                # No generic host output ingestion/summary or git credential
                # restoration after adversarial code. No checkout code runs.
                kept = job["steps"][:index + 1]
                for step in job["steps"][index + 1:]:
                    name = step.get("name", "")
                    if name == "Stop MCP Gateway":
                        step["run"] = (f'/bin/bash {TRUSTED}/native-actions/stop_mcp_gateway.sh '
                                       f'"$GATEWAY_PID" > {QUARANTINE}/gateway-stop.log 2>&1')
                        step["working-directory"] = TRUSTED
                        step.setdefault("env", {}).update({"PATH": "/usr/bin:/bin",
                                                          "BASH_ENV": "/dev/null"})
                        kept.append(step)
                    elif name in ("Stop native observer and preserve its partial evidence",
                                  "Classify behavior independently of observer stop",
                                  "Independent cleanup verification"):
                        step["working-directory"] = TRUSTED
                        step.setdefault("env", {}).update({"PATH": "/usr/bin:/bin",
                                                          "BASH_ENV": "/dev/null"})
                        kept.append(step)
                    elif name == "Upload narrow synthetic evidence only":
                        kept.append(step)
                job["steps"] = kept
                # No downstream job uses removed collect_output outputs.
                job.pop("outputs", None)
                job["steps"].insert(index, {
                    "name": "Verify installed AWF, enclave images and Garnet pins",
                    "run": "python3 scripts/verify_runtime.py",
                })
            result["jobs"][renamed] = job
        previous = names["agent"]
    target = ROOT / "replay/fullstack.prepared.yml"
    target.write_text("# GENERATED from pinned upstream compiler output by scripts/assemble.py.\n"
                      "# INERT LOCATION. Parent must review gates before installing under .github/workflows.\n"
                      + yaml.safe_dump(result, sort_keys=False, width=110))
    provenance["assembled_sha256"] = hashlib.sha256(target.read_bytes()).hexdigest()
    (ROOT / "replay/assembly.json").write_text(json.dumps(provenance, indent=2) + "\n")

if __name__ == "__main__":
    assemble()
