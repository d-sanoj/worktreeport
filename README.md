# worktreeport

**A stable dev-server port for every git worktree (and clone). Zero dependencies, one import.**

[![tests](https://github.com/d-sanoj/worktreeport/actions/workflows/test.yml/badge.svg)](https://github.com/d-sanoj/worktreeport/actions/workflows/test.yml)
[![PyPI](https://img.shields.io/pypi/v/worktreeport.svg?cacheSeconds=300&v=1)](https://pypi.org/project/worktreeport/)
[![Python](https://img.shields.io/pypi/pyversions/worktreeport.svg?cacheSeconds=300&v=1)](https://pypi.org/project/worktreeport/)
[![License: MIT](https://img.shields.io/badge/license-MIT-blue.svg)](LICENSE)

You use `git worktree` (or several clones) to work on two branches at once, run `uvicorn` or
`npm run dev` in both, and the second one dies with `Address already in use`. Picking ports by hand
(8001, 8080, 3005...) means forgetting which tab is which branch.

`worktreeport` hashes the worktree to a port. The same worktree gets the same port every time, on
every run, in every process, and different worktrees almost always get different ports.

## 20-second quickstart

```console
$ pip install worktreeport
$ cd ~/code/app                       # main checkout
$ worktreeport
8000
$ git worktree add ../app-fix-login -b fix-login
$ cd ../app-fix-login && worktreeport
8165                                  # always 8165 for this directory
$ worktreeport status
WORKTREE                  BRANCH     PORT  STATE    PID/PROCESS
  ~/code/app              main       8000  idle     -
* ~/code/app-fix-login    fix-login  8165  running  41872 python3.12

* = current worktree
```

```python
from worktreeport import get_worktree_port

port = get_worktree_port(8000)  # 8000..8999, stable for this worktree
uvicorn.run("app:app", port=port)
```

(Port numbers in this README are examples; yours depend on your paths.)

Or skip the code and wrap any command:

```console
$ worktreeport run -- uvicorn app:app --port {port}
```

## Contents

- [Install](#install) - [Python API](#python-api) - [Command line](#command-line)
- [Named ports](#named-ports-api-web-db) - [Status view](#status-which-worktree-is-running)
- [Stopping servers](#stopping-servers)
- [Recipes](#recipes) - [How it works](#how-it-works)
- [Determinism and collisions (honest math)](#determinism-and-collisions-the-honest-version)
- [Compared with existing tools](#compared-with-existing-tools) - [FAQ](#faq) - [Limitations](#limitations)

## Install

```console
pip install worktreeport          # or: uv add worktreeport / pipx install worktreeport
```

Python 3.9+, no runtime dependencies, typed (`py.typed`). `git` is used when present and optional:
without it, the `.git` files are parsed directly.

## Python API

```python
from worktreeport import (
    get_worktree_port, get_worktree_ports, list_worktree_ports,
    worktree_status, find_free_port, worktree_port_info,
)

get_worktree_port(base_port=8000, *, span=1000, path=None, name=None, key="path",
                  salt="", skip_unsafe=True, main="base",
                  require_git=False, use_git=True, cache=True) -> int
```

| Argument | Meaning |
| --- | --- |
| `base_port`, `span` | The port range is `base_port .. base_port + span - 1`. A range that passes 65535 raises `ValueError`. |
| `path` | Any file or directory in the worktree. Default: the current directory. |
| `name` | A [named port](#named-ports-api-web-db) of this worktree, e.g. `"api"`. |
| `key` | `"path"` (default) hashes the worktree's real path. `"branch"` hashes the branch name, so the port follows the branch (and changes when you switch). Detached HEAD falls back to the path. |
| `salt` | Mixed into the hash. Change it to re-roll every non-main port, e.g. to fix a collision or to separate projects that share a base port. |
| `skip_unsafe` | Never return a port that browsers block (`ERR_UNSAFE_PORT`): 5060, 6000, 6665-6669 and the rest of the [Fetch "bad ports" list](https://fetch.spec.whatwg.org/#port-blocking). |
| `main` | `"base"` (default): the main checkout always gets the first usable port of the range. `"hash"`: hash it like any other worktree (use for several clones). |
| `require_git` | Raise `NotAGitRepoError` instead of hashing the directory when `path` is not in a repo. |
| `use_git` | `False` never spawns `git`; parse the `.git` files instead. |
| `cache` | Reuse the git lookup for the same `path` (see [`clear_cache()`](#faq)). |

Also:

- `get_worktree_ports(["api", "web"], ...) -> dict[str, int]`: distinct ports for several services.
- `list_worktree_ports(...) -> list[WorktreeEntry]`: every worktree of the repo with its port, and
  which ones collide (`collides_with`). Emits a `WorktreeCollisionWarning` unless `warn=False`.
- `worktree_status(...) -> list[WorktreeStatus]`: `list_worktree_ports` plus who is listening.
- `find_free_port(...)`: like `get_worktree_port` but probes forward if the port is busy right now.
  **Opt-in; breaks determinism** (the answer depends on what else is running) and is racy.
- `worktree_port_info(...)`: the port plus root, kind (`main`/`linked`/`submodule`/`bare`/`plain`),
  branch, and what was hashed.
- `stop_worktree_port(path=None, *, name=None, timeout=5.0, force=True, dry_run=False, only_owned=True, ...)`
  and `stop_all_worktree_ports(...)`: see [Stopping servers](#stopping-servers).
- `is_port_free(port, host=None)`, `find_listeners(ports)`, `collision_probability(n, slots)`.

## Command line

`worktreeport` or `python -m worktreeport`. All commands take `--base`, `--span`, `--key`,
`--salt`, `--main`, `-C DIR`, `--no-skip-unsafe`, `--require-git`, `--no-git`. Defaults can come
from `WORKTREEPORT_BASE`, `WORKTREEPORT_SPAN`, `WORKTREEPORT_SALT`.

| Command | What it does |
| --- | --- |
| `worktreeport [port]` | Print this worktree's port. `--env` prints `PORT=8165`, `--json` prints details, `--free` probes forward if busy, `--name api` prints a named port. |
| `worktreeport env` | `PORT=...` lines. `--export` (`export PORT=...`, for `eval`), `--dotenv` (for `.env`/docker compose; adds a comment header), `--json`, `--name` (repeatable), `--env-name`. |
| `worktreeport run -- CMD...` | Run `CMD` with `PORT` set and `{port}` / `{port:name}` substituted in its arguments. `{{port}}` is a literal `{port}`. |
| `worktreeport status` | Table of every worktree: branch, port, running/idle, PID and process. `--json`, `--watch [SECONDS]`, `--color`. |
| `worktreeport stop` | Stop the server(s) on this worktree's port (`--all`, `-n NAME`, `--dry-run`, `--force`, `--yes`, `--json`, `--timeout`). See [Stopping servers](#stopping-servers). |
| `worktreeport list` | Every worktree and its port. `--json`, `--fail-on-collision` (exit 3). |

Exit codes: `0` ok, `1` runtime error, `2` bad arguments, `3` collision with `--fail-on-collision`,
`127` command not found (`run`). Otherwise `run` returns the command's own exit code.

## Named ports (api, web, db)

A worktree often runs more than one service.

```python
get_worktree_port(8000)  # the worktree's main port (web)
get_worktree_port(8000, name="api")  # another, deterministic, never equal to the one above
get_worktree_ports(["api", "db"], 8000)  # {"api": 8213, "db": 8766}: guaranteed distinct
```

```console
$ worktreeport env --name api --name db
PORT=8165
PORT_API=8426
PORT_DB=8771
$ worktreeport run --name api -- sh -c 'echo web={port} api={port:api}'
```

Rules, stated plainly:

- Within one worktree, `get_worktree_ports([...])` guarantees all ports are different from each
  other and from the worktree's default port. If two names hash to the same port, the
  alphabetically later one is deterministically re-hashed. That means the result depends on the
  *set* of names: always pass the same set.
- A single `name=` is distinct from the default port but not checked against names you did not
  pass.
- Across worktrees nothing is guaranteed: with `k` ports per worktree, the [birthday math](#determinism-and-collisions-the-honest-version)
  runs on `n * k` ports. Raise `span` when you run many services (`--span 5000`).
- Named ports are always hashed. The main checkout's `api` is not `base_port`.

## Status: which worktree is running?

```console
$ worktreeport status
WORKTREE                  BRANCH     PORT  STATE    PID/PROCESS
  ~/code/app              main       8000  idle     -
* ~/code/app-fix-login    fix-login  8165  running  41872 python3.12
  ~/code/app-billing-v2   billing-v2 8219  running  41990 node
```

- Read-only. It never signals or kills anything.
- Highlights the current worktree (`*`, and color on a terminal; `--color always|never`, `NO_COLOR`
  respected). `!` before a port means another worktree shares it.
- `--json` includes `path, branch, port, is_main, listening, pid, process, cmdline, collision, current`.
  `branch` is `"detached"` for a detached HEAD.
- `--watch 2` refreshes every 2 seconds until Ctrl-C.
- How the listener is found: Linux reads `/proc/net/tcp*` and `/proc/<pid>/fd`; macOS/BSD use
  `lsof`; Windows uses `netstat` and `tasklist`; if none works, a bind probe says "busy" with an
  unknown PID. A busy port owned by a process you may not inspect shows `running` with
  `? (not visible)`.
- The process shown is whatever owns the port, which might not be a process from that worktree
  (that is exactly the collision you want to notice). Live detection is exercised against real
  servers on Linux, macOS and Windows in CI.

## Stopping servers

"Port 8165 is already in use" is usually your own dev server from a worktree you forgot about.

```console
$ worktreeport stop --dry-run          # what would be stopped?
PORT  PID    PROCESS  OUTCOME     WORKTREE / NOTE
8165  41872  node     would_stop  ~/src/app-feature-x
$ worktreeport stop                    # asks first (or pass --yes)
$ worktreeport stop --all --yes        # every worktree of this repository
$ worktreeport stop -n api             # the named port "api" of this worktree
```

```python
from worktreeport import stop_worktree_port, stop_all_worktree_ports

for r in stop_worktree_port(
    dry_run=True
):  # StoppedProcess(pid, port, name, cmdline, outcome, worktree, role, detail)
    print(r.pid, r.name, r.outcome)
stop_worktree_port(timeout=5, force=True)  # [] when nothing listens - never an error
```

**It is deliberately conservative.** A process is only stopped when *all* of these hold:

1. it listens on this worktree's port (the port is computed, never guessed),
2. it belongs to **you** (same user), and
3. its working directory, or that of one of its parent processes, is **inside this worktree**.

Anything else on that port (another user's process, a Docker proxy, a server started from a
different directory) is reported as `skipped_foreign` and left running. PID 1, the `worktreeport`
process itself and **every one of its ancestors** (your shell, your terminal) are never touched,
even with `--allow-foreign` / `only_owned=False`. A process group that contains `worktreeport` or
one of its ancestors is never expanded.

**How.** `SIGTERM` (Windows: `taskkill` without `/F`), wait up to `--timeout` seconds (default 5),
then, with `--force` (library default `force=True`; the CLI asks you to opt in), `SIGKILL`
(`taskkill /F /T`). Without force, a process that ignores the request is reported as `survived`
and the exit code is `1`.

**Reload-style servers** (`nodemon`, `flask --debug`, `uvicorn --reload`, `npm run dev` ->
`node`): the process holding the socket is a *child* of a supervisor that would respawn it. The
listener's descendants and the other members of its process group that pass the same checks are
stopped too, supervisors first, and shown with role `related`. If the port is occupied again
after the stop (something respawned it), the result says so in `detail`.

| outcome | meaning |
| --- | --- |
| `terminated` / `killed` | exited after the polite request / had to be force-killed |
| `would_stop` | `--dry-run`: nothing was signalled |
| `skipped_foreign` | not yours, not from this worktree, or the owner is not visible to you |
| `skipped_protected` | PID 1, this process or one of its ancestors |
| `survived` / `failed` | still running (no force) / could not be signalled or ignored a force kill |

Platform notes: Linux reads `/proc`; macOS uses `lsof` and `ps`; Windows uses the Win32 API (via
`ctypes`) and `taskkill`. Windows has no process groups, so only the listener and its descendants
are stopped (not a supervisor that merely started it), and console servers do not receive a
graceful request at all, so they are ended by the force step (`--force`). `stop` only ever acts on
ports this tool computed for the worktree; it never scans for or kills "everything on the machine".

## Recipes

**uvicorn / FastAPI**

```console
worktreeport run -- uvicorn app:app --reload --port {port}
# or in Python:  uvicorn.run("app:app", port=get_worktree_port(8000))
```

**Flask**

```console
flask run --port "$(worktreeport)"
```

```python
app.run(port=get_worktree_port(5000))
```

**Django**

```console
python manage.py runserver "127.0.0.1:$(worktreeport --base 8000)"
```

**Vite** (Vite ignores the `PORT` variable, so pass the flag)

```json
{ "scripts": { "dev": "worktreeport run -- vite --port {port} --strictPort" } }
```

**`npm run dev`, Next.js, Create React App** (these read `PORT`)

```console
PORT=$(worktreeport) npm run dev          # the variable is read by the child: fine
worktreeport run -- npm run dev           # same, and also substitutes {port}
```

Shell gotcha: `PORT=$(worktreeport) cmd "$PORT"` does **not** work, because `$PORT` in the arguments is
expanded before the assignment applies. Use `cmd --port "$(worktreeport)"` or `worktreeport run`.

**docker compose**

```console
worktreeport env --dotenv -n api -n db > .env
```

```yaml
services:
  web:
    ports: ["${PORT}:3000"]
  api:
    ports: ["${PORT_API}:4000"]
```

**Makefile / justfile**

```make
dev:
	@eval "$$(worktreeport env --export --name api)"; \
	  uvicorn api:app --port $$PORT_API & vite --port $$PORT
```

**Monorepo.** Run it from any subdirectory: every directory of a worktree gets that worktree's
ports. Use names (`web`, `api`) for the services.

**Several clones of one repo.** Each clone is a "main" checkout, so by default all would get
`base_port`. Use `main="hash"` (`--main hash`) so clones are hashed by path like linked worktrees.

**Git hooks and scripts.** `GIT_DIR`, `GIT_WORK_TREE` and friends are ignored, and the answer is
for `path` (default: cwd), so it is correct inside hooks. If `git` is not on `PATH`, or exits with
an error (for example "dubious ownership"), the `.git` files are parsed instead.

## How it works

1. Find the worktree root with **one** `git rev-parse` call (cached per path): `--git-dir` versus
   `--git-common-dir` tells the main checkout from a linked worktree, `--show-superproject-working-tree`
   (and the `.git/modules/` layout) marks submodules, `--is-bare-repository` marks bare repos.
   Without git, the `.git` file/directory layout is parsed. Paths are normalized: symlinks
   resolved, `/` separators, case-folded on Windows and case-insensitive filesystems, NFC on macOS.
2. Rule for the main checkout (`main="base"`): it gets the first usable port of the range
   (`base_port` itself unless that port is browser-blocked). Linked worktrees, submodules, bare
   repositories and plain directories are hashed into the *remaining* ports, so none of them can
   ever collide with the main checkout.
3. Hash: `sha256("worktreeport/1" NUL salt NUL "path" NUL <normalized path>)`, first 8 bytes as an
   integer, modulo the number of usable ports. Never Python's `hash()`, so it does not depend on
   `PYTHONHASHSEED`, the interpreter or the OS. The unusable (browser-blocked) ports are removed
   from the range *before* the modulo, so the choice stays uniform and needs no retry loop.
4. The scheme is a public contract: the tests pin golden values, and a change would be a major
   version.

Performance (CPython 3.13, Linux, 8 cores; `python benchmarks/bench.py`):

| Call | Median |
| --- | --- |
| `get_worktree_port` (cached) | 9 µs |
| `get_worktree_port(key="branch")` (cached; reads `HEAD`) | 17 µs |
| first call per path (one `git rev-parse`) | 2.7 ms |
| first call with `use_git=False` (file parse) | 55 µs |
| `list_worktree_ports` with 22 worktrees | 5.3 ms |

`import worktreeport` takes about 16 ms, mostly standard library.

## Determinism and collisions: the honest version

A hash can map two worktrees to the same port. This is the
[birthday problem](https://en.wikipedia.org/wiki/Birthday_problem). With `n` worktrees (not
counting main) hashed into `S` ports, the chance that at least one pair collides is
`1 - S(S-1)...(S-n+1) / S^n` (computed exactly by `collision_probability(n, S)`):

| Linked worktrees | span 1000 (999 slots) | span 2000 | span 5000 |
| ---: | ---: | ---: | ---: |
| 2 | 0.1% | 0.1% | 0.0% |
| 5 | 1.0% | 0.5% | 0.2% |
| 10 | 4.4% | 2.2% | 0.9% |
| 20 | 17.4% | 9.1% | 3.7% |
| 30 | 35.6% | 19.6% | 8.3% |
| 50 | 71.3% | 46.1% | 21.8% |

- Most people have 2 to 6 worktrees alive at once: roughly a 0.1% to 1.5% chance with the defaults.
  A 50% chance needs 38 worktrees at the default span.
- If you run named services, count `worktrees × (1 + names)` ports.
- The main checkout never collides with a linked worktree (it owns the first port).
- Two **clones** collide by default (both are "main"); use `main="hash"`.
- Nothing is stored anywhere, so there is no registry that can go stale. That is the trade-off:
  no coordination means no guarantee.

What to do about it:

1. `worktreeport list` (or `status`) shows collisions with `!`, and `list_worktree_ports` emits a
   `WorktreeCollisionWarning`. `worktreeport list --fail-on-collision` is a one-line CI/dev check.
2. Re-roll with a different `salt` (`--salt v2`, or `WORKTREEPORT_SALT`). The salt must be the
   same for every worktree of the project, so put it in one shared place (your dev script).
3. Widen the range (`--span 5000`).
4. Optionally use `find_free_port`, accepting that it is no longer deterministic.

Determinism is tested: the same worktree gives the same port across processes and `PYTHONHASHSEED`
values, from any subdirectory and through symlinks, and the 200,000-path distribution test passes a
chi-square check (see `tests/test_statistics.py`).

## Compared with existing tools

Several command-line tools already assign ports to worktrees by hashing. They did it first and
some do more than this package (reverse proxies, subdomains). The descriptions below come from
their READMEs at the time of writing; check their repositories for current behaviour.

| Tool | What it does | Shape |
| --- | --- | --- |
| [wtport](https://github.com/igtm/worktree-port) | Hashes the worktree name into a port and fails if two worktrees collide | CLI |
| [comport](https://github.com/windymelt/comport) | Hashes the worktree path into a port range | CLI |
| [wtdev](https://github.com/Dave-56/wtdev) | Main checkout on port 3000, other worktrees hashed from their path | CLI |
| [portree](https://github.com/fairy-pitta/portree) | Hashes branch and service into ports, plus a reverse proxy | CLI |
| [branch-localhost](https://npm.io/package/branch-localhost) | Hashes the branch name into a port, gives `my-feature.localhost:4123` URLs | npm package |
| [worktree-portless](https://github.com/chiefkes/worktree-portless) | Hashes repo and worktree name into ports, with subdomains | CLI |
| **worktreeport** | Same hashing idea as an **importable, zero-dependency Python library** with a small CLI, named ports, a status view and `run` | PyPI package |

When these are the right choice: if your project is not Python, or you want subdomains or a
reverse proxy, use one of them. `worktreeport` is for Python tools, dev scripts, test fixtures
and frameworks that want `get_worktree_port()` as a function call, with the edge cases (linked
worktrees, bare repos, submodules, no git, symlinks, browser-blocked ports) handled and tested.
When this was written (December 2026), none of the above had a PyPI package under its own name (the PyPI name `comport` belongs to an unrelated stub).

Neighbours that solve a different problem: `portpicker` / `free-port` pick a *random free* port
(different on every run), which is what `find_free_port` does for you as an opt-in fallback.

## FAQ

**Why not just pick a random free port?** Because it changes on every run: bookmarks, OAuth redirect
URIs, CORS allow-lists, proxy configs and "which tab is which" all break. A stable port per
worktree fixes the thing you actually care about.

**Does the port change when I switch branches?** Not with the default `key="path"`: the port belongs
to the directory. Use `key="branch"` if you want it to follow the branch.

**Can two worktrees get the same port?** Yes, rarely; see the table above and the remedies.

**What if I move or rename a worktree?** The path changes, so the port does (for `key="path"`).
`git worktree move` then `worktreeport` shows the new one.

**Why is the main checkout always `base_port`?** So the port you already use keeps working, and so
the main checkout can never collide with a linked worktree.

**Which ports are skipped?** The 83 ports of the WHATWG Fetch "bad ports" list (including 0), which
Chrome and Firefox refuse to connect to. Disable with `skip_unsafe=False` / `--no-skip-unsafe`.

**Does it work without git installed?** Yes, it parses `.git` files. `git` is only used for
accuracy and to list worktrees.

**Why does it say `plain`?** `path` is not inside a git repository; the directory itself is hashed.
Use `require_git=True` to make that an error instead.

**It returns a stale answer after I `rm -rf` and re-clone.** Lookups are cached per path for the
life of the process; call `worktreeport.clear_cache()` (a cached entry is dropped automatically
when its git directory disappears).

**Does `status` kill anything?** No. It is read-only.

## Limitations

- Hash-based, so collisions are possible; there is no shared registry (by design).
- `key="path"`: moving a worktree changes its port. `key="branch"`: switching branches does.
- `main="base"`: separate clones of one repo are each a "main" checkout and share `base_port`;
  use `main="hash"`.
- Named ports are unique within a worktree, not across worktrees.
- `find_free_port` and `status` are point-in-time snapshots and inherently racy.
- Case-insensitive filesystems are detected by probing the last path component; unusual mounts
  could be misdetected (the effect is two spellings of one path getting different ports).
- Two different mount points or bind mounts of the same directory look like different paths.
- IPv4 and IPv6 loopback are probed for `find_free_port`; a server bound to a specific non-loopback
  address is only seen if you pass `host=`.
- On macOS and Windows, process lookup shells out to `lsof` / `netstat`; if they are unavailable you
  still get running/idle, but no PID.
- CI runs the full test suite on Linux (Python 3.9-3.13), macOS (3.9, 3.13) and Windows (3.9,
  3.13), with real servers in real linked worktrees. Python 3.10-3.12 are tested on Linux only.
  On Windows, 10 tests are skipped with an explicit reason: two filesystem-case tests that need
  POSIX permissions, and eight `stop` tests that need POSIX signals or process groups
  (SIGTERM-vs-SIGKILL semantics, supervisor/child groups).
- On Windows, `stop` ends a console server with `taskkill /F` (needs `--force` on the CLI); it
  cannot stop a supervisor that merely launched the server, because Windows has no process groups.
- It does not start servers, proxy traffic or edit your config files (except what you redirect to a
  file yourself).

## Development

```console
uv sync                    # or: pip install -e . pytest hypothesis pytest-cov ruff mypy
pytest                     # includes end-to-end tests with real worktrees and real servers
ruff check . && ruff format --check . && mypy
python benchmarks/bench.py
```

The tests create real repositories and run `git worktree add`; they need `git` on `PATH`. The
end-to-end tests also use `flask`, `uvicorn` and `node`/`npm` when present and skip otherwise.

## License

MIT. See [LICENSE](LICENSE).
