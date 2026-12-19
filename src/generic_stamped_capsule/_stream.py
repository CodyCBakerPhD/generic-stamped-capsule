"""
Run a command in an image, over files whose content is streamed on demand through datalad-fuse.

This is what a capsule's image is registered to be called through, so it is what the run record of
its second operation runs::

    generic-stamped-capsule stream --image code/envs/NAME/image --path=sourcedata --outputs {outputs} -- COMMAND...

A source's files are annexed links without content. The launcher mounts the capsule with
``datalad fusefs``, in which each of them is a regular file whose content is fetched from its URL
as it is read, and binds that view of each streamed path over the path itself, read-only, inside
the container. The command therefore finds the capsule where it is on the host, with the same
relative paths, and reads a source like any directory of files. Nothing is downloaded into the
capsule, and the image needs neither git-annex nor DataLad.

The rest of the capsule is bound as it is, writable, which is where the command writes its results.
``datalad run`` fills ``{outputs}`` with the directories that the run declares, which the launcher
makes before the command starts.
"""

import collections.abc
import contextlib
import logging
import os
import pathlib
import shlex
import shutil
import signal
import subprocess
import sys
import tempfile
import time
import types

from ._git import repository_root
from ._process import tool_environment

__all__ = [
    "APPTAINER_OPTIONS_VARIABLE",
    "FUSE_LOG_VARIABLE",
    "StreamError",
    "stream",
]

_log = logging.getLogger(__name__)

# Options for `apptainer exec` that belong to a machine rather than to an operation (e.g. `--userns`
# where Apptainer cannot use its setuid starter). They are not part of any run record.
APPTAINER_OPTIONS_VARIABLE = "GENERIC_STAMPED_CAPSULE_APPTAINER_OPTIONS"
# Where the mount writes what it logs, such as a URL that could not be read. A run of the framework
# sets it to the capsule's logs. Without it, as in a bare `datalad rerun`, the mount logs to
# standard error.
FUSE_LOG_VARIABLE = "GENERIC_STAMPED_CAPSULE_FUSE_LOG"
_MOUNT_TIMEOUT_SECONDS = 120
_UNMOUNT_TIMEOUT_SECONDS = 30
_UNMOUNT_TOOLS = ("fusermount3", "fusermount")


class StreamError(RuntimeError):
    """Signal a capsule that could not be mounted for streaming."""


def _unmount(*, mount_point: pathlib.Path, daemon: subprocess.Popen) -> None:
    tools = [tool for tool in _UNMOUNT_TOOLS if shutil.which(tool)]
    # A lazy unmount detaches a mount that something still holds open.
    for arguments in (["-u"], ["-u", "-z"]):
        if not os.path.ismount(mount_point):
            break
        for tool in tools:
            if subprocess.run([tool, *arguments, str(mount_point)], check=False, capture_output=True).returncode == 0:
                break
    try:
        daemon.wait(timeout=_UNMOUNT_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        daemon.terminate()
        try:
            daemon.wait(timeout=_UNMOUNT_TIMEOUT_SECONDS)
        except subprocess.TimeoutExpired:
            daemon.kill()
            daemon.wait()
    with contextlib.suppress(OSError):
        mount_point.rmdir()


@contextlib.contextmanager
def _mounted(root: pathlib.Path, /) -> collections.abc.Iterator[pathlib.Path]:
    if shutil.which("datalad", path=tool_environment()["PATH"]) is None:
        message = "DataLad is not installed, so the capsule cannot be mounted."
        raise StreamError(message)
    # Outside the capsule: a mount point inside it would show up in the mount itself.
    mount_point = pathlib.Path(tempfile.mkdtemp(prefix="generic-stamped-capsule-"))
    log_path = os.environ.get(FUSE_LOG_VARIABLE)
    with contextlib.ExitStack() as stack:
        # What the mount reports does not belong among what the command prints.
        log = stack.enter_context(pathlib.Path(log_path).open("a")) if log_path else None
        daemon = subprocess.Popen(
            ["datalad", "fusefs", "--dataset", str(root), "--foreground", str(mount_point)],
            stdout=log or sys.stderr,
            stderr=log,
            env=tool_environment(),
        )
    try:
        deadline = time.monotonic() + _MOUNT_TIMEOUT_SECONDS
        while not os.path.ismount(mount_point):
            if daemon.poll() is not None:
                message = (
                    f"`datalad fusefs` exited with code {daemon.returncode} before {root} was mounted. "
                    "It needs datalad-fuse, FUSE (e.g. the fuse3 package) and access to /dev/fuse."
                )
                raise StreamError(message)
            if time.monotonic() > deadline:
                message = f"{root} was not mounted within {_MOUNT_TIMEOUT_SECONDS} seconds."
                raise StreamError(message)
            time.sleep(0.1)
        yield mount_point
    finally:
        _unmount(mount_point=mount_point, daemon=daemon)


def _run_relaying_signals(command: list[str], /) -> int:
    process = subprocess.Popen(command)

    def _relay(signal_number: int, _frame: types.FrameType | None) -> None:
        """Pass a signal on to the command, so that it ends before its mount does."""
        with contextlib.suppress(ProcessLookupError):
            process.send_signal(signal_number)

    previous = {number: signal.signal(number, _relay) for number in (signal.SIGTERM, signal.SIGINT)}
    try:
        exit_code = process.wait()
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)
    # A process that a signal ended is reported as a shell would.
    return exit_code if exit_code >= 0 else 128 - exit_code


def stream(
    *,
    image: pathlib.Path,
    paths: list[str],
    options: list[str],
    command: list[str],
    outputs: list[str] | None = None,
) -> int:
    """
    Run a command in an image, with the content of the streamed paths fetched as it is read.

    Parameters
    ----------
    image : pathlib.Path
        The SIF image to run the command in.
    paths : list[str]
        The paths of the capsule to stream, relative to its root. One that does not exist is
        left alone.
    options : list[str]
        The options to give ``apptainer exec``, before those of ``APPTAINER_OPTIONS_VARIABLE``.
    command : list[str]
        The command and its arguments, as the image is to run them.
    outputs : list[str] or None, default=None
        The directories that the command writes into, relative to the working directory, which
        are made if they do not exist.

    Returns
    -------
    int
        The command's exit code.

    Raises
    ------
    StreamError
        If the capsule cannot be mounted, its path cannot be bound, or an output is outside it.

    """
    working_directory = pathlib.Path.cwd().resolve()
    root = repository_root(working_directory)
    if any(character in str(root) for character in ":,"):
        message = f"Apptainer cannot bind {root}, whose path holds a colon or a comma."
        raise StreamError(message)
    for output in outputs or []:
        directory = (working_directory / output).resolve()
        if root not in directory.parents:
            message = f"The output {output} is not inside the capsule {root}."
            raise StreamError(message)
        directory.mkdir(parents=True, exist_ok=True)
    streamed = [path for path in paths if (root / path).is_dir()]
    machine_options = shlex.split(os.environ.get(APPTAINER_OPTIONS_VARIABLE, ""))
    binds = ["--bind", f"{root}:{root}"]

    with contextlib.ExitStack() as stack:
        if streamed:
            mount_point = stack.enter_context(_mounted(root))
            for path in streamed:
                binds += ["--bind", f"{mount_point / path}:{root / path}:ro"]
        else:
            _log.info("None of %s exists in %s, so nothing is streamed.", paths, root)
        return _run_relaying_signals(
            [
                "apptainer",
                "exec",
                *options,
                *machine_options,
                *binds,
                "--pwd",
                str(working_directory),
                str(image),
                *command,
            ],
        )
