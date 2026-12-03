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
| `-n`, `--dry-run` | Say what would be deleted without changing anything. |
| `-v`, `--verbose` | Also list what's merged but not due yet, with when it's due. |

AGE is a number and a unit (`s`, `m`, `h`, `d`, `w`), combinable: `1d`, `36h`, `1w2d`,
`0s` for straight away. At least one of the three kinds is required.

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

## Speed

It asks GitHub once per repo (one GraphQL query covering every local branch), and not at
all when the repo has no branches besides the default one. It doesn't fetch. A typical
repo takes a second or two.

## Setup

Needs Python 3.12+, git and an authenticated `gh`.

```sh
uv tool install git+ssh://git@github.com/soosc/basking-shark.git
uv tool upgrade basking-shark    # later, for new commits on master
```

## Development

```sh
uv sync
uv run pytest
```

The tests use real git repos with a local bare remote, and fake `gh` and `docker`
commands on `PATH`.
