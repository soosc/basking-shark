# basking-shark

Checks a set of git repos and cleans up after merged pull requests. A configurable
time after a branch's PR is merged (one week by default), it deletes the branch's
worktree, the local branch and the remote branch.

Run it by hand from the machine that has the checkouts. Each run checks every repo in the
config. It looks up merge times on GitHub every time, so it keeps no state: changing the
delay applies to branches that are already waiting.

## What it leaves alone

A branch is skipped, and reported, when:

- it has commits that aren't in the merged PR
- its worktree has uncommitted or untracked files (ignored files such as `.env` or
  `node_modules` don't count)
- its worktree is locked (`git worktree lock`, which agents use while they work in one)
- a docker container that isn't part of a compose project bind-mounts the worktree

The default branch and whatever the main checkout has checked out are never touched.
Compose projects that bind-mount the worktree are taken down with
`docker compose -p <project> down` first, because otherwise they keep running against an
empty directory. If someone pushed to the remote branch after the merge, the remote
branch is kept and only the local side is cleaned.

## Setup

Needs Python 3.12+, git and an authenticated `gh`.

```sh
uv tool install --editable .            # puts basking-shark on PATH
mkdir -p ~/.config/basking-shark
cp config.example.toml ~/.config/basking-shark/config.toml   # then edit it
basking-shark status                    # check what it sees
basking-shark run                       # clean up what's due
```

## Config

`~/.config/basking-shark/config.toml` (or `--config PATH`):

```toml
delay = "7d"   # default; units s, m, h, d, w, combinable: "1w2d", "36h"

repos = [
  "~/Source/copper-shark",
  "~/Source/*",                                 # globs keep only git checkouts
  { path = "~/Source/nurse-shark", delay = "2d" },  # per-repo delay
]
```

When a repo matches more than one entry, the later entry wins, so a specific repo can
override a glob above it.

## Commands

| Command | What it does |
| --- | --- |
| `basking-shark run` | Cleans every branch whose delay has passed and lists the ones still waiting, with when each is due. |
| `basking-shark status` | The same as `run --dry-run`: shows what would be cleaned or skipped, and changes nothing. |

`run` and `status` take `--repo PATH` (repeatable) to check only some repos. Only one
`run` happens at a time; a second one exits straight away.

## Development

```sh
uv sync
uv run pytest
```

The tests use real git repos with a local bare remote, and fake `gh` and `docker`
commands on `PATH`.
