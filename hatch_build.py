"""Hatchling build hook: platform-tag the wheel when PackingSolver is bundled.

CutNest's Python code is pure, but the wheels produced in CI bundle the
platform-specific PackingSolver executables under ``src/cutnest/_bin/`` (see
``.github/workflows/wheels.yml`` and ``scripts/ci_build_packsolver.py``). When
those binaries are present, the wheel must carry a platform tag so each
platform's wheel ships the right binary and pip/uv install the matching one.

This hook gives such a build a ``py3-none-<platform>`` tag — Python-version
independent (the binary doesn't care about the interpreter), platform specific.
A plain source/dev build with no bundled binaries stays pure (``py3-none-any``);
those users build the binary on demand with ``cutnest-install-packsolver``.
"""

from __future__ import annotations

from pathlib import Path

from hatchling.builders.hooks.plugin.interface import BuildHookInterface


def _has_bundled_binaries(bin_dir: Path) -> bool:
    return bin_dir.is_dir() and any(
        p.is_file() and p.name != ".gitignore" for p in bin_dir.iterdir()
    )


class CustomBuildHook(BuildHookInterface):
    def initialize(self, version: str, build_data: dict) -> None:
        bin_dir = Path(self.root) / "src" / "cutnest" / "_bin"
        if not _has_bundled_binaries(bin_dir):
            return  # pure-Python build; default py3-none-any tag, binary on demand
        # A bundled binary makes the wheel impure and platform-specific. Use the
        # most specific platform tag for the build machine (e.g. the manylinux
        # glibc tag inside a manylinux container, or macosx_<target>_<arch>).
        from packaging.tags import platform_tags

        platform = next(iter(platform_tags()))
        build_data["pure_python"] = False
        build_data["tag"] = f"py3-none-{platform}"
