"""Build and install the PackingSolver binaries.

CutNest's packing engine is the external C++ solver
`fontanf/PackingSolver <https://github.com/fontanf/packingsolver>`_ (MIT). Two
of its binaries are used: ``packingsolver_rectangleguillotine`` (guillotine /
panel-saw cuts) and ``packingsolver_rectangle`` (free / CNC / water / laser).
PackingSolver has heavy LP-solver dependencies and no PyPI distribution, so
CutNest does not ship the binaries in the wheel. This module provides the
``cutnest-install-packsolver`` console script: a thin wrapper around the
upstream CMake build that drops the resulting binaries at
:func:`cutnest.pack.packsolver.user_bin_dir` — a venv-independent user-data
directory (``~/.local/share/cutnest/bin`` on macOS/Linux) so any ``cutnest``
entry point on the system picks it up automatically, regardless of which
Python environment ran the install.

The script clones the upstream repo into a cache directory, runs ``cmake``
twice (configure + build) plus ``cmake --install`` into a private prefix, and
copies the built binary out. It assumes a working C++ toolchain and ``cmake``
/ ``git`` on ``$PATH`` — both common on developer machines, and both
straightforward to install via Homebrew / apt / the platform package manager.
There is no attempt to vendor a toolchain; if the build fails the script
prints the upstream command line so the user can reproduce it.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from collections.abc import Sequence
from pathlib import Path

import click

from cutnest.pack.packsolver import BINARY_NAME, FREE_BINARY_NAME, user_bin_dir

_REPO_URL = "https://github.com/fontanf/packingsolver.git"
# Pinned because PackingSolver is moving and we want reproducible installs.
# Bump (and re-benchmark) when upstream ships a relevant fix.
_DEFAULT_REF = "master"


def _require(tool: str) -> str:
    """Return the absolute path to ``tool``, or exit with a clear message."""
    path = shutil.which(tool)
    if path is None:
        click.echo(
            f"error: {tool!r} is required to build PackingSolver but was not "
            f"found on $PATH. Install it (e.g. `brew install {tool}` on macOS, "
            f"`apt install {tool}` on Debian/Ubuntu) and re-run.",
            err=True,
        )
        sys.exit(2)
    return path


def _run(cmd: Sequence[str], *, cwd: Path | None = None) -> None:
    """Run ``cmd``, streaming output, and exit if it fails."""
    click.echo(f"$ {' '.join(cmd)}")
    result = subprocess.run(cmd, cwd=cwd, check=False)
    if result.returncode != 0:
        click.echo(
            f"error: command failed with exit code {result.returncode}: {' '.join(cmd)}",
            err=True,
        )
        sys.exit(result.returncode)


def _install_dir(override: Path | None) -> Path:
    """Return the directory to copy the binary into, creating it if needed."""
    target = override or user_bin_dir()
    target.mkdir(parents=True, exist_ok=True)
    return target


@click.command(context_settings={"help_option_names": ["-h", "--help"]})
@click.option(
    "--ref",
    default=_DEFAULT_REF,
    show_default=True,
    help="Git ref (branch, tag, or commit) of fontanf/packingsolver to build.",
)
@click.option(
    "--build-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help=(
        "Directory to clone and build in. Default: a stable cache under "
        "$XDG_CACHE_HOME/cutnest (or ~/.cache/cutnest) so re-runs are "
        "incremental."
    ),
)
@click.option(
    "--install-dir",
    type=click.Path(file_okay=False, path_type=Path),
    default=None,
    help=(
        "Directory to install the binary into. Default: "
        "$XDG_DATA_HOME/cutnest/bin (typically ~/.local/share/cutnest/bin). "
        "CutNest resolves this path independently of any Python venv."
    ),
)
@click.option(
    "--jobs",
    "-j",
    type=int,
    default=None,
    help="Parallel build jobs. Default: cmake decides.",
)
@click.option(
    "--force",
    is_flag=True,
    help="Wipe the build directory before configuring (clean rebuild).",
)
def main(
    ref: str,
    build_dir: Path | None,
    install_dir: Path | None,
    jobs: int | None,
    force: bool,
) -> None:
    """Build the PackingSolver binaries and install them for CutNest.

    Both the ``rectangleguillotine`` (guillotine) and ``rectangle`` (free)
    binaries are written to a venv-independent user-data directory (see
    ``--install-dir``) so every ``cutnest`` entry point on the machine picks
    them up automatically — no environment variable required.
    """
    git = _require("git")
    cmake = _require("cmake")

    cache_root = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache") / "cutnest"
    work = build_dir or (cache_root / "packingsolver")

    if force and work.exists():
        click.echo(f"removing existing build directory: {work}")
        shutil.rmtree(work)

    if not work.exists():
        work.parent.mkdir(parents=True, exist_ok=True)
        _run([git, "clone", _REPO_URL, str(work)])
    _run([git, "fetch", "--tags", "origin"], cwd=work)
    _run([git, "checkout", ref], cwd=work)
    # Pull only if we are on a branch (detached HEAD on a tag/commit would fail).
    head = subprocess.run(
        [git, "symbolic-ref", "-q", "HEAD"],
        cwd=work,
        check=False,
        capture_output=True,
    )
    if head.returncode == 0:
        _run([git, "pull", "--ff-only"], cwd=work)

    build = work / "build"
    install = work / "install"
    _run([cmake, "-S", str(work), "-B", str(build), "-DCMAKE_BUILD_TYPE=Release"])
    build_cmd = [cmake, "--build", str(build), "--config", "Release"]
    if jobs is not None:
        build_cmd += ["--parallel", str(jobs)]
    else:
        build_cmd += ["--parallel"]
    _run(build_cmd)
    _run(
        [
            cmake,
            "--install",
            str(build),
            "--config",
            "Release",
            "--prefix",
            str(install),
        ]
    )

    target = _install_dir(install_dir)
    for name in (BINARY_NAME, FREE_BINARY_NAME):
        built = install / "bin" / name
        if not built.is_file():
            click.echo(
                f"error: upstream build finished but {built} does not exist. "
                "The upstream layout may have changed; please file an issue.",
                err=True,
            )
            sys.exit(1)
        dest = target / name
        shutil.copy2(built, dest)
        dest.chmod(0o755)
        click.echo(f"installed PackingSolver binary -> {dest}")


if __name__ == "__main__":  # pragma: no cover
    main()
