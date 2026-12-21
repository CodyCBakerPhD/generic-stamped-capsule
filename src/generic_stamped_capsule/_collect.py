"""
Collect capsules from the repositories that host them, one row per capsule.

A capsule is read from its branch, cloned shallowly: each that a superdataset's ``.gitmodules``
lists with a branch, as a repository of capsules lists them on its default branch, and each named
directly. What cannot be cloned or read is named as a problem, and never stops the others.
``collect`` returns the rows of every capsule it could read with those problems, and
``Collection.raise_if_incomplete`` turns them into an ``IncompleteCollectionError`` once whatever
the rows feed has been written, so that a partial read is never taken for a complete one.

``capsule_summary`` is the row that the framework reads from any capsule, and ``write_table``
writes such rows as a TSV table with a BIDS-style JSON sidecar describing its columns.
"""

import concurrent.futures
import dataclasses
import fnmatch
import json
import logging
import pathlib
import subprocess
import tempfile
import typing
from collections.abc import Callable, Iterable, Sequence

from ._capsule import LOGS, NAME_RE, capsule_status, read_provenance

__all__ = [
    "SUMMARY_COLUMNS",
    "CapsuleLocation",
    "Collection",
    "IncompleteCollectionError",
    "capsule_summary",
    "collect",
    "list_capsules",
    "match_paths",
    "write_table",
]

_log = logging.getLogger(__name__)

# How many repositories are cloned at once.
_WORKERS = 8
_NOT_AVAILABLE = "n/a"
_GITMODULES = ".gitmodules"
_SUBMODULE_SETTINGS = ("path", "url", "branch")

Row = typing.TypeVar("Row")

SUMMARY_COLUMNS: dict[str, str] = {
    "url": "The repository that the capsule was read from.",
    "branch": "The branch that holds the capsule (n/a for the repository's default branch).",
    "path": "Where the superdataset that lists the capsule holds it (n/a for a capsule named directly).",
    "name": "The operation's name.",
    "status": "Lifecycle status of the capsule's latest run: pending, stalled, failed, successful or unknown.",
    "identity": "SHA-256 over what the latest run was formed from: its operation, sources, image and code.",
    "created_at": "When the latest run was claimed (UTC).",
    "claim": "The GitHub Actions run attempt (or host and process) that claimed it.",
    "framework_version": "The version of generic-stamped-capsule that formed it.",
    "image": "The image that the operation ran in.",
    "sources": "Number of sources.",
    "number_of_files": "Number of files over every source, each annexed with its URL.",
    "number_of_bytes": "Size of those files.",
    "exit_code": "Exit code of the operation (or 1 when it could not be started).",
    "stopped": "Whether the operation was stopped at its time limit.",
    "started_at": "When the operation started (UTC).",
    "finished_at": "When the operation finished (UTC).",
    "wall_clock_seconds": "Wall-clock time of `datalad containers-run`, measured by duct.",
    "peak_rss_bytes": "Peak resident memory of the run's process tree, measured by duct.",
}


class IncompleteCollectionError(RuntimeError):
    """
    Signal that some repositories or capsules could not be read, once what the others feed is written.

    Parameters
    ----------
    problems : list[str]
        One line for each repository or capsule that could not be read.
    written : list[pathlib.Path]
        What was written from the others.

    """

    def __init__(self, *, problems: list[str], written: list[pathlib.Path]) -> None:
        self.problems = problems
        self.written = written
        super().__init__("\n".join(problems))


@dataclasses.dataclass(frozen=True)
class CapsuleLocation:
    """
    Locate a capsule: a branch of a git repository.

    Attributes
    ----------
    url : str
        The repository that holds the capsule.
    branch : str or None, default=None
        The branch that holds it, or None for the repository's default branch.
    path : str or None, default=None
        Where the superdataset that lists the capsule holds it, or None for one named directly.

    """

    url: str
    branch: str | None = None
    path: str | None = None

    @property
    def name(self) -> str:
        """
        Name the directory that a clone of the capsule is given.

        Returns
        -------
        str
            The last part of its path, of its branch or of its URL, whichever is first a safe name.

        """
        candidates = (
            pathlib.PurePosixPath(self.path).name if self.path else "",
            self.branch.rsplit("/", 1)[-1] if self.branch else "",
            self.url.rstrip("/").rsplit("/", 1)[-1].removesuffix(".git"),
        )
        return next((candidate for candidate in candidates if NAME_RE.fullmatch(candidate)), "capsule")

    def __str__(self) -> str:
        """Name the capsule as a problem names it: its repository, and its branch in parentheses."""
        return f"{self.url} ({self.branch})" if self.branch else self.url


@dataclasses.dataclass(frozen=True)
class Collection(typing.Generic[Row]):
    """
    Hold what a collection read.

    Attributes
    ----------
    rows : list
        One row for each capsule that could be read, in the order they were given.
    problems : list[str]
        One line for each repository or capsule that could not be read.

    """

    rows: list[Row]
    problems: list[str]

    @property
    def complete(self) -> bool:
        """
        Tell whether every repository and capsule could be read.

        Returns
        -------
        bool
            Whether there is no problem.

        """
        return not self.problems

    def raise_if_incomplete(self, *, written: list[pathlib.Path]) -> None:
        """
        Fail once what the rows feed has been written, if anything could not be read.

        Parameters
        ----------
        written : list[pathlib.Path]
            What was written from the rows.

        Raises
        ------
        IncompleteCollectionError
            When a repository or a capsule could not be read.

        """
        if self.problems:
            raise IncompleteCollectionError(problems=self.problems, written=written)


def _clone(*, location: CapsuleLocation, destination: pathlib.Path) -> str | None:
    command = ["git", "clone", "--quiet", "--depth", "1"]
    if location.branch is not None:
        command += ["--branch", location.branch, "--single-branch"]
    result = subprocess.run(
        [*command, location.url, str(destination)],
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode == 0:
        return None
    problem = f"{location} cannot be cloned: {' '.join(result.stderr.split())}"
    _log.warning(problem)
    return problem


def _resolve_url(*, base: str, url: str) -> str:
    # git takes a submodule URL that starts with ./ or ../ as relative to the superproject's own.
    if not url.startswith(("./", "../")):
        return url
    base = base.rstrip("/")
    while url.startswith(("./", "../")):
        if url.startswith("../"):
            base = base.rsplit("/", 1)[0]
        url = url.split("/", 1)[1]
    return f"{base}/{url}" if url else base


def _read_gitmodules(superdataset: pathlib.Path, /) -> dict[str, dict[str, str]]:
    gitmodules = superdataset / _GITMODULES
    if not gitmodules.exists():
        return {}
    pattern = rf"^submodule\..*\.({'|'.join(_SUBMODULE_SETTINGS)})$"
    result = subprocess.run(
        ["git", "config", "--file", str(gitmodules), "--get-regexp", pattern],
        capture_output=True,
        text=True,
        check=False,
    )
    # git config exits 1 when nothing matches, and higher when the file cannot be parsed.
    if result.returncode > 1:
        message = f"{_GITMODULES} cannot be parsed: {' '.join(result.stderr.split())}"
        raise ValueError(message)
    submodules: dict[str, dict[str, str]] = {}
    for line in result.stdout.splitlines():
        key, _, value = line.partition(" ")
        name, _, setting = key.removeprefix("submodule.").rpartition(".")
        submodules.setdefault(name, {})[setting] = value
    return submodules


def list_capsules(
    *,
    superdataset: pathlib.Path,
    url: str,
    include: Callable[[str], bool] | None = None,
    same_repository: bool = False,
) -> list[CapsuleLocation]:
    """
    List the capsules that a superdataset's ``.gitmodules`` registers, each submodule that names a branch.

    Parameters
    ----------
    superdataset : pathlib.Path
        A clone of the superdataset.
    url : str
        The URL it was cloned from, which a relative submodule URL is resolved against.
    include : callable or None, default=None
        Which submodules, by their path, are capsules. By default, every one that names a branch.
    same_repository : bool, default=False
        Whether every capsule is a branch of the superdataset's own repository, whatever URL its
        submodule names, as when capsules are pushed beside the default branch that lists them.

    Returns
    -------
    list[CapsuleLocation]
        The capsules, by their path.

    """
    locations = []
    for settings in _read_gitmodules(superdataset).values():
        path, branch = settings.get("path"), settings.get("branch")
        if path is None or branch is None or (include is not None and not include(path)):
            continue
        capsule_url = url if same_repository else _resolve_url(base=url, url=settings.get("url", url))
        locations.append(CapsuleLocation(url=capsule_url, branch=branch, path=path))
    return sorted(locations, key=lambda location: location.path or "")


def match_paths(patterns: Sequence[str], /) -> Callable[[str], bool]:
    """
    Include the submodules whose path matches any of some shell-style patterns.

    Parameters
    ----------
    patterns : sequence of str
        The patterns, as ``fnmatch`` reads them (``*`` also matches ``/``).

    Returns
    -------
    callable
        Whether a path matches.

    """
    return lambda path: any(fnmatch.fnmatchcase(path, pattern) for pattern in patterns)


def _list_superdataset(
    *,
    url: str,
    work_directory: pathlib.Path,
    include: Callable[[str], bool] | None,
    same_repository: bool,
) -> tuple[list[CapsuleLocation], list[str]]:
    destination = pathlib.Path(tempfile.mkdtemp(dir=work_directory)) / "superdataset"
    problem = _clone(location=CapsuleLocation(url=url), destination=destination)
    if problem is not None:
        return [], [problem]
    try:
        locations = list_capsules(superdataset=destination, url=url, include=include, same_repository=same_repository)
    except ValueError as error:
        problem = f"{url} cannot be read: {error}"
        _log.warning(problem)
        return [], [problem]
    return locations, []


def _read_capsule(
    *,
    location: CapsuleLocation,
    work_directory: pathlib.Path,
    read: Callable[[pathlib.Path, CapsuleLocation], Row],
) -> tuple[list[Row], list[str]]:
    destination = pathlib.Path(tempfile.mkdtemp(dir=work_directory)) / location.name
    problem = _clone(location=location, destination=destination)
    if problem is not None:
        return [], [problem]
    # One damaged capsule must not stop the collection of the others, whatever its reader raises.
    try:
        row = read(destination, location)
    except Exception as error:  # noqa: BLE001
        problem = f"{location} cannot be read: {error}"
        _log.warning(problem)
        return [], [problem]
    return [row], []


def collect(
    *,
    read: Callable[[pathlib.Path, CapsuleLocation], Row],
    superdatasets: Iterable[str] = (),
    capsules: Iterable[CapsuleLocation] = (),
    include: Callable[[str], bool] | None = None,
    same_repository: bool = False,
    workers: int = _WORKERS,
) -> Collection[Row]:
    """
    Read many capsules where they are hosted, each from a shallow clone of its branch.

    Parameters
    ----------
    read : callable
        What to read from a capsule: called with the directory of its clone and its location. An
        exception it raises names the capsule as a problem, and the others are still read.
    superdatasets : iterable of str, optional
        URLs of superdatasets whose ``.gitmodules`` lists capsules (see ``list_capsules``).
    capsules : iterable of CapsuleLocation, optional
        Capsules named directly, read after those the superdatasets list.
    include : callable or None, default=None
        Which of a superdataset's submodules, by their path, are capsules (see ``match_paths``).
    same_repository : bool, default=False
        Whether each superdataset's capsules are branches of its own repository (see ``list_capsules``).
    workers : int, default=8
        How many repositories are cloned at once.

    Returns
    -------
    Collection
        The rows of the capsules that could be read, in the order they were listed, and the problems.

    """
    with tempfile.TemporaryDirectory(prefix="generic-stamped-capsule-collect-") as temporary_directory:
        work_directory = pathlib.Path(temporary_directory)
        with concurrent.futures.ThreadPoolExecutor(max_workers=workers) as executor:
            listed = list(
                executor.map(
                    lambda url: _list_superdataset(
                        url=url,
                        work_directory=work_directory,
                        include=include,
                        same_repository=same_repository,
                    ),
                    superdatasets,
                ),
            )
            locations = [location for found, _ in listed for location in found] + list(capsules)
            read_back = list(
                executor.map(
                    lambda location: _read_capsule(location=location, work_directory=work_directory, read=read),
                    locations,
                ),
            )
    problems = [problem for _, found in listed for problem in found]
    problems += [problem for _, found in read_back for problem in found]
    rows = [row for found, _ in read_back for row in found]
    return Collection(rows=rows, problems=problems)


def _read_json(file_path: pathlib.Path, /) -> dict:
    content: dict = json.loads(file_path.read_text()) if file_path.exists() else {}
    return content


def capsule_summary(capsule_directory: pathlib.Path, location: CapsuleLocation | None = None, /) -> dict:
    """
    Tabulate what the framework records of any capsule: its provenance, status and latest run.

    Parameters
    ----------
    capsule_directory : pathlib.Path
        The capsule's directory.
    location : CapsuleLocation or None, default=None
        Where it was read from.

    Returns
    -------
    dict
        A value, possibly None, for every column of ``SUMMARY_COLUMNS``.

    Raises
    ------
    ValueError
        When one of its records cannot be parsed.

    """
    provenance = read_provenance(capsule_directory)
    run = _read_json(capsule_directory / LOGS / "run.json")
    duct_summary = _read_json(capsule_directory / LOGS / "duct_info.json").get("execution_summary") or {}
    sources = provenance.get("sources") or []
    wall_clock_time = duct_summary.get("wall_clock_time")
    return {
        "url": location.url if location else None,
        "branch": location.branch if location else None,
        "path": location.path if location else None,
        "name": provenance.get("name"),
        "status": capsule_status(capsule_directory),
        "identity": provenance.get("identity"),
        "created_at": provenance.get("created_at"),
        "claim": provenance.get("claim"),
        "framework_version": provenance.get("framework_version"),
        "image": (provenance.get("container") or {}).get("image"),
        "sources": len(sources) if provenance else None,
        "number_of_files": sum(source.get("number_of_files") or 0 for source in sources) if sources else None,
        "number_of_bytes": sum(source.get("number_of_bytes") or 0 for source in sources) if sources else None,
        "exit_code": run.get("exit_code"),
        "stopped": run.get("stopped"),
        "started_at": run.get("started_at"),
        "finished_at": run.get("finished_at"),
        "wall_clock_seconds": round(float(wall_clock_time), 1) if wall_clock_time is not None else None,
        "peak_rss_bytes": duct_summary.get("peak_rss"),
    }


def _format(value: object, /) -> str:
    if value is None or value == "":
        return _NOT_AVAILABLE
    if isinstance(value, bool):
        return str(value).lower()
    return str(value).replace("\t", " ").replace("\n", " ")


def write_table(
    *,
    rows: list[dict],
    path: pathlib.Path,
    columns: dict[str, str] | None = None,
) -> list[pathlib.Path]:
    """
    Write rows as a TSV table, with a BIDS-style JSON sidecar that describes its columns.

    Parameters
    ----------
    rows : list[dict]
        The rows.
    path : pathlib.Path
        The table, whose sidecar is written beside it with the suffix ``.json``.
    columns : dict[str, str] or None, default=None
        The columns, in order, each with its description. By default, ``SUMMARY_COLUMNS``.

    Returns
    -------
    list[pathlib.Path]
        The table and its sidecar.

    """
    columns = SUMMARY_COLUMNS if columns is None else columns
    lines = ["\t".join(columns)]
    lines += ["\t".join(_format(row.get(column)) for column in columns) for row in rows]
    sidecar = {column: {"Description": description} for column, description in columns.items()}
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n")
    sidecar_path = path.with_suffix(".json")
    sidecar_path.write_text(json.dumps(sidecar, indent=2) + "\n")
    return [path, sidecar_path]
