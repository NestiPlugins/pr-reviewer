#!/usr/bin/env python3
"""Install-time image preparation for the pr-reviewer plugin (``nesti /plugin install|update``).

Needs no secrets and starts no service. The image ``nesti-pr-reviewer:<NESTI_PLUGIN_SHA>`` is
reused when that tag exists; otherwise it is built from service/Dockerfile with service/ as the
only build context (python:3.12-slim plus one file, so the build takes seconds). Python 3.6+,
standard library only.
"""

import os
import re
import subprocess
import sys
from typing import Callable, Dict, List, Mapping, Optional, Tuple

IMAGE_REPO = "nesti-pr-reviewer"
BUILD_TIMEOUT = 1800
SHA_RE = re.compile(r"^[0-9a-f]{7,64}$")
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

Runner = Callable[..., Tuple[int, str]]


def run(argv: List[str], cwd: Optional[str] = None, env: Optional[Mapping[str, str]] = None,
        timeout: Optional[float] = None, capture: bool = True) -> Tuple[int, str]:
    """Run argv without a shell; (exit code, stdout plus stderr on failure). 124 = timeout, 127 = not found."""
    full_env = dict(os.environ)
    full_env.update(env or {})
    try:
        if not capture:
            return subprocess.run(argv, cwd=cwd, env=full_env, timeout=timeout).returncode, ""
        proc = subprocess.run(argv, cwd=cwd, env=full_env, timeout=timeout, stdout=subprocess.PIPE,
                              stderr=subprocess.PIPE, encoding="utf-8", errors="replace")
    except FileNotFoundError:
        return 127, "%s: command not found" % argv[0]
    except subprocess.TimeoutExpired:
        return 124, "timed out after %s s" % timeout
    return proc.returncode, proc.stdout if proc.returncode == 0 else proc.stdout + proc.stderr


def image(sha: str) -> str:
    """The image tag for a package revision; compose.yml names it via ${NESTI_PLUGIN_SHA}."""
    return "%s:%s" % (IMAGE_REPO, sha)


def main(env: Optional[Dict[str, str]] = None, runner: Optional[Runner] = None, root: str = ROOT) -> int:
    """0 when the image is ready (reused or built), 1 otherwise."""
    env = dict(os.environ) if env is None else env
    runner = runner or run
    sha = env.get("NESTI_PLUGIN_SHA", "")
    if not SHA_RE.match(sha):
        print("pr-reviewer prepare: NESTI_PLUGIN_SHA is not set; run it through 'nesti /plugin install'",
              file=sys.stderr)
        return 1
    tag = image(sha)
    if runner(["docker", "image", "inspect", "--format", "{{.Id}}", tag])[0] == 0:
        print("pr-reviewer prepare: reusing %s" % tag)
        return 0
    service = os.path.join(root, "service")
    code, _ = runner(["docker", "build", "--label", "org.opencontainers.image.revision=%s" % sha, "-t", tag,
                      "-f", os.path.join(service, "Dockerfile"), service], timeout=BUILD_TIMEOUT, capture=False)
    if code:
        print("pr-reviewer prepare: docker build failed (exit %d)" % code, file=sys.stderr)
        return 1
    print("pr-reviewer prepare: built %s" % tag)
    return 0


if __name__ == "__main__":
    sys.exit(main())
