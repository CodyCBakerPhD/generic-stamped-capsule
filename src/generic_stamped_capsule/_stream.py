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

With ``--annex`` and no ``--path``, nothing is mounted. The command then reads the annexed files
itself, with git-annex and datalad-fuse's adapter in its image, as ``dandi validate
--missing-file-content=stream`` does. The launcher gives it the capsule's git directory and a git
configuration of its own for that.

The rest of the capsule is bound as it is, writable, which is where the command writes its results.
``datalad run`` fills ``{outputs}`` with what the run declares it writes. The launcher makes each
directory, and the directory of each file (an output whose name has a suffix), before the command
starts.

Apptainer binds the host's home directory, so the image's Python would also import what the host's
user installed there. The launcher keeps it from doing so (``PYTHONNOUSERSITE``).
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
from ._process import run, tool_environment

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
# Apptainer passes what is named this way into the container, whatever --cleanenv removes.
_APPTAINER_ENVIRONMENT_PREFIX = "APPTAINERENV_"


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


def _annex_access(root: pathlib.Path, /) -> tuple[list[str], dict[str, str]]:
    # A capsule on a branch is a worktree, whose git directory is in the clone it is a worktree of.
    common = pathlib.Path(
        run(command=["git", "rev-parse", "--path-format=absolute", "--git-common-dir"], cwd=root).stdout.strip(),
    )
    binds = [] if root in common.parents else ["--bind", f"{common}:{common}"]
    # Apptainer binds the host's home directory, and with it the host's git configuration (signing
    # programs, hooks, ...), which the image cannot use. git gets a configuration of its own
    # there: the host's identity, and nothing else of the host's.
    settings = {}
    for name in ("user.name", "user.email"):
        value = run(command=["git", "config", "--get", name], cwd=root, check=False).stdout.strip()
        if value:
            settings[name] = value
    # git-annex would ask the capsule's git remotes whether they hold an annex. They hold none:
    # the content is at its URLs.
    for remote in run(command=["git", "remote"], cwd=root).stdout.split():
        settings[f"remote.{remote}.annex-ignore"] = "true"
    environment = {"GIT_CONFIG_GLOBAL": "/dev/null", "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_COUNT": str(len(settings))}
    for index, (name, value) in enumerate(settings.items()):
        environment |= {f"GIT_CONFIG_KEY_{index}": name, f"GIT_CONFIG_VALUE_{index}": value}
    return binds, {f"{_APPTAINER_ENVIRONMENT_PREFIX}{name}": value for name, value in environment.items()}


def _run_relaying_signals(*, command: list[str], environment: dict[str, str]) -> int:
    process = subprocess.Popen(command, env={**os.environ, **environment})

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
    annex: bool = False,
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
        What the command writes, relative to the working directory: directories, which are made
        if they do not exist, or files, whose names have a suffix, whose directories are.
    annex : bool, default=False
        Whether the command reads annexed files itself, with git-annex and datalad-fuse's adapter
        in the image. It is then given the capsule's git directory, also when the capsule is a
        worktree, and a git configuration of its own: the host's identity, and the capsule's git
        remotes marked as holding no annex.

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
        output_path = (working_directory / output).resolve()
        if root not in output_path.parents:
            message = f"The output {output} is not inside the capsule {root}."
            raise StreamError(message)
        directory = output_path.parent if output_path.suffix else output_path
        directory.mkdir(parents=True, exist_ok=True)
    streamed = [path for path in paths if (root / path).is_dir()]
    machine_options = shlex.split(os.environ.get(APPTAINER_OPTIONS_VARIABLE, ""))
    binds = ["--bind", f"{root}:{root}"]
    environment = {f"{_APPTAINER_ENVIRONMENT_PREFIX}PYTHONNOUSERSITE": "1"}
    if annex:
        annex_binds, annex_environment = _annex_access(root)
        binds += annex_binds
        environment |= annex_environment

    with contextlib.ExitStack() as stack:
        if streamed:
            mount_point = stack.enter_context(_mounted(root))
            for path in streamed:
                binds += ["--bind", f"{mount_point / path}:{root / path}:ro"]
        elif paths:
            _log.info("None of %s exists in %s, so nothing is mounted.", paths, root)
        return _run_relaying_signals(
            command=[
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
            environment=environment,
        )
