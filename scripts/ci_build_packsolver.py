#!/usr/bin/env python3
"""Build the PackingSolver binaries and copy them into a destination directory.

Standalone (stdlib only) so it can run inside a cibuildwheel ``before-all`` step
*before* CutNest itself is installed. It clones ``fontanf/packingsolver`` at a
pinned commit and runs the upstream CMake build — which ``FetchContent``-pulls
Boost, HiGHS, and the fontanf solver libraries, so no system packages beyond a
C++ toolchain, CMake, and git are required — then copies the two binaries
CutNest wraps into ``dest`` under their plain (extension-less) names, which is
what :func:`cutnest.pack.packsolver._binary` looks for in the bundled
``cutnest/_bin/`` directory.

Usage::

    python scripts/ci_build_packsolver.py <dest-dir> [--ref REF] [--jobs N]

This duplicates the build sequence in :mod:`cutnest.install_packsolver` rather
than importing it, because in ``before-all`` the package (and its dependencies)
are not yet importable.
"""

from __future__ import annotations

import argparse
import os
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

REPO_URL = "https://github.com/fontanf/packingsolver.git"
# Pinned to the commit verified working locally. Bump deliberately and
# re-validate the produced wheels (the bundled binary is the engine).
DEFAULT_REF = "da2af179be175dfc63d987939774bcf26d91a3da"
# Keep in sync with cutnest.pack.packsolver.BINARY_NAME / FREE_BINARY_NAME.
BINARIES = ("packingsolver_rectangleguillotine", "packingsolver_rectangle")


def _run(cmd: list[str], cwd: Path | None = None) -> None:
    print("$", " ".join(map(str, cmd)), flush=True)
    subprocess.run(cmd, cwd=cwd, check=True)


def _require(tool: str) -> str:
    path = shutil.which(tool)
    if path is None:
        sys.exit(f"error: {tool!r} is required to build PackingSolver but is not on PATH")
    return path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dest", type=Path, help="directory to copy the binaries into")
    parser.add_argument("--ref", default=DEFAULT_REF, help="git ref of fontanf/packingsolver")
    parser.add_argument("--jobs", type=int, default=None, help="parallel build jobs")
    args = parser.parse_args()

    dest = args.dest.resolve()
    dest.mkdir(parents=True, exist_ok=True)

    git = _require("git")
    cmake = _require("cmake")

    work = Path(tempfile.mkdtemp(prefix="packingsolver-"))
    src = work / "packingsolver"
    _run([git, "clone", REPO_URL, str(src)])
    _run([git, "checkout", args.ref], cwd=src)

    build = src / "build"
    prefix = src / "install"
    configure = [cmake, "-S", str(src), "-B", str(build), "-DCMAKE_BUILD_TYPE=Release"]
    # Honour the macOS deployment target cibuildwheel exports, so the binary's
    # minimum-OS matches the wheel's platform tag.
    deployment = os.environ.get("MACOSX_DEPLOYMENT_TARGET")
    if deployment:
        configure.append(f"-DCMAKE_OSX_DEPLOYMENT_TARGET={deployment}")
    _run(configure)

    build_cmd = [cmake, "--build", str(build), "--config", "Release"]
    build_cmd += ["--parallel", str(args.jobs)] if args.jobs else ["--parallel"]
    _run(build_cmd)
    _run([cmake, "--install", str(build), "--config", "Release", "--prefix", str(prefix)])

    bindir = prefix / "bin"
    for name in BINARIES:
        built = bindir / name
        if not built.is_file():
            built = bindir / f"{name}.exe"  # Windows
        if not built.is_file():
            sys.exit(f"error: expected built binary not found: {bindir / name}[.exe]")
        # Copy under the plain (extension-less) name the resolver expects, so
        # the lookup is identical across platforms.
        target = dest / name
        shutil.copy2(built, target)
        os.chmod(target, 0o755)
        print(f"installed {target} ({target.stat().st_size} bytes)", flush=True)


if __name__ == "__main__":
    main()
