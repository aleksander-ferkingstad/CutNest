"""Tests for the ``cutnest-install-packsolver`` helper and the resolver path.

We do not actually build PackingSolver (that needs a C++ toolchain plus several
minutes). Instead we cover the surface that breaks user installs in practice:
help text wires up, missing build tools fail with a clear message, a
mocked-out happy path copies the binary into the user-data dir, and the
resolver actually picks it up from there.
"""

from __future__ import annotations

import stat
from pathlib import Path
from unittest.mock import patch

from click.testing import CliRunner

from cutnest import install_packsolver
from cutnest.install_packsolver import main
from cutnest.pack import packsolver


def test_help_lists_options() -> None:
    runner = CliRunner()
    result = runner.invoke(main, ["--help"])
    assert result.exit_code == 0
    assert "--ref" in result.output
    assert "--build-dir" in result.output
    assert "--install-dir" in result.output
    assert "--force" in result.output


def test_missing_git_fails_with_actionable_message() -> None:
    runner = CliRunner()
    with patch("cutnest.install_packsolver.shutil.which", return_value=None):
        result = runner.invoke(main, [])
    assert result.exit_code == 2
    assert "git" in result.output
    assert "$PATH" in result.output


def test_happy_path_installs_to_user_dir_and_resolver_finds_it(tmp_path: Path, monkeypatch) -> None:
    """End-to-end with all subprocesses stubbed: both upstream-built binaries at
    ``<build_dir>/install/bin/`` must land in ``--install-dir`` AND be
    discoverable by :func:`packsolver._binary`.
    """
    build_dir = tmp_path / "ps"
    install_bin = build_dir / "install" / "bin"
    install_bin.mkdir(parents=True)
    for name in (packsolver.BINARY_NAME, packsolver.FREE_BINARY_NAME):
        (install_bin / name).write_text("#!/bin/sh\necho fake\n")

    dest_dir = tmp_path / "user-bin"

    def fake_which(tool: str) -> str:
        return f"/usr/bin/{tool}"

    def fake_run(cmd, cwd=None):  # type: ignore[no-untyped-def]
        return None

    def fake_symbolic_ref(*args, **kwargs):  # type: ignore[no-untyped-def]
        # Pretend we are on a detached HEAD so the script skips `git pull`.
        class _R:
            returncode = 1

        return _R()

    monkeypatch.setattr(install_packsolver.shutil, "which", fake_which)
    monkeypatch.setattr(install_packsolver, "_run", fake_run)
    monkeypatch.setattr(install_packsolver.subprocess, "run", fake_symbolic_ref)
    # The script asserts the build dir already exists (it would otherwise be
    # cloned). Pre-creating it makes the clone branch a no-op.
    build_dir.mkdir(exist_ok=True)

    runner = CliRunner()
    result = runner.invoke(
        main,
        ["--build-dir", str(build_dir), "--install-dir", str(dest_dir)],
    )
    assert result.exit_code == 0, result.output

    copied = dest_dir / packsolver.BINARY_NAME
    copied_free = dest_dir / packsolver.FREE_BINARY_NAME
    for path in (copied, copied_free):
        assert path.is_file()
        assert path.stat().st_mode & stat.S_IXUSR

    # And the runtime resolver must pick both up from the user-data dir,
    # independent of the env var or any bundled binary.
    monkeypatch.delenv("CUTNEST_PACKINGSOLVER_BIN", raising=False)
    monkeypatch.setattr(packsolver, "user_bin_dir", lambda: dest_dir)
    assert packsolver._binary() == str(copied)
    assert packsolver.available() is True
    assert packsolver._binary(packsolver.FREE_BINARY_NAME) == str(copied_free)
    assert packsolver.available_free() is True


def test_user_bin_dir_respects_xdg_data_home(tmp_path: Path, monkeypatch) -> None:
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "data"))
    # Force the POSIX branch even if tests happen to run on Windows.
    monkeypatch.setattr(packsolver.sys, "platform", "linux")
    assert packsolver.user_bin_dir() == tmp_path / "data" / "cutnest" / "bin"
