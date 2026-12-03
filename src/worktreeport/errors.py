"""Exception types raised by :mod:`worktreeport`."""

from __future__ import annotations


class WorktreeportError(Exception):
    """Base class for every error raised by this package (except ``ValueError``
    for invalid arguments, which is raised as a plain :class:`ValueError`)."""


class NotAGitRepoError(WorktreeportError):
    """The path is not inside a git repository and ``require_git=True`` was given."""


class NoFreePortError(WorktreeportError):
    """:func:`worktreeport.find_free_port` exhausted the whole port span."""
