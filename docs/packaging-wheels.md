[← Back to README](../README.md)

# Packaging: wheels that bundle the PackingSolver binaries

CutNest's packing engine is the external C++ solver
[fontanf/PackingSolver](https://github.com/fontanf/packingsolver). To make
`uv tool install cutnest` / `pip install cutnest` ship the engine with no
separate build step, CI builds **per-platform wheels that bundle the two
PackingSolver binaries** under `cutnest/_bin/`. At runtime
`cutnest.pack.packsolver._binary` resolves them from there (its third lookup,
after `$CUTNEST_PACKINGSOLVER_BIN` and the `~/.local/share/cutnest/bin` user
dir), so a wheel install is zero-config.

## How a wheel is built

Driven by [`.github/workflows/wheels.yml`](../.github/workflows/wheels.yml) +
`[tool.cibuildwheel]` in [`pyproject.toml`](../pyproject.toml):

1. **`before-all`** runs [`scripts/ci_build_packsolver.py`](../scripts/ci_build_packsolver.py)
   once per platform. It clones PackingSolver at a pinned commit and runs the
   upstream CMake build (which `FetchContent`-pulls Boost, HiGHS, and the
   fontanf solver libraries — no system packages needed beyond a C++ toolchain,
   CMake, and git), then copies the two binaries into `src/cutnest/_bin/` under
   their plain (extension-less) names.
2. **`artifacts = ["src/cutnest/_bin/*"]`** tells hatchling to include those
   git-ignored binaries in the wheel.
3. **[`hatch_build.py`](../hatch_build.py)** detects the bundled binaries and
   tags the wheel `py3-none-<platform>` — Python-version independent (the binary
   doesn't care about the interpreter), platform specific. A plain build with no
   bundled binaries stays `py3-none-any`.
4. **`test-command`** asserts `packsolver.available()` and `available_free()`
   from the freshly installed wheel.

The matrix covers manylinux_2_28 x86_64 (Linux), macOS arm64 + x86_64, and
win_amd64.

## Platforms and tags

| runner | wheel tag |
| --- | --- |
| `ubuntu-latest` (manylinux_2_28 container) | `py3-none-manylinux_2_28_x86_64` |
| `macos-14` | `py3-none-macosx_11_0_arm64` |
| `macos-13` | `py3-none-macosx_10_13_x86_64` (or runner default target) |
| `windows-latest` | `py3-none-win_amd64` |

## Status / caveats

- **Artifacts only.** The workflow uploads wheels as GitHub Actions artifacts on
  manual dispatch and on `v*` tags. There is **no PyPI publish step yet**; wiring
  trusted publishing (OIDC) is a deliberate follow-up once the wheels are
  confirmed good on each platform.
- **Windows is unverified.** Building Boost + HiGHS + the fontanf libraries under
  MSVC is the riskiest leg and could not be validated locally; the first CI run
  may need iteration (build flags, or `.exe` handling in the binary resolver).
- **No source-install regression.** A wheel without bundled binaries (or a
  `pip install .` from source) stays pure `py3-none-any`; those users still build
  the engine with `cutnest-install-packsolver`.

## Validate a wheel locally

```sh
# Build the binaries into the package, then build the wheel.
python scripts/ci_build_packsolver.py src/cutnest/_bin
uv build --wheel

# Install into a throwaway env and confirm the bundled binaries resolve even
# with the env var and user dir masked out (forces the bundled lookup path).
uv venv /tmp/wt && uv pip install --python /tmp/wt/bin/python dist/*.whl
env -u CUTNEST_PACKINGSOLVER_BIN XDG_DATA_HOME=/tmp/empty /tmp/wt/bin/python -c \
  "import cutnest.pack.packsolver as p; assert p.available() and p.available_free()"
```
