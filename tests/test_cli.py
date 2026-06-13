"""End-to-end CLI tests using `click.testing.CliRunner`."""

from __future__ import annotations

from pathlib import Path

from click.testing import CliRunner

from cutnest.cli import main

REPO_ROOT = Path(__file__).resolve().parent.parent
FIXTURES = Path(__file__).resolve().parent / "fixtures"
FULL_SAMPLE = FIXTURES / "full_sample.toml"


def test_cli_default_flow_writes_pdf(tmp_path: Path) -> None:
    out = tmp_path / "plan.pdf"
    runner = CliRunner()
    result = runner.invoke(main, [str(REPO_ROOT / "cutlist.toml"), "-o", str(out)])

    assert result.exit_code == 0, result.output
    assert out.exists()
    assert out.read_bytes().startswith(b"%PDF")
    assert "parts placed:" in result.output


def test_cli_test_fit_flag(tmp_path: Path) -> None:
    out = tmp_path / "proto.pdf"
    runner = CliRunner()
    result = runner.invoke(main, [str(FULL_SAMPLE), "-o", str(out), "--test-fit"])

    assert result.exit_code == 0, result.output
    # 60cm = 8 parts, 80cm = 9 parts -> 17 total in test-fit mode.
    assert "parts placed:   17" in result.output


def test_cli_unknown_optimizer_rejected_by_click(tmp_path: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            str(REPO_ROOT / "cutlist.toml"),
            "-o",
            str(tmp_path / "x.pdf"),
            "--optimizer",
            "per-assembly",
        ],
    )

    # click rejects values that aren't in the Choice list at parse time
    # with usage-error exit code 2.
    assert result.exit_code == 2
    assert "Invalid value for '--optimizer'" in result.output


def test_cli_invalid_project_exits_2(tmp_path: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(
        main,
        [
            str(FIXTURES / "missing_assembly.toml"),
            "-o",
            str(tmp_path / "x.pdf"),
        ],
    )

    assert result.exit_code == 2
    assert "unknown assembly" in result.output


def test_cli_missing_file_exits_2(tmp_path: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(main, [str(tmp_path / "does-not-exist.toml")])

    assert result.exit_code == 2
    assert "not found" in result.output


def test_cli_version_flag() -> None:
    runner = CliRunner()
    result = runner.invoke(main, ["--version"])

    assert result.exit_code == 0
    assert "0.1.0" in result.output


def test_cli_surfaces_total_cost_when_priced(tmp_path: Path) -> None:
    project_src = (REPO_ROOT / "cutlist.toml").read_text()
    # Inject cost into the first [stock.*] block.
    patched = project_src.replace("quantity  = 10", "quantity  = 10\ncost      = 450", 1)
    proj = tmp_path / "priced.toml"
    proj.write_text(patched)

    runner = CliRunner()
    result = runner.invoke(main, [str(proj), "-o", str(tmp_path / "x.pdf")])

    assert result.exit_code == 0, result.output
    assert "total cost:" in result.output


def test_cli_omits_total_cost_when_unpriced(tmp_path: Path) -> None:
    runner = CliRunner()
    result = runner.invoke(main, [str(REPO_ROOT / "cutlist.toml"), "-o", str(tmp_path / "x.pdf")])

    assert result.exit_code == 0, result.output
    assert "total cost:" not in result.output
