"""End-to-end CLI tests using `click.testing.CliRunner`."""

from __future__ import annotations

from pathlib import Path

from click.testing import CliRunner

from cutnest.cli import main

REPO_ROOT = Path(__file__).resolve().parent.parent
SAMPLE_CUTLIST = REPO_ROOT / "tests" / "fixtures" / "sample_cutlist.toml"
FIXTURES = Path(__file__).resolve().parent / "fixtures"
FULL_SAMPLE = FIXTURES / "full_sample.toml"


def test_cli_default_flow_writes_pdf(tmp_path: Path) -> None:
    out = tmp_path / "plan.pdf"
    runner = CliRunner()
    result = runner.invoke(main, ["-p", str(SAMPLE_CUTLIST), "-o", str(out)])

    assert result.exit_code == 0, result.output
    assert out.exists()
    assert out.read_bytes().startswith(b"%PDF")
    assert "parts placed:" in result.output


def test_cli_test_fit_flag(tmp_path: Path) -> None:
    out = tmp_path / "proto.pdf"
    runner = CliRunner()
    result = runner.invoke(main, ["-p", str(FULL_SAMPLE), "-o", str(out), "--test-fit"])

    assert result.exit_code == 0, result.output
    # 60cm = 8 parts, 80cm = 9 parts -> 17 total in test-fit mode.
    assert "parts placed:   17" in result.output


def test_cli_unknown_force_strategy_rejected_by_click(tmp_path: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "-p",
            str(SAMPLE_CUTLIST),
            "-o",
            str(tmp_path / "x.pdf"),
            "--force-strategy",
            "per-assembly",
        ],
    )

    # ``--force-strategy`` accepts any string (the registry now ships
    # ~95 names from the rectpack family, too many for a click.Choice
    # ``--help`` dump), so validation happens inside ``main()`` against
    # ``implemented_strategies()`` and surfaces as a usage-error exit
    # code 2 with an "unknown strategy" message.
    assert result.exit_code == 2
    assert "unknown strategy" in result.output


def test_cli_default_runs_all_strategies_and_prints_ranking(tmp_path: Path) -> None:
    # The runner always auto-ranks the strategy pool and emits a
    # ranking block; the default tiebreak is ease.
    runner = CliRunner()
    result = runner.invoke(main, ["-p", str(SAMPLE_CUTLIST), "-o", str(tmp_path / "x.pdf")])

    assert result.exit_code == 0, result.output
    assert (
        "strategy ranking by ease "
        "(sheets / reuse_value / largest_reusable / operations / cuts / cut_len)" in result.output
    )
    # Both shipped hand-written strategies appear, with the winning row
    # marked '*'.
    assert "cuts:" in result.output
    assert "waste:" in result.output
    assert "*" in result.output


def test_cli_default_objective_is_ease(tmp_path: Path) -> None:
    # Ease is the default secondary objective: sheet count stays primary,
    # then the consolidation keys (reusability-weighted offcut value, then
    # largest single offcut), then the cut-ease terms.
    runner = CliRunner()
    result = runner.invoke(
        main,
        ["-p", str(SAMPLE_CUTLIST), "-o", str(tmp_path / "x.pdf")],
    )

    assert result.exit_code == 0, result.output
    assert (
        "strategy ranking by ease "
        "(sheets / reuse_value / largest_reusable / operations / cuts / cut_len)" in result.output
    )
    assert "cuts:" in result.output
    assert "waste:" in result.output
    assert "*" in result.output


def test_cli_objective_yield_swaps_ranking_header(tmp_path: Path) -> None:
    # `--objective yield` shares the sheets + consolidation lead keys with
    # ease (reuse_value, then largest) but swaps the tail to part-fit, so
    # the header reorders to reflect the active objective.
    runner = CliRunner()
    result = runner.invoke(
        main,
        ["-p", str(SAMPLE_CUTLIST), "-o", str(tmp_path / "x.pdf"), "--objective", "yield"],
    )

    assert result.exit_code == 0, result.output
    assert (
        "strategy ranking by yield (sheets / reuse_value / largest_reusable / fit)" in result.output
    )
    assert "cuts:" in result.output
    assert "*" in result.output


def test_cli_force_strategy_pins_choice_and_skips_ranking(tmp_path: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "-p",
            str(SAMPLE_CUTLIST),
            "-o",
            str(tmp_path / "x.pdf"),
            "--force-strategy",
            "waste",
        ],
    )

    assert result.exit_code == 0, result.output
    assert "strategy:       waste" in result.output
    # Pinning short-circuits the orchestrator -- only one solve runs.
    assert "strategy ranking" not in result.output


def test_cli_optimizer_key_is_rejected(tmp_path: Path) -> None:
    # The deprecated `optimizer` pin was removed in v2: a project that
    # still sets it is rejected with a usage error rather than silently
    # honouring a stale pin. Pin a single strategy with --force-strategy.
    src = (SAMPLE_CUTLIST).read_text()
    src = src.replace("kerf           = 4", 'optimizer = "waste"\nkerf           = 4', 1)
    proj = tmp_path / "legacy.toml"
    proj.write_text(src)

    runner = CliRunner()
    result = runner.invoke(main, ["-p", str(proj), "-o", str(tmp_path / "x.pdf")])

    assert result.exit_code == 2, result.output


def test_cli_debug_pdfs_writes_one_pdf_per_losing_strategy(tmp_path: Path) -> None:
    # With --debug-pdfs and no pin, the runner renders the winner at
    # the requested path AND every losing candidate at
    # <stem>.<strategy>.pdf next to it. The example TOML is guillotine
    # so two strategies (`cuts`, `waste`) run -> one winner + one
    # loser file.
    out = tmp_path / "plan.pdf"
    runner = CliRunner()
    result = runner.invoke(
        main,
        ["-p", str(SAMPLE_CUTLIST), "-o", str(out), "--debug-pdfs"],
    )

    assert result.exit_code == 0, result.output
    pdfs = sorted(tmp_path.glob("plan*.pdf"))
    # Two strategies -> two PDFs on disk.
    assert len(pdfs) == 2, [p.name for p in pdfs]
    # Both files are real PDFs.
    for p in pdfs:
        assert p.read_bytes().startswith(b"%PDF"), p
    # Exactly one of (plan.cuts.pdf, plan.waste.pdf) exists -- whichever
    # strategy lost the lex-rank.
    loser_files = [p for p in pdfs if p.name != "plan.pdf"]
    assert len(loser_files) == 1
    assert loser_files[0].name in {"plan.cuts.pdf", "plan.waste.pdf"}
    # CLI announces the extra write.
    assert f"wrote {loser_files[0]}" in result.output


def test_cli_debug_pdfs_no_op_when_strategy_pinned(tmp_path: Path) -> None:
    # --debug-pdfs only emits losers; pinning collapses the candidate
    # set to one, so no extra files are written.
    out = tmp_path / "plan.pdf"
    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "-p",
            str(SAMPLE_CUTLIST),
            "-o",
            str(out),
            "--debug-pdfs",
            "--force-strategy",
            "cuts",
        ],
    )

    assert result.exit_code == 0, result.output
    pdfs = sorted(tmp_path.glob("plan*.pdf"))
    assert [p.name for p in pdfs] == ["plan.pdf"]


def test_cli_invalid_project_exits_2(tmp_path: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            "-p",
            str(FIXTURES / "part_too_big.toml"),
            "-o",
            str(tmp_path / "x.pdf"),
        ],
    )

    assert result.exit_code == 2
    assert "does not fit" in result.output


def test_cli_free_cut_method_uses_nester(tmp_path: Path) -> None:
    # cut_method="free" (CNC/water/laser) routes to the MaxRects nest pool,
    # places every part, ranks on sheets only, and omits the guillotine-only
    # cut-tree summary lines (no crash on a non-guillotine layout).
    src = SAMPLE_CUTLIST.read_text().replace(
        'cut_method     = "guillotine"', 'cut_method     = "free"'
    )
    proj = tmp_path / "free.toml"
    proj.write_text(src)

    runner = CliRunner()
    result = runner.invoke(main, ["-p", str(proj), "-o", str(tmp_path / "free.pdf")])

    assert result.exit_code == 0, result.output
    assert "parts unplaced: 0" in result.output
    assert "strategy:       nest" in result.output
    # Guillotine-only metrics are not printed for a free layout.
    assert "total cuts:" not in result.output
    assert "largest offcut:" not in result.output
    assert (tmp_path / "free.pdf").read_bytes().startswith(b"%PDF")


def test_cli_missing_file_exits_2(tmp_path: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(main, ["-p", str(tmp_path / "does-not-exist.toml")])

    assert result.exit_code == 2
    assert "not found" in result.output


def test_cli_version_flag() -> None:
    runner = CliRunner()
    result = runner.invoke(main, ["--version"])

    assert result.exit_code == 0
    assert "0.1.0" in result.output


def test_cli_surfaces_total_cost_when_priced(tmp_path: Path) -> None:
    project_src = (SAMPLE_CUTLIST).read_text()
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
    assert "buy cost:" in result.output


def test_cli_omits_total_cost_when_unpriced(tmp_path: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(main, ["-p", str(SAMPLE_CUTLIST), "-o", str(tmp_path / "x.pdf")])

    assert result.exit_code == 0, result.output
    assert "total cost:" not in result.output


# ---------------------------------------------------------------------------
# colgen deep engine opt-in (--deep-budget; --orsat-budget is a legacy alias)
# ---------------------------------------------------------------------------

TINY_DEEP = FIXTURES / "tiny_orsat.toml"


def test_cli_default_does_not_run_deep_engine(tmp_path: Path) -> None:
    """The deep engine is opt-in via --deep-budget; the default rank runs only
    the fast heuristics."""
    runner = CliRunner()
    result = runner.invoke(main, ["-p", str(TINY_DEEP), "-o", str(tmp_path / "x.pdf")])

    assert result.exit_code == 0, result.output
    assert "strategy ranking" in result.output
    assert "colgen:" not in result.output


def test_cli_deep_budget_adds_colgen_to_ranking(tmp_path: Path) -> None:
    """--deep-budget N adds the colgen deep optimizer to the candidate list."""
    runner = CliRunner()
    result = runner.invoke(
        main,
        ["-p", str(TINY_DEEP), "-o", str(tmp_path / "x.pdf"), "--deep-budget", "3"],
    )

    assert result.exit_code == 0, result.output
    assert "strategy ranking" in result.output
    assert "colgen:" in result.output


def test_cli_deprecated_orsat_budget_flag_still_adds_colgen(tmp_path: Path) -> None:
    """The deprecated --orsat-budget alias keeps working (maps to --deep-budget)."""
    runner = CliRunner()
    result = runner.invoke(
        main,
        ["-p", str(TINY_DEEP), "-o", str(tmp_path / "x.pdf"), "--orsat-budget", "3"],
    )

    assert result.exit_code == 0, result.output
    assert "colgen:" in result.output


def test_cli_deep_budget_in_toml_is_respected(tmp_path: Path) -> None:
    """[options].deep_budget activates the deep optimizer without a CLI flag."""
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
    assert "colgen:" in result.output


def test_cli_deprecated_orsat_budget_toml_key_still_works(tmp_path: Path) -> None:
    """The deprecated [options].orsat_budget key is migrated to deep_budget."""
    src = TINY_DEEP.read_text()
    patched = src.replace(
        "allow_rotation = true",
        "allow_rotation = true\norsat_budget   = 3",
    )
    proj = tmp_path / "legacy-budget.toml"
    proj.write_text(patched)

    runner = CliRunner()
    result = runner.invoke(main, ["-p", str(proj), "-o", str(tmp_path / "x.pdf")])

    assert result.exit_code == 0, result.output
    assert "colgen:" in result.output


def test_cli_free_cut_does_not_add_colgen_or_certificate(tmp_path: Path) -> None:
    """--deep-budget on a free-cut job must NOT pull in the guillotine colgen
    engine or print its (guillotine) optimality certificate as if it applied to
    the free optimum."""
    src = TINY_DEEP.read_text()
    patched = src.replace('cut_method     = "guillotine"', 'cut_method     = "free"')
    assert "free" in patched
    proj = tmp_path / "free.toml"
    proj.write_text(patched)

    runner = CliRunner()
    result = runner.invoke(
        main, ["-p", str(proj), "-o", str(tmp_path / "x.pdf"), "--deep-budget", "3"]
    )

    assert result.exit_code == 0, result.output
    assert "colgen" not in result.output
    assert "proven optimal" not in result.output
    assert "optimality:" not in result.output


def test_cli_deep_budget_cli_overrides_toml(tmp_path: Path) -> None:
    """--deep-budget 0 disables the deep optimizer even if the TOML sets one."""
    src = TINY_DEEP.read_text()
    patched = src.replace(
        "allow_rotation = true",
        "allow_rotation = true\ndeep_budget    = 3",
    )
    proj = tmp_path / "with-budget.toml"
    proj.write_text(patched)

    runner = CliRunner()
    result = runner.invoke(
        main,
        ["-p", str(proj), "-o", str(tmp_path / "x.pdf"), "--deep-budget", "0"],
    )

    assert result.exit_code == 0, result.output
    assert "colgen:" not in result.output
