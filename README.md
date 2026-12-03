# basking-shark

Watches a set of git repos and cleans up after merged pull requests. A configurable
time after a branch's PR is merged (one week by default), it deletes the branch's
worktree, the local branch and the remote branch.

It runs on the machine that has the checkouts, as a launchd agent that sweeps every repo
on a schedule (hourly by default). It works out merge times from GitHub each time it
runs, so it keeps no state: changing the delay applies to branches that are already
waiting.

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
basking-shark install                   # launchd agent, runs every hour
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
| `basking-shark status` | Lists every merged branch: when it will be cleaned, or why it would be skipped. Changes nothing. |
| `basking-shark run` | Cleans every branch whose delay has passed. `--dry-run` to preview, `-v` to list waiting branches too. |
| `basking-shark install [--every 1h]` | Installs and starts the launchd agent `local.basking-shark`. Logs go to `~/Library/Logs/basking-shark.log`. |
| `basking-shark uninstall` | Stops and removes the agent. |

`run` and `status` take `--repo PATH` (repeatable) to check only some repos. Only one
`run` happens at a time; a second one exits straight away.

## Development

```sh
uv sync
uv run pytest
```

The tests use real git repos with a local bare remote, and fake `gh` and `docker`
commands on `PATH`.
