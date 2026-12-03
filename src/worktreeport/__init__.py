"""worktreeport - a stable, collision-resistant dev-server port per git worktree.

>>> from worktreeport import get_worktree_port
>>> port = get_worktree_port(8000)        # same worktree -> same port, always
>>> 8000 <= port < 9000
True
"""

from __future__ import annotations

from ._core import (
    PortInfo,
    WorktreeCollisionWarning,
    WorktreeEntry,
    WorktreeStatus,
    clear_cache,
    find_free_port,
    get_worktree_port,
    get_worktree_ports,
    list_worktree_ports,
    worktree_port_info,
    worktree_status,
)
from ._listeners import Listener, find_listeners
from ._ports import UNSAFE_PORTS, collision_probability, is_unsafe_port
from ._probe import is_port_busy, is_port_free
from ._stop import StoppedProcess, stop_all_worktree_ports, stop_worktree_port
from .errors import NoFreePortError, NotAGitRepoError, WorktreeportError

__version__ = "0.1.0"

__all__ = [
    "UNSAFE_PORTS",
    "Listener",
    "NoFreePortError",
    "NotAGitRepoError",
    "PortInfo",
    "StoppedProcess",
    "WorktreeCollisionWarning",
    "WorktreeEntry",
    "WorktreeStatus",
    "WorktreeportError",
    "__version__",
    "clear_cache",
    "collision_probability",
    "find_free_port",
    "find_listeners",
    "get_worktree_port",
    "get_worktree_ports",
    "is_port_busy",
    "is_port_free",
    "is_unsafe_port",
    "list_worktree_ports",
    "stop_all_worktree_ports",
    "stop_worktree_port",
    "worktree_port_info",
    "worktree_status",
]
