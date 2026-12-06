"""Additional-sheet planning across solver modes and inventory types."""

import pytest
from pydantic import ValidationError

from cutnest.expand import expand
from cutnest.model import Project
from cutnest.pack.packsolver import available, available_free
from cutnest.pack.registry import pool_for, prepare_strategy
from cutnest.pack.validate import validate_solution


@pytest.mark.parametrize(
    ("other", "message"),
    [
        ({"thickness": 18}, "different thicknesses"),
        ({"thickness": 15, "purchase": True}, "more than one purchase sheet"),
    ],
)
def test_material_group_rejects_mismatched_thickness_or_purchase_choices(other, message):
    with pytest.raises(ValidationError, match=message):
        Project.model_validate(
            {
                "project": {"name": "invalid group"},
                "stock": {
                    "first": {
                        "material": "m",
                        "length": 1000,
                        "width": 1000,
                        "thickness": 15,
                        "quantity": 1,
                        "purchase": True,
                    },
                    "second": {
                        "material": "m",
                        "length": 1000,
                        "width": 1000,
                        "quantity": 1,
                        **other,
                    },
                },
                "assembly": {
                    "a": {
                        "parts": [
                            {
                                "stock": "m",
                                "name": "p",
                                "length": 100,
                                "width": 100,
                                "quantity": 1,
                            }
                        ]
                    }
                },
            }
        )


@pytest.mark.parametrize("method", ["guillotine", "free"])
@pytest.mark.parametrize(
    ("prototype", "prototype_fill"),
    [(False, False), (True, False), (True, True)],
    ids=["ordinary", "prototype-only", "prototype-filled"],
)
def test_shortage_uses_available_inventory_before_buying(method, prototype, prototype_fill):
    if not (available() if method == "guillotine" else available_free()):
        pytest.skip("PackingSolver binary unavailable")
    project = Project.model_validate(
        {
            "project": {"name": "shortage"},
            "stock": {
                "large": {
                    "material": "m",
                    "length": 1000,
                    "width": 1000,
                    "thickness": 18,
                    "quantity": 1,
                    "cost": 100,
                },
                "small": {
                    "material": "m",
                    "length": 500,
                    "width": 500,
                    "thickness": 18,
                    "quantity": 1,
                    "cost": 1,
                    "purchase": True,
                },
            },
            "offcut": {
                "scrap": {
                    "material": "m",
                    "length": 500,
                    "width": 500,
                    "thickness": 18,
                    "quantity": 1,
                }
            },
            "assembly": {
                "a": {
                    "quantity": 7,
                    "prototype": True,
                    "parts": [
                        {"stock": "m", "name": "panel", "length": 400, "width": 400, "quantity": 1}
                    ],
                }
            },
            "options": {"cut_method": method, "kerf": 0, "objective": "cost"},
        }
    )
    plan = expand(project)
    strategy = prepare_strategy(
        pool_for(method)[0],
        project,
        project.options,
        prototype_first=prototype,
        prototype_fill=prototype_fill,
    )
    solution = strategy.solve(plan, project.options)

    assert not solution.unplaced
    assert solution.sheets_per_stock() == {"large": 1, "small": 2, "scrap": 1}
    assert solution.extra_stock == {"small": 1}
    assert not validate_solution(solution, plan, project.options)
    if prototype and not prototype_fill:
        assert all(p.instance.assembly_index == 0 for p in solution.sheets[0].placements)


@pytest.mark.parametrize("method", ["guillotine", "free"])
@pytest.mark.parametrize("prototype", [False, True])
def test_shortage_uses_both_available_grain_directions(method, prototype):
    if not (available() if method == "guillotine" else available_free()):
        pytest.skip("PackingSolver binary unavailable")
    project = Project.model_validate(
        {
            "project": {"name": "mixed grain"},
            "stock": {
                "length": {
                    "material": "m",
                    "length": 200,
                    "width": 100,
                    "thickness": 18,
                    "quantity": 1,
                    "grain": "length",
                },
                "width": {
                    "material": "m",
                    "length": 100,
                    "width": 200,
                    "thickness": 18,
                    "quantity": 1,
                    "grain": "width",
                },
            },
            "assembly": {
                "a": {
                    "quantity": 3,
                    "prototype": True,
                    "parts": [
                        {
                            "stock": "m",
                            "name": "panel",
                            "length": 200,
                            "width": 80,
                            "grain": "length",
                            "quantity": 1,
                        }
                    ],
                }
            },
            "options": {"cut_method": method, "kerf": 0},
        }
    )
    plan = expand(project)
    solution = prepare_strategy(
        pool_for(method)[0],
        project,
        project.options,
        prototype_first=prototype,
        prototype_fill=False,
    ).solve(plan, project.options)
    assert not solution.unplaced
    assert set(solution.sheets_per_stock()) == {"length", "width"}
    assert sum(solution.extra_stock.values()) == 1
    assert not validate_solution(solution, plan, project.options)


@pytest.mark.parametrize("method", ["guillotine", "free"])
@pytest.mark.parametrize("prototype", [False, True])
def test_no_sheets_on_hand_still_plans_missing_material(method, prototype):
    if not (available() if method == "guillotine" else available_free()):
        pytest.skip("PackingSolver binary unavailable")
    project = Project.model_validate(
        {
            "project": {"name": "zero stock"},
            "stock": {
                "missing": {
                    "material": "m",
                    "length": 1000,
                    "width": 1000,
                    "thickness": 18,
                    "quantity": 0,
                },
                "on_hand": {
                    "material": "n",
                    "length": 1000,
                    "width": 1000,
                    "thickness": 18,
                    "quantity": 1,
                },
            },
            "assembly": {
                "a": {
                    "prototype": True,
                    "parts": [
                        {"stock": "m", "name": "p", "length": 900, "width": 900, "quantity": 2},
                        {"stock": "n", "name": "q", "length": 900, "width": 900, "quantity": 1},
                    ],
                }
            },
            "options": {"cut_method": method},
        }
    )
    plan = expand(project)
    solution = prepare_strategy(
        pool_for(method)[0],
        project,
        project.options,
        prototype_first=prototype,
        prototype_fill=False,
    ).solve(plan, project.options)
    assert not solution.unplaced
    assert solution.sheets_per_stock() == {"missing": 2, "on_hand": 1}
    assert solution.extra_stock == {"missing": 2}
    assert not validate_solution(solution, plan, project.options)


@pytest.mark.parametrize("method", ["guillotine", "free"])
def test_selected_purchase_sheet_and_existing_stock_are_used(method):
    if not (available() if method == "guillotine" else available_free()):
        pytest.skip("PackingSolver binary unavailable")
    project = Project.model_validate(
        {
            "project": {"name": "selected purchase"},
            "stock": {
                "existing": {
                    "material": "m",
                    "length": 500,
                    "width": 500,
                    "thickness": 15,
                    "quantity": 1,
                },
                "purchase": {
                    "material": "m",
                    "length": 1000,
                    "width": 1000,
                    "thickness": 15,
                    "quantity": 0,
                    "purchase": True,
                },
            },
            "assembly": {
                "a": {
                    "parts": [
                        {"stock": "m", "name": "p", "length": 400, "width": 400, "quantity": 3}
                    ]
                }
            },
            "options": {"cut_method": method},
        }
    )
    plan = expand(project)
    solution = prepare_strategy(
        pool_for(method)[0], project, project.options, prototype_first=False
    ).solve(plan, project.options)
    assert not solution.unplaced
    assert solution.sheets_per_stock() == {"existing": 1, "purchase": 1}
    assert solution.extra_stock == {"purchase": 1}
    assert not validate_solution(solution, plan, project.options)


def test_pdf_summary_reports_shortage():
    from cutnest.render.pdf import render_figures

    project = Project.model_validate(
        {
            "project": {"name": "shortage"},
            "stock": {
                "s": {
                    "material": "m",
                    "length": 1000,
                    "width": 1000,
                    "thickness": 18,
                    "quantity": 1,
                }
            },
            "assembly": {
                "a": {
                    "parts": [
                        {"stock": "m", "name": "p", "length": 900, "width": 900, "quantity": 2}
                    ]
                }
            },
        }
    )
    if not available():
        pytest.skip("PackingSolver binary unavailable")
    solution = prepare_strategy(
        pool_for("guillotine")[0], project, project.options, prototype_first=False
    ).solve(expand(project), project.options)
    figure = render_figures(solution, project, for_screen=True)[solution.sheets_used]
    assert any(
        "sheets 2/1" in text.get_text() and "SHORT 1" in text.get_text() for text in figure.texts
    )


def test_inventory_rejects_unreported_or_fabricated_extra_sheets():
    from dataclasses import replace

    from cutnest.pack.base import Sheet, Solution

    project = Project.model_validate(
        {
            "project": {"name": "inventory"},
            "stock": {
                "s": {"material": "m", "length": 100, "width": 100, "thickness": 18, "quantity": 1}
            },
            "assembly": {
                "a": {
                    "parts": [{"stock": "m", "name": "p", "length": 20, "width": 20, "quantity": 1}]
                }
            },
        }
    )
    plan = expand(project)
    sheets = (Sheet("s", 0, 100, 100, ()), Sheet("s", 1, 100, 100, ()))
    solution = Solution("test", sheets, plan.instances)
    assert any(v.kind == "inventory" for v in validate_solution(solution, plan, project.options))
    assert not any(
        v.kind == "inventory"
        for v in validate_solution(replace(solution, extra_stock={"s": 1}), plan, project.options)
    )
    assert any(
        v.kind == "inventory"
        for v in validate_solution(replace(solution, extra_stock={"s": 2}), plan, project.options)
    )
