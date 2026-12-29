"""Cap the memory of a run below the machine's, so that running out of it stops the run, not the machine."""

import collections.abc
import contextlib
import dataclasses
import os
import pathlib
import secrets
import subprocess
import time
import typing

__all__ = [
    "GIB",
    "MemoryCap",
    "MemoryCapError",
    "MemoryUsage",
    "check_memory_cap",
    "machine_memory_bytes",
    "memory_cap",
    "memory_limit_bytes",
]

GIB = 1024**3
_CGROUP_ROOT = pathlib.Path("/sys/fs/cgroup")
_REMOVAL_ATTEMPTS = 50
_REMOVAL_INTERVAL_SECONDS = 0.1
# A shell started with the group's cgroup.procs as $0 moves itself into the group, then becomes
# the command, so that every process the command starts is in the group too.
_ENTER_GROUP = 'echo "$$" | sudo -n tee "$0" > /dev/null && exec "$@"'


class MemoryCapError(RuntimeError):
    """Signal that a run's memory cannot be capped on this machine."""


class MemoryUsage(typing.TypedDict):
    """What the processes started in a memory cap used, as a run's ``logs/run.json`` records it."""

    limit_bytes: int
    peak_bytes: int | None
    oom_kills: int


def machine_memory_bytes() -> int:
    """
    Read how much memory this machine has.

    Returns
    -------
    int
        Its ``MemTotal``, in bytes.

    Raises
    ------
    MemoryCapError
        If ``/proc/meminfo`` does not give it.

    """
    for line in pathlib.Path("/proc/meminfo").read_text().splitlines():
        name, _, value = line.partition(":")
        if name == "MemTotal":
            return int(value.split()[0]) * 1024
    message = "/proc/meminfo gives no MemTotal"
    raise MemoryCapError(message)


def check_memory_cap() -> None:
    """
    Check that this machine can cap a run's memory, as a GitHub-hosted runner can.

    Raises
    ------
    MemoryCapError
        Unless the root of its cgroup v2 hierarchy enables the memory controller for its children,
        and ``sudo`` runs without asking for a password.

    """
    subtree_control = _CGROUP_ROOT / "cgroup.subtree_control"
    if not subtree_control.is_file() or "memory" not in subtree_control.read_text().split():
        message = f"{_CGROUP_ROOT} is not a cgroup v2 hierarchy whose root enables the memory controller"
        raise MemoryCapError(message)
    if _sudo("true").returncode != 0:
        message = "sudo asks for a password, so no cgroup can be made"
        raise MemoryCapError(message)


def memory_limit_bytes(reserve_gib: float, /) -> int | None:
    """
    Work out the most memory a run may hold on this machine, and check that it can be capped there.

    Parameters
    ----------
    reserve_gib : float
        How many GiB of the machine's memory to keep free, for the process that records the run
        and for whatever else the machine runs (0 for no cap).

    Returns
    -------
    int or None
        The cap in bytes, or ``None`` for no cap.

    Raises
    ------
    MemoryCapError
        If the machine has no more memory than is kept free, or cannot cap memory (see
        ``check_memory_cap``).

    """
    if reserve_gib <= 0:
        return None
    limit_bytes = machine_memory_bytes() - int(reserve_gib * GIB)
    if limit_bytes <= 0:
        message = f"This machine has no more than the {reserve_gib:g} GiB of memory to keep free."
        raise MemoryCapError(message)
    check_memory_cap()
    return limit_bytes


def _sudo(*arguments: str, stdin: str = "") -> subprocess.CompletedProcess:
    return subprocess.run(["sudo", "-n", *arguments], input=stdin, capture_output=True, text=True, check=False)


def _write(*, path: pathlib.Path, value: int) -> None:
    result = _sudo("tee", str(path), stdin=f"{value}\n")
    if result.returncode != 0:
        message = f"Could not write {value} to {path}: {result.stderr.strip()}"
        raise MemoryCapError(message)


@dataclasses.dataclass(frozen=True)
class MemoryCap:
    """A cgroup that caps the memory of the processes started in it, without swap."""

    directory: pathlib.Path
    limit_bytes: int

    def command(self, command: list[str], /) -> list[str]:
        """
        Start a command in the group.

        Parameters
        ----------
        command : list[str]
            The command.

        Returns
        -------
        list[str]
            The command, behind a shell that moves itself into the group first.

        """
        return ["sh", "-c", _ENTER_GROUP, str(self.directory / "cgroup.procs"), *command]

    def usage(self) -> MemoryUsage:
        """
        Read what the processes started in the group used, so far.

        Returns
        -------
        MemoryUsage
            ``limit_bytes``, the cap; ``peak_bytes``, the most memory charged to the group at once,
            page cache included, or None where the kernel does not keep it (before Linux 5.19); and
            ``oom_kills``, how many of its processes the kernel stopped for want of memory.

        """
        events = {}
        for line in (self.directory / "memory.events").read_text().splitlines():
            name, _, count = line.partition(" ")
            events[name] = int(count)
        peak_file = self.directory / "memory.peak"
        peak = int(peak_file.read_text()) if peak_file.exists() else None
        return MemoryUsage(limit_bytes=self.limit_bytes, peak_bytes=peak, oom_kills=events.get("oom_kill", 0))


@contextlib.contextmanager
def memory_cap(limit_bytes: int, /) -> collections.abc.Iterator[MemoryCap]:
    """
    Make a cgroup that caps the memory of what is started in it, and remove it afterwards.

    The group holds at most ``limit_bytes`` of memory, and none of it in swap. When its processes
    need more, the kernel stops the largest of them, and the processes outside the group, such as
    the one that records the run, go on. The group is made at the root of the cgroup v2 hierarchy
    with ``sudo``, since the cgroups of the runner's own processes cannot have children that cap
    memory. Whatever the run left running in it is stopped when it is removed.

    Parameters
    ----------
    limit_bytes : int
        The most memory the group's processes may hold at once.

    Yields
    ------
    MemoryCap
        The group, whose ``command`` starts a command in it.

    Raises
    ------
    MemoryCapError
        If the machine cannot cap memory (see ``check_memory_cap``), or the group cannot be made.

    """
    check_memory_cap()
    directory = _CGROUP_ROOT / f"generic-stamped-capsule-{os.getpid()}-{secrets.token_hex(4)}"
    made = _sudo("mkdir", str(directory))
    if made.returncode != 0:
        message = f"Could not make the cgroup {directory}: {made.stderr.strip()}"
        raise MemoryCapError(message)
    try:
        _write(path=directory / "memory.max", value=limit_bytes)
        # Without swap, a run that needs more than the cap is stopped at once rather than slowed.
        if (directory / "memory.swap.max").exists():
            _write(path=directory / "memory.swap.max", value=0)
        yield MemoryCap(directory=directory, limit_bytes=limit_bytes)
    finally:
        if (directory / "cgroup.kill").exists():
            _sudo("tee", str(directory / "cgroup.kill"), stdin="1\n")
        for _ in range(_REMOVAL_ATTEMPTS):
            if _sudo("rmdir", str(directory)).returncode == 0 or not directory.exists():
                break
            time.sleep(_REMOVAL_INTERVAL_SECONDS)
