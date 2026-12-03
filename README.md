# basking-shark

Cleans up after merged pull requests in one git repo. You say which kinds of thing to
delete (worktrees, local branches, remote branches) and how long after the merge to wait
for each. Kinds you leave out are never touched.

```sh
basking-shark ~/Source/nurse-shark --worktrees 1d --local-branches 1d --remote-branches 1d
```

It looks up merge times on GitHub each run, so it keeps no state. To cover several
repos, loop over them in a shell script:

```sh
for repo in ~/Source/nurse-shark ~/Source/copper-shark; do
  basking-shark "$repo" --worktrees 7d --local-branches 7d --remote-branches 7d
done
```

## Options

| Option | What it does |
| --- | --- |
| `--worktrees AGE` | Delete the worktree of each branch whose PR merged at least AGE ago. |
| `--local-branches AGE` | Delete the local branch. A branch still checked out in a worktree is skipped, so give worktrees the same or a shorter age. |
| `--remote-branches AGE` | Delete the branch on the remote. |
| `--closed AGE` | For PRs closed without merging at least AGE ago: delete the worktree, local branch and remote branch. See below. |
| `--stale AGE` | List branches with no PR and no commit for AGE. Never deletes them. |
| `--review AGE` | Ask Claude about worktrees created at least AGE ago that still have uncommitted changes. Report only. See below. |
| `--review-model MODEL` | Model for `--review`; defaults to `claude`'s own default. |
| `-n`, `--dry-run` | Say what would be deleted without changing anything. |
| `-v`, `--verbose` | Also list what's merged but not due yet, with when it's due. |

AGE is a number and a unit (`s`, `m`, `h`, `d`, `w`), combinable: `1d`, `36h`, `1w2d`,
`0s` for straight away. At least one of the age options is required. The age for merged
and closed PRs counts from the merge or close; `--stale` counts from the last commit;
`--review` from when the worktree was added.

Exit status: 0 when the repo was checked (skips included), 1 when it couldn't be (missing,
not a git repo, `gh` can't read it), 2 for bad arguments. A repo with no remote exits 0
and does nothing.

## What it leaves alone

Only local branches whose latest PR was merged are considered. The default branch and
whatever the main checkout has checked out are never touched. It skips, and reports:

- worktrees and local branches with commits that aren't in the merged PR
- worktrees with uncommitted or untracked files (ignored files such as `.env` or
  `node_modules` don't count)
- locked worktrees (`git worktree lock`, which agents use while they work in one)
- worktrees bind-mounted by a docker container that isn't part of a compose project
- local branches still checked out in a worktree
- remote branches with commits pushed after the merge

Compose projects that bind-mount a worktree are taken down with
`docker compose -p <project> down` before it's removed, because otherwise they keep
running against an empty directory.

A remote branch is deleted only when it still points at the commit that was merged, so
its deletion never loses work, even when the local side is skipped.

## Closed PRs

`--closed` deletes the work of PRs closed without merging, which usually means abandoned.
GitHub keeps every PR's commits under `refs/pull/<n>/head` even after the branch is
deleted, so it only deletes when everything local is in the PR: a branch with commits that
were never pushed is skipped, and so is a worktree with uncommitted changes. Each deletion
prints how to get the branch back, e.g. `git fetch origin pull/211/head:my-branch`.

## Branches with no PR

`--stale` only lists them: their commits may exist nowhere else, and with squash merges
there's no reliable way to tell whether the work landed some other way. Each line says
when the last commit was, whether the branch is local only, the same as its remote
branch, or different from it, and whether it has a worktree with uncommitted changes.

## Reviewing old worktrees

A worktree normally does one short task. One that's still there after a week with
uncommitted changes is usually forgotten, and the code it's based on has moved on.
`--review` asks Claude what's going on with each one. It sends `claude -p`:

- the uncommitted diff, untracked files (small ones in full), and the branch's own commits
- how many commits the default branch has gained since the branch started, and which
  uncommitted files also changed there
- the branch's PR, if any
- the Claude Code sessions that worked in the worktree, from `~/.claude/projects`: your
  messages, Claude's replies and the commands and files it touched (not tool output or
  thinking), trimmed to the most recent part

Claude answers with what the work was, what the uncommitted changes do, whether they're
still relevant, and a recommendation: COMMIT, DISCARD or KEEP. Nothing is changed. `claude`
runs with no tools and `--no-session-persistence`, from a neutral folder, so the review
can't act on anything and doesn't turn up as history in later reviews. Each review takes
roughly 10 to 30 seconds.

## Speed

It asks GitHub once per repo (one GraphQL query covering every local branch), and not at
all when the repo has no branches besides the default one. It doesn't fetch. A typical
repo takes a second or two.

## Setup

Needs Python 3.12+, git and an authenticated `gh`.

```sh
uv tool install git+https://github.com/soosc/basking-shark.git
uv tool upgrade basking-shark    # later, for new commits on master
```

## Development

```sh
uv sync
uv run pytest
```

The tests use real git repos with a local bare remote, and fake `gh`, `docker` and
`claude` commands on `PATH`. Dates are set by the tests, so nothing waits on real time.

The Test workflow runs them on every push to this repo, on Linux and macOS with Python
3.12 and 3.13. Pull requests from forks don't run it: they're checked locally before merging.
