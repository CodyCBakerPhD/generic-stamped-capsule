"""Run git and git-annex for committing and publishing a capsule."""

import collections.abc
import functools
import logging
import pathlib
import time

from ._process import CommandError, run

__all__ = [
    "checkout_branch",
    "commit",
    "current_branch",
    "ensure_annex",
    "head_commit",
    "push",
    "push_annex",
    "repository_root",
]

_log = logging.getLogger(__name__)

_ANNEX_BRANCH = "git-annex"


def repository_root(path: pathlib.Path, /) -> pathlib.Path:
    """
    Find the root of the git repository that contains a path.

    Parameters
    ----------
    path : pathlib.Path
        A directory inside the repository.

    Returns
    -------
    pathlib.Path
        The repository's top-level directory.

    """
    return pathlib.Path(run(command=["git", "rev-parse", "--show-toplevel"], cwd=path).stdout.strip())


def head_commit(root: pathlib.Path, /) -> str | None:
    """
    Read the commit that a repository's HEAD is at.

    Parameters
    ----------
    root : pathlib.Path
        The root of the repository.

    Returns
    -------
    str or None
        The commit, or ``None`` when the branch has none yet.

    """
    result = run(command=["git", "rev-parse", "--verify", "--quiet", "HEAD"], cwd=root, check=False)
    return result.stdout.strip() or None


def current_branch(root: pathlib.Path, /) -> str | None:
    """
    Read the branch that a repository's HEAD is on.

    Parameters
    ----------
    root : pathlib.Path
        The root of the repository.

    Returns
    -------
    str or None
        The branch, or ``None`` when HEAD is detached.

    """
    result = run(command=["git", "symbolic-ref", "--quiet", "--short", "HEAD"], cwd=root, check=False)
    return result.stdout.strip() or None


def checkout_branch(*, path: pathlib.Path, branch: str, remote: str | None = None) -> bool:
    """
    Check a branch of a repository out at a path, as a worktree of the clone that contains the path.

    This is how a repository holds a capsule beside others: each on a branch of its own, which is
    never merged. The branch is taken from the clone, or fetched from the remote. One that exists
    in neither is started without any history.

    Parameters
    ----------
    path : pathlib.Path
        Where to check the branch out, inside a clone of the repository.
    branch : str
        The branch.
    remote : str or None, default=None
        The remote to fetch the branch from, when the clone does not have it.

    Returns
    -------
    bool
        Whether a worktree was added, which it is not when the path already is one.

    Raises
    ------
    CommandError
        If the path is not inside a clone of a repository.

    """
    if (path / ".git").exists():
        return False
    parent = next(ancestor for ancestor in path.resolve().parents if ancestor.is_dir())
    inside = run(command=["git", "rev-parse", "--show-toplevel"], cwd=parent, check=False)
    if inside.returncode != 0:
        message = f"{path} is not inside a clone of a repository, so it cannot hold the branch {branch}."
        raise CommandError(message)
    clone = pathlib.Path(inside.stdout.strip())
    reference = f"refs/heads/{branch}"
    has_branch = run(command=["git", "rev-parse", "--verify", "--quiet", reference], cwd=clone, check=False)
    if has_branch.returncode != 0 and remote is not None:
        listed = run(command=["git", "ls-remote", "--heads", remote, reference], cwd=clone, check=False)
        if listed.returncode == 0 and listed.stdout.strip():
            run(command=["git", "fetch", "--quiet", "--no-tags", remote, f"+{reference}:{reference}"], cwd=clone)
            has_branch = run(command=["git", "rev-parse", "--verify", "--quiet", reference], cwd=clone, check=False)
    if has_branch.returncode == 0:
        run(command=["git", "worktree", "add", "--quiet", str(path), branch], cwd=clone)
    else:
        run(command=["git", "worktree", "add", "--quiet", "--orphan", "-b", branch, str(path)], cwd=clone)
    return True


def _fetch_annex(*, root: pathlib.Path, remote: str, check: bool = True) -> None:
    run(
        command=[
            "git",
            "fetch",
            "--quiet",
            remote,
            f"+refs/heads/{_ANNEX_BRANCH}:refs/remotes/{remote}/{_ANNEX_BRANCH}",
        ],
        cwd=root,
        check=check,
    )


def ensure_annex(
    *,
    root: pathlib.Path,
    remote: str | None = None,
    private: bool = True,
    description: str = "ephemeral job runner",
) -> None:
    """
    Initialize git-annex in a clone, unless it is already initialized.

    A job's clone is ephemeral. With ``annex.private``, nothing about the clone is written to the
    git-annex branch, so its UUID never appears as a location of any content. The branch then
    holds only what is recorded about content itself, such as the URLs it downloads from.

    Parameters
    ----------
    root : pathlib.Path
        The root of the clone.
    remote : str or None, default=None
        A remote whose git-annex branch to fetch first, if it has one.
    private : bool, default=True
        Whether to keep the clone out of the git-annex branch.
    description : str, default="ephemeral job runner"
        The description of this git-annex repository.

    """
    if run(command=["git", "config", "--get", "annex.uuid"], cwd=root, check=False).returncode == 0:
        return
    if remote is not None and run(command=["git", "remote", "get-url", remote], cwd=root, check=False).returncode == 0:
        _fetch_annex(root=root, remote=remote, check=False)
    if private:
        run(command=["git", "config", "annex.private", "true"], cwd=root)
    run(command=["git", "annex", "init", description], cwd=root)


def commit(*, root: pathlib.Path, paths: list[str], message: str) -> bool:
    """
    Commit paths, and anything already staged, on a repository's branch.

    Parameters
    ----------
    root : pathlib.Path
        The root of the repository.
    paths : list[str]
        The paths to commit, relative to the root. A path that neither exists nor is tracked is
        skipped.
    message : str
        The commit message.

    Returns
    -------
    bool
        Whether a commit was made.

    """
    known = [
        path
        for path in paths
        if (root / path).exists()
        or run(command=["git", "ls-files", "--error-unmatch", "--", path], cwd=root, check=False).returncode == 0
    ]
    if known:
        run(command=["git", "add", "--all", "--", *known], cwd=root)
    if run(command=["git", "diff", "--cached", "--quiet"], cwd=root, check=False).returncode == 0:
        return False
    run(command=["git", "commit", "--quiet", "-m", message], cwd=root)
    return True


def _push(
    *,
    root: pathlib.Path,
    remote: str,
    refspec: str,
    attempts: int,
    integrate: collections.abc.Callable[[], None] | None = None,
) -> None:
    for attempt in range(1, attempts + 1):
        result = run(command=["git", "push", remote, refspec], cwd=root, check=False)
        if result.returncode == 0:
            return
        _log.warning("Push attempt %d failed:\n%s", attempt, result.stderr)
        if attempt == attempts:
            message = f"Could not push {refspec} to {remote} after {attempts} attempts:\n{result.stderr}"
            raise CommandError(message)
        time.sleep(2**attempt)
        if integrate is not None:
            integrate()


def push(*, root: pathlib.Path, remote: str, attempts: int = 4) -> str:
    """
    Push the branch that HEAD is on.

    A capsule's branch is written by one job at a time, so a rejected push is only tried again,
    never rebased.

    Parameters
    ----------
    root : pathlib.Path
        The root of the repository.
    remote : str
        The remote to push to.
    attempts : int, default=4
        How many times to try.

    Returns
    -------
    str
        The branch pushed.

    Raises
    ------
    CommandError
        If HEAD is detached, or every attempt fails.

    """
    branch = current_branch(root)
    if branch is None:
        message = f"HEAD of {root} is detached, so there is no branch to push."
        raise CommandError(message)
    _push(root=root, remote=remote, refspec=f"HEAD:refs/heads/{branch}", attempts=attempts)
    return branch


def _merge_annex(*, root: pathlib.Path, remote: str) -> None:
    _fetch_annex(root=root, remote=remote)
    run(command=["git", "annex", "merge"], cwd=root)


def push_annex(*, root: pathlib.Path, remote: str, attempts: int = 4) -> bool:
    """
    Push the git-annex branch once it records anything, merging what others pushed to it.

    Parameters
    ----------
    root : pathlib.Path
        The root of the repository.
    remote : str
        The remote to push to.
    attempts : int, default=4
        How many times to try.

    Returns
    -------
    bool
        Whether the branch was pushed.

    """
    records = run(command=["git", "ls-tree", "--name-only", f"refs/heads/{_ANNEX_BRANCH}"], cwd=root, check=False)
    if records.returncode != 0 or not records.stdout.strip():
        return False
    _push(
        root=root,
        remote=remote,
        refspec=f"refs/heads/{_ANNEX_BRANCH}:refs/heads/{_ANNEX_BRANCH}",
        attempts=attempts,
        integrate=functools.partial(_merge_annex, root=root, remote=remote),
    )
    return True
