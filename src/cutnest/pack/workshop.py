"""Opt-in selection of guillotine layouts that are quicker to cut by hand."""

from __future__ import annotations

import logging

from cutnest.expand import Plan
from cutnest.model import Options
from cutnest.pack.base import Solution, Strategy
from cutnest.pack.cut_metrics import estimate_manual_cut_metrics
from cutnest.pack.human_strip import human_strip_candidates
from cutnest.pack.validate import validate_solution

logger = logging.getLogger(__name__)


class WorkshopStrategy:
    """Compare valid layouts without sacrificing the primary objective."""

    def __init__(
        self, inner: Strategy, *, include_human_strip: bool = True, compare_settings: bool = True
    ) -> None:
        self._inner = inner
        self._include_human_strip = include_human_strip
        self._compare_settings = compare_settings
        self.name = inner.name

    def available(self) -> bool:
        return self._inner.available()

    def solve(self, plan: Plan, options: Options) -> Solution:
        alternatives = []
        if options.first_cut == "any":
            alternatives.extend(
                options.model_copy(update={"first_cut": direction})
                for direction in ("horizontal", "vertical")
            )
        if options.cut_stages == 3:
            alternatives.append(options.model_copy(update={"cut_stages": 2}))
            if options.first_cut == "any":
                alternatives.extend(
                    options.model_copy(update={"cut_stages": 2, "first_cut": direction})
                    for direction in ("horizontal", "vertical")
                )

        candidates = []
        for alternative in (options, *alternatives) if self._compare_settings else (options,):
            solution = self._inner.solve(plan, alternative)
            violations = validate_solution(solution, plan, options)
            if violations:
                logger.warning("workshop candidate rejected: %s", violations[0])
                continue
            candidates.append(solution)
        if self._include_human_strip:
            for solution in human_strip_candidates(plan, options):
                violations = validate_solution(solution, plan, options)
                if violations:
                    logger.warning("human-strip candidate rejected: %s", violations[0])
                    continue
                candidates.append(solution)
        if not candidates:
            logger.warning("all workshop candidates were infeasible")
            return Solution(strategy=self.name, sheets=(), unplaced=plan.instances)

        def rank(solution: Solution) -> tuple[int, float, int, int, int]:
            if options.objective == "cost":
                cost = solution.total_cost(plan.stocks)
                if cost is None and solution.sheets:
                    raise ValueError("cost objective requires priced stock")
                primary = cost if cost is not None else 0.0
            else:
                primary = float(solution.sheets_used)
            metrics = estimate_manual_cut_metrics(solution.sheets, kerf=options.kerf)
            return (
                len(solution.unplaced),
                primary,
                solution.sheets_used,
                metrics.job_settings,
                metrics.cuts,
            )

        return min(candidates, key=rank)
