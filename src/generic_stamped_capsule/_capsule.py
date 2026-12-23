"""
Lay out a capsule: one DataLad dataset that holds one operation, its inputs, its runs and its results.

A capsule is a BIDS study dataset, as the capsules of DANDI Compute and DANDI Validations are::

    {capsule}/
    ├── dataset_description.json  ← what the capsule is, and the provenance of its latest run
    ├── code/                     ← the operation: capsule.toml, and the files it names
    │   ├── submitted_date-...    ← the claim of the latest run
    │   └── envs/{container}/image  ← the image, annexed
    ├── sourcedata/
    │   ├── {source}.{suffix}     ← a source's manifest, the input it is minted from
    │   ├── {source}.files.jsonl  ← more files of the source, which its manifest does not list
    │   └── {source}/             ← the source: every file annexed with its URL, none downloaded
    ├── derivatives/              ← what the operation wrote (only for a completed run)
    └── logs/                     ← the records of the latest run, whether it succeeded or not

Two kinds of ``[DATALAD RUNCMD]`` commit make up its history. One mints a source from its manifest.
The other runs the operation in its image, over the sources, whose content it reads through a
datalad-fuse mount.

A capsule's status is read from what it contains. It is ``pending`` with code only, ``stalled``
when claimed but nothing was logged, ``failed`` with logs but no results, and ``successful`` with
results under ``derivatives/``.
"""

import dataclasses
import importlib.metadata
import json
import pathlib
import re
import typing
import uuid

from ._git import commit, ensure_annex
from ._process import run

__all__ = [
    "BIDS_VERSION",
    "CAPSULE_STATUSES",
    "CODE",
    "CODEBASE_URL",
    "DATASET_DESCRIPTION",
    "DERIVATIVES",
    "ENVIRONMENTS",
    "FRAMEWORK_DESCRIPTION_KEYS",
    "LOGS",
    "NAME_RE",
    "PROVENANCE_KEY",
    "SOURCEDATA",
    "SUBMITTED_MARKER_PREFIX",
    "Capsule",
    "CapsuleError",
    "CapsuleStatus",
    "build_dataset_description",
    "capsule_status",
    "create_capsule",
    "framework_version",
    "open_capsule",
    "read_dataset_description",
    "read_provenance",
]

SOURCEDATA = "sourcedata"
CODE = "code"
LOGS = "logs"
DERIVATIVES = "derivatives"
# The image is registered under code/, which BIDS does not look into. It is the capsule's, not one run's.
ENVIRONMENTS = "envs"
DATASET_DESCRIPTION = "dataset_description.json"
SUBMITTED_MARKER_PREFIX = "submitted_date-"
PROVENANCE_KEY = "StampedCapsule"
BIDS_VERSION = "1.10.1"
# What of a capsule's dataset_description.json is the framework's to write.
FRAMEWORK_DESCRIPTION_KEYS = frozenset({"BIDSVersion", "DatasetType", PROVENANCE_KEY})
CODEBASE_URL = "https://github.com/CodyCBakerPhD/generic-stamped-capsule"
_DISTRIBUTION = "generic-stamped-capsule"

# What names a capsule, a source or a container: safe as a file name, in a shell and in a format string.
NAME_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9._+-]*")

CapsuleStatus = typing.Literal["pending", "stalled", "failed", "successful", "unknown"]
CAPSULE_STATUSES: tuple[CapsuleStatus, ...] = typing.get_args(CapsuleStatus)

# Only the image and the sources are annexed, so everything else in a capsule can be read where it is hosted.
_GITATTRIBUTES = (
    "* annex.backend=SHA256E\n"
    "* annex.largefiles=nothing\n"
    "# The image is annexed: only its key is recorded.\n"
    f"{CODE}/{ENVIRONMENTS}/** annex.largefiles=anything\n"
    "# A source's files are annexed: only their keys and URLs are recorded, and their content stays remote.\n"
    f"{SOURCEDATA}/*/** annex.largefiles=anything\n"
)
_DATALAD_GITATTRIBUTES = (
    "config annex.largefiles=nothing\n"
    "metadata/aggregate* annex.largefiles=nothing\n"
    "metadata/objects/** annex.largefiles=(anything)\n"
)


class CapsuleError(RuntimeError):
    """Signal a directory that is not the capsule it was taken for."""


@dataclasses.dataclass(frozen=True)
class Capsule:
    """
    Locate a capsule and what it holds.

    Attributes
    ----------
    path : pathlib.Path
        The capsule's directory, the root of its DataLad dataset.

    """

    path: pathlib.Path

    @property
    def code_directory(self) -> pathlib.Path:
        """
        Locate the capsule's ``code/`` directory.

        Returns
        -------
        pathlib.Path
            The directory.

        """
        return self.path / CODE

    @property
    def logs_directory(self) -> pathlib.Path:
        """
        Locate the capsule's ``logs/`` directory.

        Returns
        -------
        pathlib.Path
            The directory.

        """
        return self.path / LOGS

    @staticmethod
    def source_path(name: str, /) -> str:
        """
        Locate a source, relative to the capsule.

        Parameters
        ----------
        name : str
            The source's name.

        Returns
        -------
        str
            The path, ``sourcedata/{name}``.

        """
        return f"{SOURCEDATA}/{name}"

    @staticmethod
    def manifest_path(*, name: str, suffix: str) -> str:
        """
        Locate a source's manifest, relative to the capsule.

        Parameters
        ----------
        name : str
            The source's name.
        suffix : str
            The suffix of the manifest's format.

        Returns
        -------
        str
            The path, ``sourcedata/{name}.{suffix}``.

        """
        return f"{SOURCEDATA}/{name}.{suffix}"

    @staticmethod
    def files_path(name: str, /) -> str:
        """
        Locate the manifest of a source's extra files, relative to the capsule.

        Parameters
        ----------
        name : str
            The source's name.

        Returns
        -------
        str
            The path, ``sourcedata/{name}.files.jsonl``.

        """
        return f"{SOURCEDATA}/{name}.files.jsonl"

    @staticmethod
    def image_path(container_name: str, /) -> str:
        """
        Locate a container's image, relative to the capsule.

        Parameters
        ----------
        container_name : str
            The container's name.

        Returns
        -------
        str
            The path, ``code/envs/{container_name}/image``.

        """
        return f"{CODE}/{ENVIRONMENTS}/{container_name}/image"


def framework_version() -> str:
    """
    Read the version of this framework, which a capsule records with each run.

    Returns
    -------
    str
        The installed version, or ``unknown`` when the package is not installed.

    """
    try:
        return importlib.metadata.version(_DISTRIBUTION)
    except importlib.metadata.PackageNotFoundError:
        return "unknown"


def create_capsule(*, path: pathlib.Path, private: bool = True) -> Capsule:
    """
    Make a directory a capsule, unless it already is one.

    A directory that is not the root of a git repository becomes one. A repository that is not a
    DataLad dataset becomes one, so a capsule can be started in a worktree of an orphan branch.

    Parameters
    ----------
    path : pathlib.Path
        The capsule's directory.
    private : bool, default=True
        Whether to keep this clone out of the git-annex branch, as an ephemeral job's clone is.

    Returns
    -------
    Capsule
        The capsule.

    """
    path = path.resolve()
    path.mkdir(parents=True, exist_ok=True)
    if not (path / ".git").exists():
        run(command=["git", "init", "--quiet"], cwd=path)
    ensure_annex(root=path, private=private)
    if not (path / ".datalad" / "config").exists():
        # What `datalad create` writes, which does not start a dataset in a worktree.
        files = {
            ".datalad/config": f'[datalad "dataset"]\n\tid = {uuid.uuid4()}\n',
            ".datalad/.gitattributes": _DATALAD_GITATTRIBUTES,
            ".gitattributes": _GITATTRIBUTES,
        }
        for relative, content in files.items():
            (path / relative).parent.mkdir(parents=True, exist_ok=True)
            (path / relative).write_text(content)
        commit(root=path, paths=list(files), message="Start the capsule")
    return Capsule(path=path)


def open_capsule(path: pathlib.Path, /) -> Capsule:
    """
    Take a directory as the capsule it is.

    Parameters
    ----------
    path : pathlib.Path
        The capsule's directory.

    Returns
    -------
    Capsule
        The capsule.

    Raises
    ------
    CapsuleError
        If the directory is not the root of a DataLad dataset.

    """
    path = path.resolve()
    if not (path / ".git").exists() or not (path / ".datalad" / "config").exists():
        message = f"{path} is not a capsule: it is not the root of a DataLad dataset."
        raise CapsuleError(message)
    return Capsule(path=path)


def _has_files(directory: pathlib.Path, /) -> bool:
    return directory.is_dir() and any(path.is_file() or path.is_symlink() for path in directory.rglob("*"))


def capsule_status(capsule_directory: pathlib.Path, /) -> CapsuleStatus:
    """
    Read a capsule's lifecycle status from what it contains.

    Parameters
    ----------
    capsule_directory : pathlib.Path
        The capsule's directory.

    Returns
    -------
    CapsuleStatus
        One of ``pending``, ``stalled``, ``failed``, ``successful`` or ``unknown``.

    """
    code_directory = capsule_directory / CODE
    if _has_files(capsule_directory / DERIVATIVES):
        return "successful"
    if _has_files(capsule_directory / LOGS):
        return "failed"
    if code_directory.is_dir() and any(code_directory.glob(f"{SUBMITTED_MARKER_PREFIX}*")):
        return "stalled"
    if code_directory.is_dir():
        return "pending"
    return "unknown"


def read_dataset_description(capsule_directory: pathlib.Path, /) -> dict:
    """
    Read a capsule's ``dataset_description.json``.

    Parameters
    ----------
    capsule_directory : pathlib.Path
        The capsule's directory.

    Returns
    -------
    dict
        Its content, or an empty dictionary when the capsule has none.

    """
    file_path = capsule_directory / DATASET_DESCRIPTION
    description: dict = json.loads(file_path.read_text()) if file_path.exists() else {}
    return description


def read_provenance(capsule_directory: pathlib.Path, /) -> dict:
    """
    Read the provenance of a capsule's latest run from its ``dataset_description.json``.

    Parameters
    ----------
    capsule_directory : pathlib.Path
        The capsule's directory.

    Returns
    -------
    dict
        The provenance, or an empty dictionary when the capsule has none.

    """
    provenance: dict = read_dataset_description(capsule_directory).get(PROVENANCE_KEY, {})
    return provenance


def build_dataset_description(*, provenance: dict, extra: dict | None = None) -> dict:
    """
    Describe a capsule as a BIDS study dataset of its latest run.

    A study dataset holds the data it was derived from under ``sourcedata/`` and its results under
    ``derivatives/``.

    Parameters
    ----------
    provenance : dict
        The provenance of the run (see ``execute``), which is kept whole under ``StampedCapsule``.
    extra : dict or None, default=None
        What the consumer adds (see ``Spec.dataset_description``). Its ``GeneratedBy`` and
        ``SourceDatasets`` are added to the framework's, and its other keys are set as they are.

    Returns
    -------
    dict
        The content of the capsule's ``dataset_description.json``.

    """
    name, summary = provenance["name"], provenance.get("description") or ""
    container = provenance["container"]
    operation = {"Name": name}
    if summary:
        operation["Description"] = summary
    operation["Container"] = {"Type": "apptainer", "URI": container["image"]}
    framework = {
        "Name": _DISTRIBUTION,
        "Description": (
            "Forms the capsule, mints its sources from their URLs, and runs the operation in its image over them, "
            "streamed through datalad-fuse, with `datalad containers-run` and duct."
        ),
        "Version": provenance["framework_version"],
        "CodeURL": CODEBASE_URL,
    }
    source_datasets = []
    for source in provenance["sources"]:
        url = source.get("url") or source.get("manifest_url")
        if url is None:
            continue
        entry = {"URL": url}
        if source.get("version"):
            entry["Version"] = source["version"]
        source_datasets.append(entry)
    description = {
        "Name": f"{name}: {summary}" if summary else name,
        "BIDSVersion": BIDS_VERSION,
        "DatasetType": "study",
        "GeneratedBy": [operation, framework],
        "SourceDatasets": source_datasets,
    }
    for key, value in (extra or {}).items():
        description[key] = [*description[key], *value] if key in {"GeneratedBy", "SourceDatasets"} else value
    if not description["SourceDatasets"]:
        del description["SourceDatasets"]
    description[PROVENANCE_KEY] = provenance
    return description
