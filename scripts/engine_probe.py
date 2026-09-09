"""One read-only supported AWF Copilot /models validation probe.

Execute only in authorized CI with the built-in scoped github.token.
No token/body is printed, written, or forwarded to any other service.
Catalog access is not a successful model inference or a full-stack result.
"""
import json
import os
import pathlib
import urllib.error
import urllib.request

EXPECTED = {
    "GITHUB_REPOSITORY": "garnet-labs/gh-aw",
    "GITHUB_REPOSITORY_ID": "1206359398",
    "GITHUB_REF": "refs/heads/garnet/landon-enclave-fullstack-20260909",
    "GITHUB_EVENT_NAME": "push",
    "GITHUB_RUN_ATTEMPT": "1",
}

class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        # Never forward the scoped credential to a redirect destination.
        return None

def main():
    if any(os.environ.get(k) != v for k, v in EXPECTED.items()):
        raise SystemExit("Not the approved one-attempt branch context")
    token = os.environ.pop("COPILOT_GITHUB_TOKEN", "")
    if not token:
        raise SystemExit("Built-in scoped engine credential missing")
    request = urllib.request.Request("https://api.githubcopilot.com/models", headers={
        "Authorization": "Bearer " + token,
        "X-GitHub-Api-Version": "2026-07-01",
        "Copilot-Integration-Id": "agentic-workflows",
        "Accept": "application/json",
    }, method="GET")
    status = None
    count = None
    try:
        with urllib.request.build_opener(NoRedirect()).open(request, timeout=30) as response:
            status = response.status
            body = json.load(response)
            items = body.get("data", body.get("models", [])) if isinstance(body, dict) else []
            count = len(items) if isinstance(items, list) else None
    except urllib.error.HTTPError as error:
        status = error.code  # Never publish server body which might echo auth.
    except (urllib.error.URLError, TimeoutError, ValueError):
        pass
    passed = status == 200 and count is not None and count > 0
    result = {"probe": "upstream_Copilot_models_validation", "http_status": status,
              "catalog_count": count, "catalog_access": passed,
              "model_inference": "NOT_TESTED", "fullstack": "NOT_EXECUTED",
              "run_id": os.environ.get("GITHUB_RUN_ID"), "attempt": os.environ.get("GITHUB_RUN_ATTEMPT")}
    out = pathlib.Path("out/probe")
    out.mkdir(parents=True, exist_ok=True)
    (out / "engine-probe.json").write_text(json.dumps(result, indent=2) + "\n")
    print(json.dumps(result))
    raise SystemExit(0 if passed else 1)

if __name__ == "__main__":
    main()
