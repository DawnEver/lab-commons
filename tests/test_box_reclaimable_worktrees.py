"""B60: a floor refusal names the worktrees' build caches -- the biggest live holder with its worktree and branch.

Measured 2026-12-10: a checkout volume under its floor was filled by sibling worktrees' ``output/cache/cargo``
(tens of GiB each), while the refusal named only machine-level caches. The worktrees are read from git's own files
(the common dir's ``worktrees/<id>/gitdir`` and ``HEAD``), from the main checkout or from inside any worktree.
PLANTED CONTROL: a worktree with no build cache is never named.
"""

from __future__ import annotations

from pathlib import Path

from lab_commons import hostenv
from lab_commons.box import reclaimable


def _layout(tmp_path: Path) -> tuple[Path, Path, Path]:
    """A main checkout with two worktrees: ``lane`` (a cargo cache, on a branch) and ``bare`` (none)."""
    main = tmp_path / 'main'
    (main / '.git' / 'worktrees').mkdir(parents=True)
    (main / '.git' / 'HEAD').write_text('ref: refs/heads/integrate/main\n', encoding='utf-8')
    made = []
    for name, branch in (('lane', 'pr/toolchain/lane'), ('bare', 'pr/toolchain/bare')):
        tree = main / '.claude' / 'worktrees' / name
        meta = main / '.git' / 'worktrees' / name
        meta.mkdir(parents=True)
        tree.mkdir(parents=True)
        (meta / 'gitdir').write_text(f'{(tree / ".git").as_posix()}\n', encoding='utf-8')
        (meta / 'HEAD').write_text(f'ref: refs/heads/{branch}\n', encoding='utf-8')
        (meta / 'commondir').write_text('../..\n', encoding='utf-8')
        (tree / '.git').write_text(f'gitdir: {meta.as_posix()}\n', encoding='utf-8')
        made.append(tree)
    cargo = made[0] / 'output' / 'cache' / 'cargo'
    cargo.mkdir(parents=True)
    (cargo / 'blob').write_bytes(b'x' * 4096)
    return main, made[0], made[1]


def _names(tree: Path, tmp_path: Path) -> dict[str, Path]:
    host = hostenv.Host(uv_cache_dir=str(tmp_path / 'uv'))
    return {one.name: one.path for one in reclaimable.candidates(tmp_path / 'home' / 'state' / 'box', tree, host)}


def test_a_worktrees_build_cache_is_a_holder_naming_its_worktree_and_branch(tmp_path: Path) -> None:
    main, lane, bare = _layout(tmp_path)
    for tree in (main, lane):  # read from the main checkout and from inside a worktree alike
        named = _names(tree, tmp_path)
        cache = f'the build cache output/cache/cargo of worktree {lane.as_posix()} (branch pr/toolchain/lane)'
        assert named[cache] == lane / 'output' / 'cache' / 'cargo'
        assert not any(bare.as_posix() in name for name in named), 'PLANTED CONTROL: no cache, no holder'


def test_the_refusal_names_the_biggest_worktree_cache_with_its_owner(tmp_path: Path) -> None:
    _main, lane, _bare = _layout(tmp_path)
    holders = [
        one
        for one in reclaimable.candidates(tmp_path / 'l', lane, hostenv.Host())
        if one.name.startswith('the build cache')
    ]
    said = reclaimable.named(holders)
    assert said.startswith(
        f'the build cache output/cache/cargo of worktree {lane.as_posix()} (branch pr/toolchain/lane)'
    )
    assert 'cargo clean' in said
