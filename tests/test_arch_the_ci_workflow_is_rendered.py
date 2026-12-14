"""The GitHub Actions workflows are RENDERED from TOML and in sync: no drift, no hand-written file.

`.github/workflows/` is an artifact of `[tool.dev_lab.ci]` in pyproject.toml over dev-lab's family base;
`python -m dev_lab.dev.ciworkflows render` writes it. A hand edit, or a TOML move without a render, reds here.
"""

from __future__ import annotations

from pathlib import Path

from dev_lab.dev import ciworkflows

ROOT = Path(__file__).resolve().parents[1]


def test_every_workflow_matches_its_render() -> None:
    assert ciworkflows.drift(ROOT) == []


def test_ci_runs_the_one_pr_lifecycle() -> None:
    jobs = set(ciworkflows.workflows(ROOT)['ci.yml']['jobs'])
    # 'head-gates' gained 2026-11-08 with dev-lab #314 (the pre-push rows became forge head statuses);
    # 'review' and 'merge-rejudge' left 2026-11-11 with dev-lab #424: this repo's reviewer is the judge host
    # (`where = "judge"`), so no runner review job, and no review-again workflow, is rendered. 'part-linux' gained
    # 2026-11-15: the hosted linux part's own job, with its apt setup (`[tool.dev_lab.parts] hosted`);
    # 'measurement' (selected tests, not a part) arrived with the same dev-lab relock. 'nightly-red' gained 2026-12-10
    # with the relock onto dev-lab integrate/main (c54be9fc): the nightly run's red is reported as its own job.
    # 'merge-tick' gained 2026-12-14 with the relock onto dev-lab 985223d7 (dev-lab #1983): merging is event-driven.
    assert jobs == {
        'parts',
        'part',
        'part-linux',
        'absent-parts',
        'head-gates',
        'security',
        'measurement',
        'merge-ready',
        'merge-tick',
        'nightly-red',
        'promote',
    }
