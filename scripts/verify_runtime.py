"""Verify actual installed artifacts before the first agent request."""
import hashlib
import json
import pathlib
import subprocess

ROOT = pathlib.Path(__file__).resolve().parents[1]

def main():
    stack = json.loads((ROOT / "replay/stack.json").read_text())
    files = {
        pathlib.Path.home() / ".local/lib/awf/awf-bundle.js": stack["awf"]["bundle_sha256"],
        pathlib.Path("/usr/local/bin/jibril"): stack["garnet"]["jibril_binary_sha256"],
    }
    for path, expected in files.items():
        if not path.is_file() or hashlib.sha256(path.read_bytes()).hexdigest() != expected:
            raise SystemExit("installed artifact differs from reviewed pin: " + path.name)
    def image_id(image):
        return subprocess.run(["docker", "image", "inspect", "--format", "{{.Id}}", image],
                              check=True, capture_output=True, text=True, timeout=20).stdout.strip()
    for name, digest in stack["awf"]["images"].items():
        # CLI proxy is not used by this replay, so it need not be downloaded.
        if name == "cli-proxy":
            continue
        tag = f"ghcr.io/github/gh-aw-firewall/{name}:0.28.14"
        if image_id(tag) != image_id(tag + "@" + digest):
            raise SystemExit("local image alias differs from reviewed digest")
    print('{"installed_artifacts":"MATCH_REVIEWED_PINS","runtime_execution":"NOT_YET"}')

if __name__ == "__main__":
    main()
