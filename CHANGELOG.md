# Changelog

All notable changes to this project are documented here. The format follows
[Keep a Changelog](https://keepachangelog.com/en/1.1.0/) and the project uses
[Semantic Versioning](https://semver.org/). The hash scheme (`worktreeport/1`) is part of the
public contract: changing the port a given worktree receives requires a major version.

## [0.1.0] - 2026-12-03

### Added
- `get_worktree_port()`: deterministic SHA-256 based port per git worktree, with `base_port`,
  `span`, `path`, `key` (`"path"` / `"branch"`), `salt`, `skip_unsafe`, `main`, `require_git`,
  `use_git`, `cache`.
- Main-checkout rule: the main checkout gets the first usable port of the range; linked worktrees,
  submodules, bare repositories and plain directories are hashed into the rest.
- Robust worktree resolution: linked worktrees (`.git` file), bare repositories, detached HEAD,
  unborn branches, submodules, `--separate-git-dir`, symlinked and case-insensitive paths, Windows
  path normalization, reftable HEAD stubs, git hook environments (`GIT_DIR` ignored), and a
  git-less fallback that parses the `.git` files.
- Browser-unsafe ports (WHATWG Fetch "bad ports") are skipped without retry loops.
- `get_worktree_port(name=...)` and `get_worktree_ports([...])`: named ports, distinct within a
  worktree.
- `list_worktree_ports()` with collision detection and `WorktreeCollisionWarning`.
- `worktree_status()`: per worktree port, branch, running/idle, PID, process name, command line
  (read-only listener detection on Linux, macOS, Windows).
- `find_free_port()` and `is_port_free()` (opt-in; documented as breaking determinism).
- CLI: `worktreeport [port]`, `env` (`--export`, `--dotenv`, `--json`), `run -- CMD {port}`,
  `status` (`--json`, `--watch`), `list` (`--json`, `--fail-on-collision`).
- `stop_worktree_port()`, `stop_all_worktree_ports()` and `worktreeport stop` (`--all`, `-n`,
  `--dry-run`, `--force`, `--yes`, `--json`, `--timeout`): stop the servers on a worktree's port,
  only processes you own that run inside that worktree, never PID 1, the caller or its ancestors;
  reload-style supervisor/child servers are handled; graceful first, then force.
- Typed (`py.typed`), zero runtime dependencies, Python 3.9 - 3.13.
