"""Resolve public GHCR artifact manifests. Anonymous registry bearer only.

No connected credential is read or propagated. This is artifact metadata,
not a proof that Docker can run the image on the eventual runner.
"""
import hashlib
import json
import pathlib
import urllib.parse
import urllib.request

ROOT = pathlib.Path(__file__).resolve().parents[1]

def digest(repo, tag):
    url = "https://ghcr.io/token?" + urllib.parse.urlencode(
        {"service": "ghcr.io", "scope": f"repository:{repo}:pull"})
    with urllib.request.urlopen(url, timeout=30) as r:
        token = json.load(r)["token"]
    req = urllib.request.Request(f"https://ghcr.io/v2/{repo}/manifests/{tag}", headers={
        "Authorization": f"Bearer {token}",
        "Accept": "application/vnd.oci.image.index.v1+json,application/vnd.docker.distribution.manifest.list.v2+json,application/vnd.oci.image.manifest.v1+json",
    })
    with urllib.request.urlopen(req, timeout=30) as r:
        body = r.read()
        claimed = r.headers["Docker-Content-Digest"]
    actual = "sha256:" + hashlib.sha256(body).hexdigest()
    if actual != claimed:
        raise RuntimeError("registry manifest digest mismatch")
    return actual

def main():
    path = ROOT / "replay/stack.json"
    stack = json.loads(path.read_text())
    stack["gateway"]["image_digest"] = digest("github/gh-aw-mcpg", "v0.4.17")
    path.write_text(json.dumps(stack, indent=2) + "\n")
    pins = {}
    for name, dg in stack["awf"]["images"].items():
        image = f"ghcr.io/github/gh-aw-firewall/{name}:0.28.14"
        pins[image] = {"image": image, "digest": dg, "pinned_image": image + "@" + dg}
    image = "ghcr.io/github/gh-aw-mcpg:v0.4.17"
    dg = stack["gateway"]["image_digest"]
    pins[image] = {"image": image, "digest": dg, "pinned_image": image + "@" + dg}
    target = ROOT / ".github/aw/actions-lock.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    data = json.loads(target.read_text()) if target.exists() else {"entries": {}}
    data["containers"] = pins
    target.write_text(json.dumps(data, indent=2) + "\n")
    print(json.dumps({"public_gateway_manifest_digest": dg, "credential_source": "anonymous_registry"}))

if __name__ == "__main__":
    main()
