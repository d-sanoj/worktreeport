"""End-to-end: real servers on the ports worktreeport assigns, in real worktrees."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from conftest import GitRunner
from helpers import BIN, SERVER, cli_env, http_get, serve, server_argv
from worktreeport import get_worktree_port, list_worktree_ports

BASE, SPAN = 24000, 4000
SH = shutil.which("sh")


def add_wt(git: GitRunner, repo: Path, tmp_path: Path, name: str, *extra: str) -> Path:
    wt = tmp_path / name
    git(repo, "worktree", "add", "-q", *extra, str(wt), *([] if extra else ["-b", name]))
    return wt


def http_server(port: int) -> list[str]:
    return server_argv(port)


def mark(wt: Path, text: str) -> None:
    (wt / "whoami.txt").write_text(text)


def test_two_linked_worktrees_serve_simultaneously(
    repo: Path, git: GitRunner, tmp_path: Path
) -> None:
    """The headline use case: no 'Address already in use' across worktrees."""
    a = add_wt(git, repo, tmp_path, "feature-login")
    b = add_wt(git, repo, tmp_path, "billing-v2")
    for wt in (repo, a, b):
        mark(wt, wt.name)
    ports = {wt.name: get_worktree_port(BASE, span=SPAN, path=wt) for wt in (repo, a, b)}
    assert len(set(ports.values())) == 3
    with contextlib.ExitStack() as stack:
        for wt in (repo, a, b):
            port = ports[wt.name]
            stack.enter_context(serve(http_server(port), port, wt))
        for name, port in ports.items():
            assert http_get(port, "/whoami.txt") == name


def test_restart_gets_same_port_so_bookmarks_survive(
    repo: Path, git: GitRunner, tmp_path: Path
) -> None:
    a = add_wt(git, repo, tmp_path, "bookmark")
    mark(a, "v1")
    port = get_worktree_port(BASE, span=SPAN, path=a)
    with serve(http_server(port), port, a):
        assert http_get(port, "/whoami.txt") == "v1"
    mark(a, "v2")
    with serve(http_server(get_worktree_port(BASE, span=SPAN, path=a)), port, a):
        assert http_get(port, "/whoami.txt") == "v2"


def test_same_port_twice_really_does_collide_without_the_tool(
    repo: Path, git: GitRunner, tmp_path: Path
) -> None:
    """Control experiment: the failure this library prevents is real."""
    a = add_wt(git, repo, tmp_path, "ctl-a")
    b = add_wt(git, repo, tmp_path, "ctl-b")
    with serve(http_server(BASE + 3990), BASE + 3990, a):
        proc = subprocess.run(
            [*http_server(BASE + 3990)],
            cwd=b,
            capture_output=True,
            text=True,
            check=False,
            timeout=15,
        )
        assert proc.returncode != 0
        assert (
            "Address already in use" in proc.stderr
            or "Errno 98" in proc.stderr
            or "10048" in proc.stderr
        )


@pytest.mark.skipif(SH is None, reason="needs a POSIX shell")
def test_env_var_injection_via_shell_substitution(
    repo: Path, git: GitRunner, tmp_path: Path
) -> None:
    """Capture the port in a shell variable, then hand it to a server."""
    a = add_wt(git, repo, tmp_path, "shell-a")
    b = add_wt(git, repo, tmp_path, "shell-b")
    cmd = (
        f"PORT=$(worktreeport port --base {BASE} --span {SPAN}); "
        f'exec "{Path(sys.executable).as_posix()}" "{SERVER.as_posix()}" "$PORT"'
    )
    pa = get_worktree_port(BASE, span=SPAN, path=a)
    pb = get_worktree_port(BASE, span=SPAN, path=b)
    mark(a, "A")
    mark(b, "B")
    assert SH is not None
    with serve([SH, "-c", cmd], pa, a), serve([SH, "-c", cmd], pb, b):
        assert http_get(pa, "/whoami.txt") == "A"
        assert http_get(pb, "/whoami.txt") == "B"


def test_run_subcommand_starts_servers_in_two_worktrees(
    repo: Path, git: GitRunner, tmp_path: Path
) -> None:
    a = add_wt(git, repo, tmp_path, "run-a")
    b = add_wt(git, repo, tmp_path, "run-b")
    mark(a, "RA")
    mark(b, "RB")
    base = ["worktreeport", "run", "--base", str(BASE), "--span", str(SPAN), "--", sys.executable]
    argv = [*base, str(SERVER), "{port}"]
    pa = get_worktree_port(BASE, span=SPAN, path=a)
    pb = get_worktree_port(BASE, span=SPAN, path=b)
    with serve(argv, pa, a), serve(argv, pb, b):
        assert http_get(pa, "/whoami.txt") == "RA"
        assert http_get(pb, "/whoami.txt") == "RB"


def test_status_sees_both_running_worktrees_via_cli(
    repo: Path, git: GitRunner, tmp_path: Path
) -> None:
    a = add_wt(git, repo, tmp_path, "st-a")
    b = add_wt(git, repo, tmp_path, "st-b")
    pa = get_worktree_port(BASE, span=SPAN, path=a)
    pb = get_worktree_port(BASE, span=SPAN, path=b)
    with serve(http_server(pa), pa, a), serve(http_server(pb), pb, b):
        out = subprocess.run(
            [
                sys.executable,
                "-m",
                "worktreeport",
                "status",
                "--json",
                "--base",
                str(BASE),
                "--span",
                str(SPAN),
            ],
            cwd=a,
            env=cli_env(),
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    rows = {Path(r["path"]).name: r for r in json.loads(out)}
    assert rows["st-a"]["listening"]
    assert rows["st-b"]["listening"]
    assert not rows["proj"]["listening"]
    assert rows["st-a"]["current"]


def test_flask_servers_in_two_worktrees(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    pytest.importorskip("flask")
    app = (
        "import os, socket\n"
        # http.server (used by werkzeug) calls getfqdn() while binding, which can block for
        # minutes on CI runners with slow reverse DNS (macOS). Not what is being tested here.
        "socket.getfqdn = lambda name='': 'localhost'\n"
        "from flask import Flask\napp = Flask(__name__)\n"
        "@app.get('/')\ndef index():\n    return os.path.basename(os.getcwd())\n"
        "app.run(port=int(os.environ['PORT']))\n"
    )
    wts = [add_wt(git, repo, tmp_path, f"flask-{n}") for n in "ab"]
    ports = [get_worktree_port(BASE, span=SPAN, path=w) for w in wts]
    for w in wts:
        (w / "app.py").write_text(app)
    envs = [cli_env({"PORT": str(p)}) for p in ports]
    with (
        serve([sys.executable, "app.py"], ports[0], wts[0], envs[0]),
        serve([sys.executable, "app.py"], ports[1], wts[1], envs[1]),
    ):
        assert http_get(ports[0]) == "flask-a"
        assert http_get(ports[1]) == "flask-b"


def test_uvicorn_servers_in_two_worktrees(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    pytest.importorskip("uvicorn")
    app = (
        "import os\nasync def app(scope, receive, send):\n"
        "    if scope['type'] != 'http':\n        return\n"
        "    await send({'type': 'http.response.start', 'status': 200, 'headers': []})\n"
        "    await send({'type': 'http.response.body', 'body': os.path.basename(os.getcwd()).encode()})\n"
    )
    wts = [add_wt(git, repo, tmp_path, f"uv-{n}") for n in "ab"]
    for w in wts:
        (w / "asgi.py").write_text(app)
    ports = [get_worktree_port(BASE, span=SPAN, path=w) for w in wts]
    argv = [
        "worktreeport",
        "run",
        "--base",
        str(BASE),
        "--span",
        str(SPAN),
        "--",
        sys.executable,
        "-m",
        "uvicorn",
        "asgi:app",
        "--port",
        "{port}",
        "--host",
        "127.0.0.1",
    ]
    with serve(argv, ports[0], wts[0]), serve(argv, ports[1], wts[1]):
        assert http_get(ports[0]) == "uv-a"
        assert http_get(ports[1]) == "uv-b"


NODE = shutil.which("node")
NPM = shutil.which("npm")


@pytest.mark.skipif(NODE is None, reason="node not installed")
def test_node_http_server_with_port_env(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    js = (
        "require('http').createServer((q, r) => r.end(require('path').basename(process.cwd())))"
        ".listen(Number(process.env.PORT), '127.0.0.1');"
    )
    wts = [add_wt(git, repo, tmp_path, f"node-{n}") for n in "ab"]
    ports = [get_worktree_port(BASE, span=SPAN, path=w) for w in wts]
    argv = ["worktreeport", "run", "--base", str(BASE), "--span", str(SPAN), "--", "node", "-e", js]
    with serve(argv, ports[0], wts[0]), serve(argv, ports[1], wts[1]):
        assert http_get(ports[0]) == "node-a"
        assert http_get(ports[1]) == "node-b"


@pytest.mark.skipif(NPM is None, reason="npm not installed")
def test_npm_run_dev_vite_style(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    """`PORT=$(worktreeport) npm run dev` and a vite-like `--port` flag via `run`."""
    server = (
        "const port = process.argv.includes('--port') ? Number(process.argv[process.argv.indexOf('--port') + 1])"
        " : Number(process.env.PORT);\n"
        "require('http').createServer((q, r) => r.end('vite-ish ' + port)).listen(port, '127.0.0.1');\n"
    )
    pkg = {
        "name": "demo",
        "private": True,
        "scripts": {"dev": "node dev-server.js", "dev:flag": "node dev-server.js --port"},
    }
    wts = [add_wt(git, repo, tmp_path, f"npm-{n}") for n in "ab"]
    ports = [get_worktree_port(BASE, span=SPAN, path=w) for w in wts]
    for w in wts:
        (w / "dev-server.js").write_text(server)
        (w / "package.json").write_text(json.dumps(pkg))
    if os.name == "posix":  # `sh` on Windows (Git Bash) has a different PATH/quoting model
        assert SH is not None
        one = f"PORT=$(worktreeport --base {BASE} --span {SPAN}); export PORT; exec npm run dev --silent"
        with serve([SH, "-c", one], ports[0], wts[0]):
            assert http_get(ports[0]) == f"vite-ish {ports[0]}"
    argv = [
        "worktreeport",
        "run",
        "--base",
        str(BASE),
        "--span",
        str(SPAN),
        "--",
        "npm",
        "run",
        "dev:flag",
        "--silent",
        "--",
        "{port}",
    ]
    with serve(argv, ports[1], wts[1]):
        assert http_get(ports[1]) == f"vite-ish {ports[1]}"


def test_monorepo_subdirectories_share_the_worktree_port(
    repo: Path, git: GitRunner, tmp_path: Path
) -> None:
    wt = add_wt(git, repo, tmp_path, "mono")
    web = wt / "packages" / "web"
    api = wt / "packages" / "api"
    web.mkdir(parents=True)
    api.mkdir(parents=True)
    default = get_worktree_port(BASE, span=SPAN, path=wt)
    assert get_worktree_port(BASE, span=SPAN, path=web) == default
    assert get_worktree_port(BASE, span=SPAN, path=api) == default
    web_port = get_worktree_port(BASE, span=SPAN, path=web, name="web")
    api_port = get_worktree_port(BASE, span=SPAN, path=api, name="api")
    assert web_port == get_worktree_port(BASE, span=SPAN, path=wt, name="web")
    assert len({default, web_port, api_port}) == 3
    # and from a service directory via the CLI, the whole set comes out consistently
    out = subprocess.run(
        [
            sys.executable,
            "-m",
            "worktreeport",
            "env",
            "-n",
            "web",
            "-n",
            "api",
            "--base",
            str(BASE),
            "--span",
            str(SPAN),
        ],
        cwd=api,
        env=cli_env(),
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert out.split() == [f"PORT={default}", f"PORT_API={api_port}", f"PORT_WEB={web_port}"]


def test_repo_cloned_twice(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    """Clones are all 'main' checkouts: default rule collides, main='hash' separates them."""
    clones = []
    for n in range(6):
        c = tmp_path / f"clone-{n}"
        git(tmp_path, "clone", "-q", str(repo), str(c))
        clones.append(c)
    default = {get_worktree_port(BASE, span=SPAN, path=c) for c in clones}
    assert default == {BASE}  # documented limitation of main="base"
    hashed = {get_worktree_port(BASE, span=SPAN, path=c, main="hash") for c in clones}
    assert len(hashed) >= 5
    # servers from two clones can then run together
    p0, p1 = (get_worktree_port(BASE, span=SPAN, path=c, main="hash") for c in clones[:2])
    if p0 != p1:
        mark(clones[0], "c0")
        mark(clones[1], "c1")
        with serve(http_server(p0), p0, clones[0]), serve(http_server(p1), p1, clones[1]):
            assert http_get(p0, "/whoami.txt") == "c0"
            assert http_get(p1, "/whoami.txt") == "c1"


def test_detached_head_worktree_serves(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    wt = add_wt(git, repo, tmp_path, "detached-wt", "--detach")
    mark(wt, "detached")
    port = get_worktree_port(BASE, span=SPAN, path=wt)
    assert port == get_worktree_port(BASE, span=SPAN, path=wt, key="branch")  # falls back to path
    with serve(http_server(port), port, wt):
        assert http_get(port, "/whoami.txt") == "detached"
    git(wt, "checkout", "-q", "-b", "now-on-a-branch")
    assert get_worktree_port(BASE, span=SPAN, path=wt) == port  # key=path survives checkout


def test_path_with_spaces_and_unicode_serves(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    wt = tmp_path / "my feature ünï 日本"
    git(repo, "worktree", "add", "-q", str(wt), "-b", "unicode-branch")
    mark(wt, "unicode")
    port = get_worktree_port(BASE, span=SPAN, path=wt)
    out = subprocess.run(
        [sys.executable, "-m", "worktreeport", "--base", str(BASE), "--span", str(SPAN)],
        cwd=wt,
        env=cli_env(),
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert int(out) == port
    rows = list_worktree_ports(BASE, span=SPAN, path=wt, warn=False)
    assert any(e.path.endswith("ünï 日本") and e.port == port for e in rows)
    with serve(http_server(port), port, wt):
        assert http_get(port, "/whoami.txt") == "unicode"
    # env output survives spaces too
    envout = subprocess.run(
        [
            sys.executable,
            "-m",
            "worktreeport",
            "env",
            "--dotenv",
            "--base",
            str(BASE),
            "--span",
            str(SPAN),
        ],
        cwd=wt,
        env=cli_env(),
        capture_output=True,
        text=True,
        check=True,
    ).stdout
    assert f"PORT={port}" in envout.splitlines()


@pytest.mark.skipif(SH is None, reason="needs a POSIX shell")
def test_git_hook_like_minimal_environment(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    """Hooks run with GIT_DIR (etc.) set and a bare-bones environment."""
    wt = add_wt(git, repo, tmp_path, "hooked")
    expected = get_worktree_port(BASE, span=SPAN, path=wt)
    out_file = tmp_path / "hook-out.txt"
    hooks_dir = repo / ".git" / "hooks"
    hooks_dir.mkdir(exist_ok=True)
    hook = hooks_dir / "post-commit"
    exe = Path(sys.executable).as_posix()
    out_posix = out_file.as_posix()
    hook.write_text(
        f'#!/bin/sh\n"{exe}" -m worktreeport --base {BASE} --span {SPAN} > "{out_posix}"\n'
        f'echo "GIT_DIR=$GIT_DIR" >> "{out_posix}.env"\n'
    )
    hook.chmod(0o755)
    (wt / "f.txt").write_text("x")
    git(wt, "add", "f.txt")
    # Run the commit with a scrubbed environment, like a CI hook runner would.
    minimal = {
        "PATH": f"{BIN}:/usr/bin:/bin",
        "HOME": str(tmp_path),
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_AUTHOR_NAME": "T",
        "GIT_AUTHOR_EMAIL": "t@e.x",
        "GIT_COMMITTER_NAME": "T",
        "GIT_COMMITTER_EMAIL": "t@e.x",
    }
    subprocess.run(
        ["git", "commit", "-q", "-m", "hooked"],
        cwd=wt,
        env=minimal,
        check=True,
        capture_output=True,
    )
    # post-commit of *linked* worktrees runs from the shared hooks dir with GIT_DIR set to the
    # worktree's admin dir; the hook must still report the right port for its cwd.
    assert out_file.read_text().strip() == str(expected)
    assert "GIT_DIR=" in Path(f"{out_file}.env").read_text()


def test_minimal_environment_without_home_or_path_git(repo: Path) -> None:
    """env -i: no HOME, no git on PATH -> falls back to .git file parsing, same answer."""
    expected = get_worktree_port(BASE, span=SPAN, path=repo)
    proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "worktreeport",
            "--base",
            str(BASE),
            "--span",
            str(SPAN),
            "-C",
            str(repo),
        ],
        env={
            "PATH": "/nonexistent",
            **({"SYSTEMROOT": os.environ["SYSTEMROOT"]} if os.name == "nt" else {}),
        },
        capture_output=True,
        text=True,
        check=True,
    )
    assert int(proc.stdout) == expected


def test_list_shows_running_collision_free_layout_for_many_worktrees(
    repo: Path, git: GitRunner, tmp_path: Path
) -> None:
    for n in range(12):
        add_wt(git, repo, tmp_path, f"many-{n}")
    entries = list_worktree_ports(BASE, span=SPAN, path=repo, warn=False)
    assert len(entries) == 13
    # Random temp paths: a genuine hash collision happens in ~1.6% of runs, so assert that the
    # report is *consistent* instead of that no collision occurs.
    counts: dict[int, int] = {}
    for e in entries:
        counts[e.port] = counts.get(e.port, 0) + 1
    assert all(BASE <= e.port < BASE + SPAN for e in entries)
    assert all(bool(e.collides_with) == (counts[e.port] > 1) for e in entries)


def test_dev_script_wrapper_scenario(repo: Path, git: GitRunner, tmp_path: Path) -> None:
    """A Makefile/justfile-like recipe: eval env, then use $PORT and $PORT_API."""
    if SH is None:
        pytest.skip("needs a POSIX shell")
    wt = add_wt(git, repo, tmp_path, "recipe")
    recipe = (
        f'eval "$(worktreeport env --export -n api --base {BASE} --span {SPAN})"; '
        'echo "web=$PORT api=$PORT_API"'
    )
    out = subprocess.run(
        [SH, "-c", recipe], cwd=wt, env=cli_env(), capture_output=True, text=True, check=True
    ).stdout.strip()
    web = get_worktree_port(BASE, span=SPAN, path=wt)
    api = get_worktree_port(BASE, span=SPAN, path=wt, name="api")
    assert out == f"web={web} api={api}"
    assert web != api
