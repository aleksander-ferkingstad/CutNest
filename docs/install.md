[← Back to README](../README.md)

# Install & packing engine

CutNest is a Python CLI + GUI. Its packing **engine** is an external C++ solver
([fontanf/PackingSolver](https://github.com/fontanf/packingsolver), MIT). How the
engine reaches your machine depends on how you install.

## Install the tool

```sh
uv tool install git+https://github.com/aleksander-ferkingstad/CutNest.git
```

That puts the `cutnest` and `cutnest-gui` commands on your `PATH`. CutNest isn't
on PyPI yet — use the Git URL for now. `pip install git+https://…` works too.

For a hackable checkout, see [Development](#development).

## The PackingSolver binary

CutNest shells out to two PackingSolver binaries — `packingsolver_rectangleguillotine`
(for `cut_method = "guillotine"`) and `packingsolver_rectangle` (for `"free"`). They
are resolved, in order, from:

1. `$CUTNEST_PACKINGSOLVER_BIN` — a directory holding the binaries.
2. `~/.local/share/cutnest/bin/` — venv-independent; where `cutnest-install-packsolver`
   writes by default.
3. `cutnest/_bin/` — inside the installed package (how the prebuilt wheels ship it).

### Prebuilt wheels (zero-config)

CI builds per-platform wheels that bundle both binaries, so a wheel install needs no
separate engine step. See [Packaging: wheels](packaging-wheels.md) for how that works.

### Build it yourself

```sh
cutnest-install-packsolver
```

A thin wrapper around the upstream CMake build; it writes the binaries to
`~/.local/share/cutnest/bin/`. Requires `git`, `cmake`, and a C++ toolchain.

## Development

```sh
git clone https://github.com/aleksander-ferkingstad/CutNest.git
cd CutNest
uv sync                       # install runtime + dev deps

uv run cutnest -p demo.toml   # run from the checkout
uv run pytest -m "not slow"   # fast development suite
uv run pytest                 # full suite, including slow integration tests
uv run pytest -m slow         # slow tests only
uv run cutnest-bench --no-pdf # benchmark regression check
uv run ruff check             # lint
uv run ruff format            # format
uv run pyright                # static type check
```

Run the full suite and benchmarks before committing or pushing; CI also runs
the full suite. For changes affecting a slow test, run that test explicitly
during development as well.
