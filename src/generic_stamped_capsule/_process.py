"""Run the host's tools: git, git-annex, DataLad, duct and Apptainer."""

import collections.abc
import logging
import os
import pathlib
import shutil
import stat
import subprocess
import sys

__all__ = [
    "CommandError",
    "remove_paths",
    "remove_tree",
    "run",
    "tool_environment",
]

_log = logging.getLogger(__name__)


class CommandError(RuntimeError):
    """Signal a command that exited with a non-zero code."""


def tool_environment() -> dict[str, str]:
    """
    Build the environment that the host's tools run in.

    A run record names ``generic-stamped-capsule`` rather than the path of an interpreter, so that
    it reads the same on every machine. The directory of this interpreter's scripts is therefore
    put first on ``PATH``, where DataLad, git-annex and duct were installed with it.

    Returns
    -------
    dict[str, str]
        This process's environment, with that directory first on ``PATH``.

    """
    environment = dict(os.environ)
    scripts = str(pathlib.Path(sys.executable).parent)
    paths = environment.get("PATH", "").split(os.pathsep)
    if scripts not in paths:
        environment["PATH"] = os.pathsep.join([scripts, *filter(None, paths)])
    return environment


def run(
    *,
    command: list[str],
    cwd: pathlib.Path,
    check: bool = True,
    stdin: str | None = None,
) -> subprocess.CompletedProcess:
    """
    Run a command and capture its output.

    Parameters
    ----------
    command : list[str]
        The command and its arguments.
    cwd : pathlib.Path
        The directory to run it in.
    check : bool, default=True
        Whether to raise when the command fails.
    stdin : str or None, default=None
        What the command reads on its standard input, if anything.

    Returns
    -------
    subprocess.CompletedProcess
        The finished command, with its output as text.

    Raises
    ------
    CommandError
        If ``check`` is set and the command exits with a non-zero code.

    """
    _log.debug("Running %s in %s", command, cwd)
    result = subprocess.run(
        command,
        cwd=cwd,
        capture_output=True,
        text=True,
        check=False,
        input=stdin,
        env=tool_environment(),
    )
    if check and result.returncode != 0:
        message = (
            f"Command {command} failed in {cwd} with exit code {result.returncode}.\n"
            f"stdout:\n{result.stdout}\nstderr:\n{result.stderr}"
        )
        raise CommandError(message)
    return result


def remove_tree(directory: pathlib.Path, /) -> None:
    """
    Remove a directory and all it holds, if it exists.

    Parameters
    ----------
    directory : pathlib.Path
        The directory.

    """
    if directory.is_symlink() or directory.is_file():
        directory.unlink()
        return
    if not directory.exists():
        return
    # git-annex leaves the directories of content it holds read-only.
    for parent, _, _ in os.walk(directory):
        os.chmod(parent, stat.S_IRWXU)  # noqa: PTH101
    shutil.rmtree(directory)


def remove_paths(*, root: pathlib.Path, paths: collections.abc.Iterable[str]) -> None:
    """
    Remove paths under a directory, and the directories that held nothing else.

    Parameters
    ----------
    root : pathlib.Path
        The directory, which is never removed.
    paths : iterable of str
        The paths, relative to it: files or directories.

    """
    for path in paths:
        remove_tree(root / path)
        directory = (root / path).parent
        while directory != root and root in directory.parents and directory.is_dir() and not any(directory.iterdir()):
            directory.rmdir()
            directory = directory.parent
