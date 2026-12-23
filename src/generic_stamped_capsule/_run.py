r"""
Run a capsule's operation: its steps, each a command in its image over its sources, as recorded runs.

This is the second of a capsule's two operations. Each step is a run of its own::

    duct --output-prefix logs/STEP/duct_ --fail-time 0 \\
        datalad containers-run --container-name NAME --explicit --assume-ready inputs \\
            --input sourcedata/SOURCE ... --output derivatives \\
            "COMMAND"

``--assume-ready inputs`` is what keeps a source remote: without it, DataLad would download every
input before the command starts. The image is still fetched, since DataLad treats it apart from
the inputs. The image's call format then runs the command through the streaming launcher (see
``_stream``), which serves the content of the sources as the command reads it.

``datalad rerun --assume-ready inputs`` therefore runs the same commands again, streamed again.

A step that exits with another code than 0, which it names as one that means it completed, is
committed from the run record that DataLad leaves for it, which keeps the exit code. ``datalad
rerun`` then expects that code again. Once every step completed, the files to gzip are, in a run
of their own (``generic-stamped-capsule gzip``), on the host.

A failed run must not leave a partial output behind, since any file under the capsule's
``derivatives/`` marks it successful. What its steps wrote is removed, but for their logs, which
are kept and mark it failed.
"""

import collections.abc
import contextlib
import dataclasses
import datetime
import json
import logging
import os
import pathlib
import re
import shlex
import signal
import subprocess
import sys
import tempfile
import threading
import time
import types
import typing

from ._capsule import LOGS, Capsule
from ._compress import GZIP_SUFFIX
from ._memory import GIB, MemoryUsage, memory_cap
from ._process import remove_tree, run, tool_environment
from ._spec import SINGLE_STEP_NAME, Step
from ._stream import FUSE_LOG_VARIABLE

__all__ = [
    "TIMEOUT_EXIT_CODE",
    "RunResult",
    "RunUsage",
    "StepResult",
    "format_command",
    "run_operation",
    "run_steps",
    "run_usage",
]

_log = logging.getLogger(__name__)

TIMEOUT_EXIT_CODE = 124
_STOP_GRACE_SECONDS = 60
_RUN_LOG = f"{LOGS}/run.log"
_FUSE_LOG = f"{LOGS}/fuse.log"
_FAILED_RUN_RECORD = f"{LOGS}/failed_run_record.txt"
# The run record that DataLad writes into a commit message, between these two lines.
_RUN_RECORD_RE = re.compile(
    r"^=== Do not change lines below ===\n(.*?)\n\^\^\^ Do not change lines above",
    re.MULTILINE | re.DOTALL,
)


@dataclasses.dataclass(frozen=True)
class StepResult:
    """
    Report how a step went.

    Attributes
    ----------
    name : str
        The step.
    exit_code : int
        The exit code of its command, as its run record keeps it, or of the run when it has none.
        It is 124 when the step was stopped.
    completed : bool
        Whether the step completed: it exited with one of its exit codes, and wrote what it creates.
    stopped : bool
        Whether the step was stopped, by the time limit or by a signal.
    started_at : datetime.datetime
        When the step started.
    finished_at : datetime.datetime
        When the step finished.
    memory : MemoryUsage or None
        What the step used of the memory it was capped at, when it was capped.
    failure : str or None
        Why the step did not complete.

    """

    name: str
    exit_code: int
    completed: bool
    stopped: bool
    started_at: datetime.datetime
    finished_at: datetime.datetime
    memory: MemoryUsage | None = None
    failure: str | None = None


@dataclasses.dataclass(frozen=True)
class RunResult:
    """
    Report how a run of the operation went.

    Attributes
    ----------
    exit_code : int
        0 when every step completed, or else the exit code of the step that did not (or 1), which
        is 124 when it was stopped.
    stopped : bool
        Whether the run was stopped, by its time limit or by a signal.
    started_at : datetime.datetime
        When the run started.
    finished_at : datetime.datetime
        When the run finished.
    memory : MemoryUsage or None
        What the run used of the memory it was capped at, when it was capped: the most that any
        step held at once, and how many processes the kernel stopped over all of them.
    steps : tuple[StepResult, ...]
        How each step went, of those that started.
    failure : str or None
        Why the run failed.

    """

    exit_code: int
    stopped: bool
    started_at: datetime.datetime
    finished_at: datetime.datetime
    memory: MemoryUsage | None = None
    steps: tuple[StepResult, ...] = ()
    failure: str | None = None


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


def _discard_outputs(*, capsule: Capsule, outputs: collections.abc.Iterable[str]) -> None:
    # What a step wrote under logs/ is kept with the run's other logs.
    for output in (output for output in outputs if output.split("/", 1)[0] != LOGS):
        remove_tree(capsule.path / output)
        # Nor are the directories that only held them, which the launcher made for them.
        directory = (capsule.path / output).parent
        while directory != capsule.path and directory.is_dir() and not any(directory.iterdir()):
            directory.rmdir()
            directory = directory.parent
        # Results of an earlier run that the branch still tracks are no longer the capsule's.
        run(
            command=["git", "rm", "-r", "--cached", "--quiet", "--ignore-unmatch", "--", output],
            cwd=capsule.path,
            check=False,
        )


def _duct_command(
    *,
    prefix: str,
    container_name: str,
    command: str | list[str],
    inputs: list[str],
    outputs: list[str],
    message: str,
) -> list[str]:
    return [
        "duct",
        "--output-prefix",
        prefix,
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


def _left_run_record(*, capsule: Capsule, started: float) -> str | None:
    # When its command fails, DataLad leaves the run record it would have committed in
    # COMMIT_EDITMSG (in the git directory, which for a worktree is not .git/).
    git_directory = run(command=["git", "rev-parse", "--absolute-git-dir"], cwd=capsule.path).stdout.strip()
    commit_message = pathlib.Path(git_directory) / "COMMIT_EDITMSG"
    if commit_message.is_file() and commit_message.stat().st_mtime >= started:
        return commit_message.read_text()
    return None


def _recorded_exit_code(record: str, /) -> int | None:
    match = _RUN_RECORD_RE.search(record)
    if match is None:
        return None
    try:
        exit_code = json.loads(match.group(1)).get("exit")
    except json.JSONDecodeError:
        return None
    return exit_code if isinstance(exit_code, int) else None


def _commit_record(*, capsule: Capsule, record: str, outputs: collections.abc.Iterable[str]) -> None:
    # The run record is committed as DataLad would have, had the command exited with 0.
    paths = [
        output
        for output in outputs
        if (capsule.path / output).exists()
        or run(command=["git", "ls-files", "--error-unmatch", "--", output], cwd=capsule.path, check=False).returncode
        == 0
    ]
    with tempfile.TemporaryDirectory(prefix="generic-stamped-capsule-") as directory:
        message_file = pathlib.Path(directory) / "run_record.txt"
        message_file.write_text(record)
        run(command=["datalad", "save", "-d", ".", "--message-file", str(message_file), "--", *paths], cwd=capsule.path)


def _missing(*, capsule: Capsule, paths: collections.abc.Iterable[str]) -> list[str]:
    return [path for path in paths if not (capsule.path / path).exists()]


class _Running(typing.NamedTuple):
    exit_code: int
    stopped: bool
    memory: MemoryUsage | None


def _run_logged(
    *,
    command: list[str],
    capsule: Capsule,
    log_file: typing.TextIO,
    time_limit_minutes: float,
    memory_limit_bytes: int | None,
) -> _Running:
    with contextlib.ExitStack() as stack:
        cap = stack.enter_context(memory_cap(memory_limit_bytes)) if memory_limit_bytes else None
        process = subprocess.Popen(
            cap.command(command) if cap else command,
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
    return _Running(exit_code=exit_code, stopped=stopped, memory=memory)


def _run_step(
    *,
    capsule: Capsule,
    container_name: str,
    step: Step,
    inputs: list[str],
    message: str,
    log_file: typing.TextIO,
    time_limit_minutes: float,
    memory_limit_bytes: int | None,
) -> StepResult:
    (capsule.path / LOGS / step.name).mkdir(parents=True, exist_ok=True)
    log_file.write(f"=== {step.name} ===\n")
    log_file.flush()
    started_at = datetime.datetime.now(tz=datetime.UTC)
    started = time.time()
    running = _run_logged(
        command=_duct_command(
            prefix=f"{LOGS}/{step.name}/duct_",
            container_name=container_name,
            command=step.command,
            inputs=list(dict.fromkeys([*inputs, *step.inputs])),
            outputs=list(step.outputs),
            message=message,
        ),
        capsule=capsule,
        log_file=log_file,
        time_limit_minutes=time_limit_minutes,
        memory_limit_bytes=memory_limit_bytes,
    )
    # DataLad exits with the command's exit code, which the run record it leaves also keeps. It
    # leaves none when the command wrote none of the outputs.
    record = None if running.exit_code == 0 else _left_run_record(capsule=capsule, started=started)
    exit_code = running.exit_code
    if record is not None:
        exit_code = _recorded_exit_code(record) or exit_code
    missing = _missing(capsule=capsule, paths=step.creates)
    failure = None
    if running.stopped:
        failure = f"{step.name} was stopped."
    elif exit_code not in step.exit_codes:
        failure = f"{step.name} exited with {exit_code}, which is not one of {list(step.exit_codes)}."
    elif missing:
        failure = f"{step.name} exited with {exit_code}, but did not write {', '.join(missing)}."
    elif exit_code != 0 and record is None:
        failure = f"{step.name} exited with {exit_code}, and left no run record to commit; see {_RUN_LOG}."
    elif exit_code != 0 and record is not None:
        log_file.write(f"=== {step.name} exited with {exit_code}, which means it completed ===\n")
        _commit_record(capsule=capsule, record=record, outputs=step.outputs)
    if failure is not None:
        log_file.write(f"=== {failure} ===\n")
        _log.error("%s", failure)
        if record is not None:
            (capsule.path / _FAILED_RUN_RECORD).write_text(record)
    return StepResult(
        name=step.name,
        exit_code=TIMEOUT_EXIT_CODE if running.stopped else exit_code,
        completed=failure is None,
        stopped=running.stopped,
        started_at=started_at,
        finished_at=datetime.datetime.now(tz=datetime.UTC),
        memory=running.memory,
        failure=failure,
    )


def _gzip(
    *,
    capsule: Capsule,
    paths: collections.abc.Sequence[str],
    size_limit_bytes: int | None,
    message: str,
    log_file: typing.TextIO,
) -> str | None:
    log_file.write("=== gzip ===\n")
    log_file.flush()
    gzip_command = ["generic-stamped-capsule", "gzip"]
    if size_limit_bytes is not None:
        gzip_command += ["--limit", str(size_limit_bytes)]
    command = [
        "datalad",
        "run",
        "--explicit",
        "--message",
        f"{message}: gzip",
        *(argument for path in paths for argument in ("--input", path)),
        *(argument for path in paths for argument in ("--output", path, "--output", f"{path}{GZIP_SUFFIX}")),
        format_command([*gzip_command, *paths]),
    ]
    result = subprocess.run(
        command,
        cwd=capsule.path,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
        check=False,
        env=tool_environment(),
    )
    log_file.write(result.stdout)
    if result.returncode != 0:
        return f"gzip failed (exit code {result.returncode}); see {_RUN_LOG}."
    return None


def _over_size_limit(*, capsule: Capsule, outputs: collections.abc.Iterable[str], size_limit_bytes: int) -> list[str]:
    files = []
    for output in outputs:
        path = capsule.path / output
        candidates = [path] if path.is_file() else sorted(path.rglob("*")) if path.is_dir() else []
        files += [candidate for candidate in candidates if candidate.is_file() and not candidate.is_symlink()]
    return [
        f"{file.relative_to(capsule.path)} ({file.stat().st_size} bytes)"
        for file in files
        if file.stat().st_size >= size_limit_bytes
    ]


def _run_in_order(
    *,
    capsule: Capsule,
    container_name: str,
    steps: collections.abc.Sequence[Step],
    inputs: list[str],
    message: str,
    log_file: typing.TextIO,
    time_limit_minutes: float,
    memory_limit_bytes: int | None,
) -> tuple[list[StepResult], str | None, bool]:
    deadline = time.monotonic() + time_limit_minutes * 60 if time_limit_minutes > 0 else None
    results: list[StepResult] = []
    for step in steps:
        remaining_minutes = 0.0
        if deadline is not None:
            remaining_minutes = (deadline - time.monotonic()) / 60
            if remaining_minutes <= 0:
                return results, f"The time limit was reached before {step.name}.", True
        result = _run_step(
            capsule=capsule,
            container_name=container_name,
            step=step,
            inputs=inputs,
            # A step's commit is named after the operation, and the step when there are several.
            message=message if len(steps) == 1 else f"{message}: {step.name}",
            log_file=log_file,
            time_limit_minutes=remaining_minutes,
            memory_limit_bytes=memory_limit_bytes,
        )
        results.append(result)
        if not result.completed:
            return results, result.failure, False
    return results, None, False


def _finish(
    *,
    capsule: Capsule,
    outputs: list[str],
    gzip: collections.abc.Sequence[str],
    size_limit_bytes: int | None,
    message: str,
    log_file: typing.TextIO,
) -> str | None:
    failure = None
    if gzip:
        failure = _gzip(
            capsule=capsule,
            paths=gzip,
            size_limit_bytes=size_limit_bytes,
            message=message,
            log_file=log_file,
        )
    if failure is None and size_limit_bytes is not None:
        over = _over_size_limit(capsule=capsule, outputs=outputs, size_limit_bytes=size_limit_bytes)
        if over:
            failure = f"Over the limit of {size_limit_bytes} bytes for a file: {', '.join(over)}."
    if failure is not None:
        log_file.write(f"=== {failure} ===\n")
        _log.error("%s", failure)
    return failure


def _combined_memory(steps: collections.abc.Sequence[StepResult], /) -> MemoryUsage | None:
    usages = [step.memory for step in steps if step.memory is not None]
    if not usages:
        return None
    peaks = [usage["peak_bytes"] for usage in usages if usage["peak_bytes"] is not None]
    return MemoryUsage(
        limit_bytes=usages[0]["limit_bytes"],
        peak_bytes=max(peaks) if peaks else None,
        oom_kills=sum(usage["oom_kills"] for usage in usages),
    )


def run_steps(
    *,
    capsule: Capsule,
    container_name: str,
    steps: collections.abc.Sequence[Step],
    inputs: list[str],
    message: str,
    time_limit_minutes: float = 0,
    memory_limit_bytes: int | None = None,
    gzip: collections.abc.Sequence[str] = (),
    size_limit_bytes: int | None = None,
) -> RunResult:
    """
    Run an operation's steps in order, each a command in a registered image over streamed inputs, and record each.

    The capsule's ``logs/{step}/`` receives duct's records of each step (``duct_info.json``,
    ``duct_usage.jsonl``, ``duct_stdout``, ``duct_stderr``), and ``logs/`` everything the run
    printed (``run.log``) and what the datalad-fuse mount logged (``fuse.log``), such as a URL that
    could not be read. A step's outputs are committed by its run record once it completed. The
    first step that does not complete fails the run: what every step wrote is removed, but for
    what it wrote under ``logs/``, and the run record of the step that failed, when DataLad left
    one, is kept in ``logs/failed_run_record.txt``.

    Parameters
    ----------
    capsule : Capsule
        The capsule, which holds the image (see ``ensure_container``).
    container_name : str
        What the capsule registers the image as.
    steps : sequence of Step
        The steps, in order (see ``Step``).
    inputs : list[str]
        What every step reads, relative to the capsule: sources, and files under ``code/``.
    message : str
        What the run is, for each commit and for duct's records, followed by the step's name.
    time_limit_minutes : float, default=0
        Stop the run after this many minutes over all its steps (0 for no limit).
    memory_limit_bytes : int or None, default=None
        Cap the memory of each step at this much, without swap, in a cgroup (see ``memory_cap``).
        A step that needs more is stopped by the kernel and fails the run, with its logs, rather
        than taking the machine down with it, which would leave the capsule stalled.
    gzip : sequence of str, default=()
        Files that the steps write, of which a gzipped copy is written beside each once every step
        completed, as a run of its own.
    size_limit_bytes : int or None, default=None
        The largest file that the run may leave among its outputs. A larger file that is gzipped
        is kept gzipped only. Any other fails the run.

    Returns
    -------
    RunResult
        How the run went.

    """
    outputs = list(dict.fromkeys([output for step in steps for output in step.outputs]))
    outputs += [f"{path}{GZIP_SUFFIX}" for path in gzip if f"{path}{GZIP_SUFFIX}" not in outputs]
    for output in outputs:
        remove_tree(capsule.path / output)
    (capsule.path / LOGS).mkdir(exist_ok=True)

    started_at = datetime.datetime.now(tz=datetime.UTC)
    with (capsule.path / _RUN_LOG).open("w") as log_file:
        results, failure, out_of_time = _run_in_order(
            capsule=capsule,
            container_name=container_name,
            steps=steps,
            inputs=inputs,
            message=message,
            log_file=log_file,
            time_limit_minutes=time_limit_minutes,
            memory_limit_bytes=memory_limit_bytes,
        )
        if failure is None:
            failure = _finish(
                capsule=capsule,
                outputs=outputs,
                gzip=gzip,
                size_limit_bytes=size_limit_bytes,
                message=message,
                log_file=log_file,
            )
    finished_at = datetime.datetime.now(tz=datetime.UTC)

    stopped = out_of_time or any(result.stopped for result in results)
    exit_code = 0
    if failure is not None:
        _discard_outputs(capsule=capsule, outputs=outputs)
        last = results[-1] if results and not results[-1].completed else None
        exit_code = TIMEOUT_EXIT_CODE if stopped else (last.exit_code if last and last.exit_code else 1)
    return RunResult(
        exit_code=exit_code,
        stopped=stopped,
        started_at=started_at,
        finished_at=finished_at,
        memory=_combined_memory(results),
        steps=tuple(results),
        failure=failure,
    )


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
    Run one command in a registered image, over streamed inputs, and record it.

    This is ``run_steps`` with a single step, named ``run``, whose duct records go to ``logs/run/``.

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
        What the command writes, relative to the capsule: directories, or files, whose names have
        a suffix. Each is removed before the run, and the launcher makes each directory again,
        and the directory of each file, so the command finds them there.
    message : str
        What the run is, for its commit and for duct's record.
    time_limit_minutes : float, default=0
        Stop the run after this many minutes (0 for no limit).
    memory_limit_bytes : int or None, default=None
        Cap the memory of the run at this much, without swap, in a cgroup (see ``run_steps``).

    Returns
    -------
    RunResult
        How the run went.

    """
    return run_steps(
        capsule=capsule,
        container_name=container_name,
        steps=[Step(name=SINGLE_STEP_NAME, command=command, outputs=tuple(outputs))],
        inputs=inputs,
        message=message,
        time_limit_minutes=time_limit_minutes,
        memory_limit_bytes=memory_limit_bytes,
    )


class RunUsage(typing.TypedDict):
    """What duct measured of a capsule's latest run, over all its steps."""

    wall_clock_seconds: float | None
    peak_rss_bytes: int | None


def _read_duct_summary(path: pathlib.Path, /) -> dict:
    summary: dict = json.loads(path.read_text()).get("execution_summary") or {}
    return summary


def run_usage(capsule_directory: pathlib.Path, /) -> RunUsage:
    """
    Read what duct measured of a capsule's latest run, over all its steps.

    Each step's records are in ``logs/{step}/``. A capsule formed before runs had steps, or by
    another tool, holds a single run's in ``logs/`` itself, which is read in their place.

    Parameters
    ----------
    capsule_directory : pathlib.Path
        The capsule's directory.

    Returns
    -------
    RunUsage
        The wall-clock time of the steps added up, in seconds, and the most resident memory that
        any of them held at once, in bytes, each None when nothing measured it.

    Raises
    ------
    ValueError
        When one of duct's records cannot be parsed.

    """
    logs = capsule_directory / LOGS
    single = logs / "duct_info.json"
    records = [single] if single.is_file() else sorted(logs.glob("*/duct_info.json"))
    summaries = [_read_duct_summary(record) for record in records]
    times = [float(summary["wall_clock_time"]) for summary in summaries if summary.get("wall_clock_time") is not None]
    peaks = [int(summary["peak_rss"]) for summary in summaries if summary.get("peak_rss") is not None]
    return RunUsage(
        wall_clock_seconds=round(sum(times), 1) if times else None,
        peak_rss_bytes=max(peaks) if peaks else None,
    )
