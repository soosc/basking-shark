"""basking-shark: delete worktrees and branches a set time after their PR merges.

Pass each kind you want deleted with how long after the merge to wait, e.g.
  basking-shark ~/Source/nurse-shark --worktrees 1d --local-branches 1d --remote-branches 1d
Kinds you leave out are never touched. Ages: s, m, h, d, w, combinable (1w2d, 36h).

Also, each opt-in:
  --closed 7d   delete all three for PRs closed without merging 7d ago, when
                everything local was pushed to the PR (so it can be fetched back)
  --stale 7d    list branches with no PR and no commit for 7d (never deleted)
  --review 7d   ask Claude about worktrees created 7d ago that still have
                uncommitted changes, using the diff and your Claude Code history
"""

from __future__ import annotations

import argparse
import functools
import sys
from datetime import datetime, timezone
from pathlib import Path

from .cleaner import WAITING, NoRemote, Policy, RepoError, clean_repo
from .duration import parse_duration
from .review import review_worktree


def _age(text: str):
    try:
        return parse_duration(text)
    except ValueError as e:
        raise argparse.ArgumentTypeError(str(e)) from None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="basking-shark", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("repo", type=Path, help="the repo's main checkout (or any worktree of it)")
    parser.add_argument("--worktrees", type=_age, metavar="AGE", help="delete worktrees of branches merged at least AGE ago")
    parser.add_argument("--local-branches", type=_age, metavar="AGE", help="delete local branches merged at least AGE ago")
    parser.add_argument("--remote-branches", type=_age, metavar="AGE", help="delete remote branches merged at least AGE ago")
    parser.add_argument("--closed", type=_age, metavar="AGE", help="delete worktree, local and remote branch of PRs closed without merging at least AGE ago")
    parser.add_argument("--stale", type=_age, metavar="AGE", help="list branches with no PR and no commit for AGE")
    parser.add_argument("--review", type=_age, metavar="AGE", help="ask Claude about worktrees at least AGE old with uncommitted changes")
    parser.add_argument("--review-model", metavar="MODEL", help="model for --review (default: claude's own default)")
    parser.add_argument("-n", "--dry-run", action="store_true", help="say what would be deleted without changing anything")
    parser.add_argument("-v", "--verbose", action="store_true", help="also list what's merged but not due yet")
    args = parser.parse_args(argv)

    policy = Policy(
        worktree=args.worktrees, local=args.local_branches, remote=args.remote_branches,
        closed=args.closed, stale=args.stale, review=args.review,
    )
    if policy == Policy():
        parser.error(
            "say what to do: --worktrees, --local-branches, --remote-branches, --closed, --stale and/or --review, each with an age"
        )

    repo = args.repo.expanduser().resolve()
    name = repo.name
    try:
        reviewer = functools.partial(review_worktree, model=args.review_model)
        outcomes = clean_repo(repo, policy, datetime.now(timezone.utc), dry_run=args.dry_run, reviewer=reviewer)
    except NoRemote:
        if args.verbose:
            print(f"{name}: no remote, nothing to do")
        return 0
    except RepoError as e:
        print(f"{name}: error: {e}", file=sys.stderr)
        return 1

    for o in outcomes:
        if o.status != WAITING or args.verbose:
            first, _, rest = o.detail.partition("\n")
            print(f"{name}: {o.status} {o.kind} {o.branch}  ({first})", flush=True)
            for line in rest.splitlines():
                print(f"    {line}" if line.strip() else "", flush=True)
    if args.verbose and not outcomes:
        print(f"{name}: no merged branches")
    return 0


if __name__ == "__main__":
    sys.exit(main())
