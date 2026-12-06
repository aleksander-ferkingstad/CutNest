"""End-to-end CLI tests using `click.testing.CliRunner`.

CutNest is PackingSolver-native: the only packing engine is the external
``packingsolver_rectangleguillotine`` binary. Tests that exercise a successful
solve (exit 0 + result output) are gated on the binary being available;
pure error-path tests (missing project, invalid geometry, unsupported cut
method, ``--optimize-params`` with no params) run unconditionally because they
fail before the solver is ever invoked.
"""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from cutnest.cli import main
from cutnest.pack import packsolver

REPO_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_CUTLIST = REPO_ROOT / "tests" / "fixtures" / "sample_cutlist.toml"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
FULL_SAMPLE = FIXTURES / "full_sample.toml"
TINY_DEEP = FIXTURES / "tiny_orsat.toml"

# Decorator for tests that must run the real engine.
needs_binary = pytest.mark.skipif(
    not packsolver.available(),
    reason="PackingSolver binary not available (set $CUTNEST_PACKINGSOLVER_BIN)",
)
needs_free = pytest.mark.skipif(
    not packsolver.available_free(),
    reason="packingsolver_rectangle binary not available (set $CUTNEST_PACKINGSOLVER_BIN)",
)


# ---------------------------------------------------------------------------
# Successful solve paths (require the PackingSolver binary)
# ---------------------------------------------------------------------------


@pytest.mark.slow
@needs_binary
def test_cli_default_flow_writes_pdf(tmp_path: Path) -> None:
    out = tmp_path / "plan.pdf"
    runner = CliRunner()
    result = runner.invoke(main, ["-p", str(SAMPLE_CUTLIST), "-o", str(out)])

    assert result.exit_code == 0, result.output
    assert out.exists()
    assert out.read_bytes().startswith(b"%PDF")
    assert "parts placed:" in result.output


@needs_binary
def test_cli_reports_additional_sheets(tmp_path: Path) -> None:
    project = tmp_path / "short.toml"
    project.write_text(
        """
[project]
name = "short"
[stock.ply]
material = "plywood"
length = 1000
width = 1000
thickness = 18
quantity = 1
[assembly.a]
parts = [{name = "panel", stock = "plywood", length = 900, width = 900, quantity = 3}]
"""
    )
    result = CliRunner().invoke(main, ["-p", str(project), "-o", str(tmp_path / "plan.pdf")])
    assert result.exit_code == 0, result.output
    assert "short ply:" in result.output
    assert "2 sheet(s) (3/1 used)" in result.output


@pytest.mark.slow
@needs_binary
def test_cli_reports_packsolver_strategy(tmp_path: Path) -> None:
    # The only engine is PackingSolver; the result block names it.
    runner = CliRunner()
    result = runner.invoke(main, ["-p", str(SAMPLE_CUTLIST), "-o", str(tmp_path / "x.pdf")])

    assert result.exit_code == 0, result.output
    assert "strategy:       packsolver" in result.output


@pytest.mark.slow
@needs_binary
def test_cli_prototype_all_without_fill(tmp_path: Path) -> None:
    out = tmp_path / "proto.pdf"
    runner = CliRunner()
    result = runner.invoke(
        main,
        ["-p", str(FULL_SAMPLE), "-o", str(out), "--prototype-all", "--no-prototype-fill"],
    )

    assert result.exit_code == 0, result.output
    assert "no assemblies have 'prototype = true'" not in result.output
    assert "parts placed:   67" in result.output


@needs_binary
def test_cli_automatically_packs_marked_prototype_first(tmp_path: Path) -> None:
    project = tmp_path / "proto.toml"
    project.write_text(
        """
[project]
name = "prototype"
[stock.ply]
material = "plywood"
length = 1000
width = 1000
thickness = 18
quantity = 4
[assembly.a]
quantity = 2
prototype = true
parts = [{name = "panel", stock = "plywood", length = 400, width = 400, quantity = 1}]
"""
    )
    result = CliRunner().invoke(
        main, ["-p", str(project), "-o", str(tmp_path / "plan.pdf"), "--no-prototype-fill"]
    )
    assert result.exit_code == 0, result.output
    assert "sheets used:    2" in result.output


@pytest.mark.slow
@needs_binary
def test_cli_guillotine_prints_cut_tree_metrics(tmp_path: Path) -> None:
    # Guillotine layouts get the cut-tree summary lines.
    runner = CliRunner()
    result = runner.invoke(main, ["-p", str(SAMPLE_CUTLIST), "-o", str(tmp_path / "x.pdf")])

    assert result.exit_code == 0, result.output
    assert "total cuts:" in result.output
    assert "largest offcut:" in result.output


@needs_binary
def test_cli_deep_budget_alias_accepted(tmp_path: Path) -> None:
    # --deep-budget is a deprecated alias of --time-budget; it is still
    # accepted and a solve completes normally.
    runner = CliRunner()
    result = runner.invoke(
        main,
        ["-p", str(TINY_DEEP), "-o", str(tmp_path / "x.pdf"), "--deep-budget", "3"],
    )

    assert result.exit_code == 0, result.output
    assert "parts placed:" in result.output


@needs_binary
def test_cli_time_budget_accepted(tmp_path: Path) -> None:
    # The canonical flag is --time-budget.
    runner = CliRunner()
    result = runner.invoke(
        main,
        ["-p", str(TINY_DEEP), "-o", str(tmp_path / "x.pdf"), "--time-budget", "3"],
    )

    assert result.exit_code == 0, result.output
    assert "parts placed:" in result.output


@needs_binary
def test_cli_deep_budget_in_toml_is_respected(tmp_path: Path) -> None:
    # [options].deep_budget is honoured as the solver time budget.
    src = TINY_DEEP.read_text()
    patched = src.replace(
        "allow_rotation = true",
        "allow_rotation = true\ndeep_budget    = 3",
    )
    proj = tmp_path / "with-budget.toml"
    proj.write_text(patched)

    runner = CliRunner()
    result = runner.invoke(main, ["-p", str(proj), "-o", str(tmp_path / "x.pdf")])

    assert result.exit_code == 0, result.output
    assert "parts placed:" in result.output


@pytest.mark.slow
@needs_binary
def test_cli_surfaces_total_cost_when_priced(tmp_path: Path) -> None:
    project_src = SAMPLE_CUTLIST.read_text()
    # Inject a cost line into every [stock.*] block. `total_cost` only
    # reports a number when *every* stock used by the solution is
    # priced, and the example TOML now uses both plywood and hardboard
    # for the drawer bottoms -- so pricing only one stock would still
    # render the field as None.
    patched = project_src.replace(
        "[stock.plywood-18mm]\n",
        "[stock.plywood-18mm]\ncost      = 450\n",
        1,
    ).replace(
        "[stock.hardboard-6mm]\n",
        "[stock.hardboard-6mm]\ncost      = 80\n",
        1,
    )
    proj = tmp_path / "priced.toml"
    proj.write_text(patched)

    runner = CliRunner()
    result = runner.invoke(main, ["-p", str(proj), "-o", str(tmp_path / "x.pdf")])

    assert result.exit_code == 0, result.output
    assert "stock cost:" in result.output


@pytest.mark.slow
@needs_binary
def test_cli_omits_total_cost_when_unpriced(tmp_path: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(main, ["-p", str(SAMPLE_CUTLIST), "-o", str(tmp_path / "x.pdf")])

    assert result.exit_code == 0, result.output
    assert "total cost:" not in result.output


# ---------------------------------------------------------------------------
# Error paths (no binary needed -- they fail before the solver runs)
# ---------------------------------------------------------------------------


def test_cli_invalid_project_exits_2(tmp_path: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(
        main,
        ["-p", str(FIXTURES / "part_too_big.toml"), "-o", str(tmp_path / "x.pdf")],
    )

    assert result.exit_code == 2
    assert "does not fit" in result.output


@pytest.mark.slow
@needs_free
def test_cli_free_cut_method_solves(tmp_path: Path) -> None:
    # cut_method="free" routes to PackingSolver's rectangle solver and produces
    # a real layout end-to-end.
    src = SAMPLE_CUTLIST.read_text().replace(
        'cut_method     = "guillotine"', 'cut_method     = "free"'
    )
    proj = tmp_path / "free.toml"
    proj.write_text(src)
    out = tmp_path / "free.pdf"

    runner = CliRunner()
    result = runner.invoke(main, ["-p", str(proj), "-o", str(out)])

    assert result.exit_code == 0, result.output
    assert out.is_file()
    assert "strategy:       packsolver-free" in result.output


def test_cli_missing_file_exits_2(tmp_path: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(main, ["-p", str(tmp_path / "does-not-exist.toml")])

    assert result.exit_code == 2
    assert "not found" in result.output


def test_cli_optimize_params_without_params_exits_2(tmp_path: Path) -> None:
    # --optimize-params with no [param.*] blocks is a usage error.
    runner = CliRunner()
    result = runner.invoke(
        main,
        ["-p", str(SAMPLE_CUTLIST), "-o", str(tmp_path / "x.pdf"), "--optimize-params"],
    )

    assert result.exit_code == 2, result.output
    assert "--optimize-params needs at least one" in result.output


def test_cli_version_flag() -> None:
    runner = CliRunner()
    result = runner.invoke(main, ["--version"])

    assert result.exit_code == 0
    assert "0.1.0" in result.output
