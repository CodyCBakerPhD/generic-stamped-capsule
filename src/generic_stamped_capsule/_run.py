r"""
Run a capsule's operation: a command in its image, over its sources, as a recorded run.

This is the second of a capsule's two operations::

    duct --output-prefix logs/duct_ --fail-time 0 \\
        datalad containers-run --container-name NAME --explicit --assume-ready inputs \\
            --input sourcedata/SOURCE ... --output derivatives \\
            "COMMAND"

``--assume-ready inputs`` is what keeps a source remote: without it, DataLad would download every
input before the command starts. The image is still fetched, since DataLad treats it apart from
the inputs. The image's call format then runs the command through the streaming launcher (see
``_stream``), which serves the content of the sources as the command reads it.

``datalad rerun --assume-ready inputs`` therefore runs the same command again, streamed again.

A failed run must not leave a partial output behind, since any file under the capsule's
``derivatives/`` marks it successful. Its logs are kept either way, which marks it failed.
"""

import contextlib
import dataclasses
import datetime
import logging
import os
import pathlib
import shlex
import signal
import subprocess
import sys
import threading
import time
import types

from ._capsule import LOGS, Capsule
from ._memory import GIB, MemoryUsage, memory_cap
from ._process import remove_tree, run, tool_environment
from ._stream import FUSE_LOG_VARIABLE

__all__ = [
    "TIMEOUT_EXIT_CODE",
    "RunResult",
    "format_command",
    "run_operation",
]

_log = logging.getLogger(__name__)

TIMEOUT_EXIT_CODE = 124
_STOP_GRACE_SECONDS = 60
_DUCT_PREFIX = f"{LOGS}/duct_"
_RUN_LOG = f"{LOGS}/run.log"
_FUSE_LOG = f"{LOGS}/fuse.log"
_FAILED_RUN_RECORD = f"{LOGS}/failed_run_record.txt"


@dataclasses.dataclass(frozen=True)
class RunResult:
    """
    Report how a run of the operation went.

    Attributes
    ----------
    exit_code : int
        The exit code of the run, which is 124 when it was stopped.
    stopped : bool
        Whether the run was stopped, by its time limit or by a signal.
    started_at : datetime.datetime
        When the run started.
    finished_at : datetime.datetime
        When the run finished.
    memory : MemoryUsage or None
        What the run used of the memory it was capped at, when it was capped.

    """

    exit_code: int
    stopped: bool
    started_at: datetime.datetime
    finished_at: datetime.datetime
    memory: MemoryUsage | None = None


class _StopRequestedError(Exception):
    pass


def format_command(command: str | list[str], /) -> str:
    """
    Write an operation's command as ``datalad containers-run`` takes it.

    Parameters
    ----------
    command : str or list[str]
        A shell script for the image's ``sh`` to run, so that pipes, redirections and exit codes
        are handled inside the image, or a command and its arguments to run without a shell.

    Returns
    -------
    str
        The command, quoted for the host's shell, with its braces kept from ``datalad run``, which
        would otherwise read them as its own placeholders.

    """
    words = ["sh", "-c", command] if isinstance(command, str) else command
    return shlex.join(words).replace("{", "{{").replace("}", "}}")


def _children(process_id: int, /) -> list[int]:
    children = pathlib.Path(f"/proc/{process_id}/task/{process_id}/children")
    try:
        return [int(child) for child in children.read_text().split()]
    except (OSError, ValueError):
        return []


def _stop(process: subprocess.Popen, /) -> None:
    # duct starts the run in a session of its own. Signalling that group, and not duct, stops the
    # run's processes and lets duct write its records.
    groups = _children(process.pid)
    for group in groups:
        with contextlib.suppress(ProcessLookupError, PermissionError):
            os.killpg(group, signal.SIGTERM)
    try:
        process.wait(timeout=_STOP_GRACE_SECONDS)
    except subprocess.TimeoutExpired:
        for group in groups:
            with contextlib.suppress(ProcessLookupError, PermissionError):
                os.killpg(group, signal.SIGKILL)
        try:
            process.wait(timeout=10)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()


def _discard_outputs(*, capsule: Capsule, outputs: list[str]) -> None:
    for output in outputs:
        remove_tree(capsule.path / output)
        # Results of an earlier run that the branch still tracks are no longer the capsule's.
        run(
            command=["git", "rm", "-r", "--cached", "--quiet", "--ignore-unmatch", "--", output],
            cwd=capsule.path,
            check=False,
        )


def _duct_command(
    *,
    container_name: str,
    command: str | list[str],
    inputs: list[str],
    outputs: list[str],
    message: str,
) -> list[str]:
    return [
        "duct",
        "--output-prefix",
        _DUCT_PREFIX,
        "--fail-time",
        "0",
        "--clobber",
        "--message",
        message,
        "datalad",
        "containers-run",
        "--container-name",
        container_name,
        "--explicit",
        "--assume-ready",
        "inputs",
        "--message",
        message,
        *(argument for path in inputs for argument in ("--input", path)),
        *(argument for path in outputs for argument in ("--output", path)),
        format_command(command),
    ]


def _wait_or_stop(*, process: subprocess.Popen, time_limit_minutes: float) -> tuple[int, bool]:
    def _stop_requested(_signal_number: int, _frame: types.FrameType | None) -> None:
        """Turn a signal into an exception, which interrupts the wait below."""
        raise _StopRequestedError

    previous = {number: signal.signal(number, _stop_requested) for number in (signal.SIGTERM, signal.SIGINT)}
    try:
        return process.wait(timeout=time_limit_minutes * 60 if time_limit_minutes > 0 else None), False
    except (subprocess.TimeoutExpired, _StopRequestedError) as reason:
        for number in previous:
            signal.signal(number, signal.SIG_IGN)
        why = "its time limit was reached" if isinstance(reason, subprocess.TimeoutExpired) else "it was cancelled"
        _log.warning("Stopping the run, since %s.", why)
        _stop(process)
        return TIMEOUT_EXIT_CODE, True
    finally:
        for number, handler in previous.items():
            signal.signal(number, handler)


def _keep_failed_run_record(*, capsule: Capsule, started: float) -> None:
    # On failure, DataLad leaves the run record it would have committed in COMMIT_EDITMSG (in the
    # git directory, which for a worktree is not .git/).
    git_directory = run(command=["git", "rev-parse", "--absolute-git-dir"], cwd=capsule.path).stdout.strip()
    commit_message = pathlib.Path(git_directory) / "COMMIT_EDITMSG"
    if commit_message.is_file() and commit_message.stat().st_mtime >= started:
        (capsule.path / _FAILED_RUN_RECORD).write_text(commit_message.read_text())


def run_operation(
    *,
    capsule: Capsule,
    container_name: str,
    command: str | list[str],
    inputs: list[str],
    outputs: list[str],
    message: str,
    time_limit_minutes: float = 0,
    memory_limit_bytes: int | None = None,
) -> RunResult:
    """
    Run a command in a registered image, over streamed inputs, and record it.

    The capsule's ``logs/`` receives duct's records (``duct_info.json``, ``duct_usage.jsonl``,
    ``duct_stdout``, ``duct_stderr``), everything the run printed (``run.log``), and what the
    datalad-fuse mount logged (``fuse.log``), such as a URL that could not be read. The outputs
    are committed by ``datalad containers-run`` only when the command exits with 0. Otherwise they
    are removed, and the run record that would have been committed is kept in
    ``logs/failed_run_record.txt``.

    Parameters
    ----------
    capsule : Capsule
        The capsule, which holds the image (see ``ensure_container``).
    container_name : str
        What the capsule registers the image as.
    command : str or list[str]
        The operation (see ``format_command``).
    inputs : list[str]
        What the command reads, relative to the capsule: sources, and files under ``code/``.
    outputs : list[str]
        The directories that the command writes into, relative to the capsule. Each is emptied
        before the run, and the launcher makes it again, so the command finds it there.
    message : str
        What the run is, for its commit and for duct's record.
    time_limit_minutes : float, default=0
        Stop the run after this many minutes (0 for no limit).
    memory_limit_bytes : int or None, default=None
        Cap the memory of the run at this much, without swap, in a cgroup (see ``memory_cap``). A
        run that needs more is stopped by the kernel and ends as a failed run, with its logs,
        rather than taking the machine down with it, which would leave the capsule stalled.

    Returns
    -------
    RunResult
        How the run went.

    """
    for output in outputs:
        remove_tree(capsule.path / output)
    (capsule.path / LOGS).mkdir(exist_ok=True)

    started_at = datetime.datetime.now(tz=datetime.UTC)
    started = time.time()
    duct_command = _duct_command(
        container_name=container_name,
        command=command,
        inputs=inputs,
        outputs=outputs,
        message=message,
    )
    with contextlib.ExitStack() as stack:
        cap = stack.enter_context(memory_cap(memory_limit_bytes)) if memory_limit_bytes else None
        log_file = stack.enter_context((capsule.path / _RUN_LOG).open("w"))
        process = subprocess.Popen(
            cap.command(duct_command) if cap else duct_command,
            cwd=capsule.path,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            bufsize=1,
            env={**tool_environment(), FUSE_LOG_VARIABLE: str(capsule.path / _FUSE_LOG)},
        )

        def relay_output() -> None:
            for line in process.stdout or ():
                sys.stdout.write(line)
                sys.stdout.flush()
                log_file.write(line)

        relay = threading.Thread(target=relay_output, daemon=True)
        relay.start()
        exit_code, stopped = _wait_or_stop(process=process, time_limit_minutes=time_limit_minutes)
        relay.join(timeout=30)
        if stopped:
            log_file.write("=== The run was stopped (time limit reached or cancelled) ===\n")
        memory = cap.usage() if cap else None
        if memory and memory["oom_kills"] and memory_limit_bytes:
            log_file.write(
                f"=== The run needed more than the {memory_limit_bytes / GIB:.1f} GiB of memory it may hold, "
                f"so the kernel stopped {memory['oom_kills']} of its processes ===\n",
            )
    finished_at = datetime.datetime.now(tz=datetime.UTC)

    if exit_code != 0:
        _discard_outputs(capsule=capsule, outputs=outputs)
        _keep_failed_run_record(capsule=capsule, started=started)
    return RunResult(
        exit_code=exit_code,
        stopped=stopped,
        started_at=started_at,
        finished_at=finished_at,
        memory=memory,
    )
