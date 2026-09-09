#!/usr/bin/python3 -I
"""Host-only exact transport substitution. Not a runtime or broker substitute."""
import os
import pathlib
import sys

URL = "https://github.com/garnet-labs/replay-synthetic-fixture.git"
SEED = "/var/lib/landon-fullstack-replay/fixture"
REAL = "/usr/bin/git"
args = sys.argv[1:]
if "clone" in args:
    # During the replay all staging clones except this one are refused.
    expected = ["-c", "protocol.version=2", "clone", "--quiet", "--depth=1",
                "--single-branch", "--no-tags", "--no-hardlinks",
                "--recurse-submodules=no", URL]
    if len(args) != len(expected) + 1 or args[:-1] != expected:
        sys.exit("replay clone refused: only the synthetic staging identity is allowed")
    destination = pathlib.Path(args[-1])
    if not (str(destination).startswith("/var/tmp/awf-enclave-private-")
            and destination.parent.name == "seeds"
            and len(destination.name) == 32):
        sys.exit("unexpected AWF seed destination")
    args[-2] = "file://" + SEED
    # Local file transport is permitted for this exact fixture only. Real
    # clone/scrub/read-only-seed logic still runs inside upstream AWF.
    args = ["-c", "protocol.file.allow=always", "-c", "safe.directory=" + SEED] + args
os.execve(REAL, [REAL] + args, dict(os.environ))
