"""
Give a capsule a source: keep its manifest as a tracked input, and mint the source from it.

The manifest is stored as the archive served it, in ``sourcedata/{name}.{suffix}``. One that was
downloaded is annexed with the URL it downloads from, so any clone can get it back. One that was
read from a file has no such URL, so it is kept in git instead. Files that the manifest does not
list, but that belong beside those it does, are kept as URL records in
``sourcedata/{name}.files.jsonl``.

Minting is recorded by ``datalad run``, with those as its inputs and ``sourcedata/{name}/`` as its
output, so ``datalad rerun`` mints the same source again from the same manifest.
"""

import dataclasses
import hashlib
import json
import logging
import pathlib
import re
import shlex
import subprocess

from ._capsule import NAME_RE, Capsule
from ._formats import FORMATS, Manifest, ManifestError, read_manifest
from ._git import commit
from ._manifest import ManifestFile, load_manifest
from ._mint import UNSUPPORTED_POLICIES, MintError, UnsupportedPolicy
from ._process import remove_tree, run, tool_environment
from ._records import Record, record_as_object, records_digest

__all__ = [
    "Source",
    "SourceError",
    "SourcePlan",
    "add_source",
    "mint_source",
    "needs_minting",
    "plan_source",
    "source_provenance",
    "write_manifest",
]

_log = logging.getLogger(__name__)

_SHA256_KEY_RE = re.compile(r"SHA256E?-s\d+--(?P<sha256>[0-9a-f]{64})(\..*)?")
_REPORTED = 5


class SourceError(ValueError):
    """Signal a source that is not described well enough to be minted."""


@dataclasses.dataclass(frozen=True)
class Source:
    """
    Describe a source of a capsule.

    Attributes
    ----------
    name : str
        What the source is called, which names ``sourcedata/{name}/``.
    manifest : str
        Where its manifest is kept: an http(s) URL, or the path of a file.
    format_name : str
        The manifest's format, one of ``FORMATS``.
    unsupported : {"error", "skip"}
        What to do about files that the manifest lists but that cannot be minted.
    url : str or None
        A page that describes the source, for the capsule's ``SourceDatasets``.
    version : str or None
        The version of the source that the manifest describes, if it has one.
    files : tuple[Record, ...]
        More files to mint beside those of the manifest, which does not list them. A Dandiset's
        ``dandiset.yaml`` is one.

    """

    name: str
    manifest: str
    format_name: str = "urls"
    unsupported: UnsupportedPolicy = "error"
    url: str | None = None
    version: str | None = None
    files: tuple[Record, ...] = ()

    def __post_init__(self) -> None:
        """
        Check that the source can be minted as described.

        Raises
        ------
        SourceError
            If its name, format or policy is not one the framework knows.

        """
        if not NAME_RE.fullmatch(self.name):
            message = f"A source's name must match {NAME_RE.pattern}, which {self.name!r} does not."
            raise SourceError(message)
        if self.format_name not in FORMATS:
            message = f"Unknown manifest format {self.format_name!r}. The formats are: {', '.join(FORMATS)}."
            raise SourceError(message)
        if self.unsupported not in UNSUPPORTED_POLICIES:
            message = f"`unsupported` must be one of {', '.join(UNSUPPORTED_POLICIES)}, not {self.unsupported!r}."
            raise SourceError(message)


@dataclasses.dataclass(frozen=True)
class SourcePlan:
    """
    Hold a source's manifest, read and checked, before anything is written.

    Attributes
    ----------
    source : Source
        The source.
    manifest_file : ManifestFile
        Its manifest, as it is stored.
    manifest : Manifest
        What the manifest and the source's extra files say, as URL records.

    """

    source: Source
    manifest_file: ManifestFile
    manifest: Manifest

    @property
    def path(self) -> str:
        """
        Locate the source, relative to the capsule.

        Returns
        -------
        str
            The path, ``sourcedata/{name}``.

        """
        return Capsule.source_path(self.source.name)

    @property
    def manifest_path(self) -> str:
        """
        Locate the source's manifest, relative to the capsule.

        Returns
        -------
        str
            The path, ``sourcedata/{name}.{suffix}``.

        """
        return Capsule.manifest_path(name=self.source.name, suffix=FORMATS[self.source.format_name].suffix)

    @property
    def files_path(self) -> str | None:
        """
        Locate the manifest of the source's extra files, relative to the capsule.

        Returns
        -------
        str or None
            The path, ``sourcedata/{name}.files.jsonl``, or ``None`` when the source has none.

        """
        return Capsule.files_path(self.source.name) if self.source.files else None

    @property
    def files_content(self) -> bytes | None:
        """
        Write the source's extra files as a ``urls`` manifest.

        Returns
        -------
        bytes or None
            The manifest, or ``None`` when the source has none.

        """
        if not self.source.files:
            return None
        lines = [json.dumps(record_as_object(record), sort_keys=True) for record in self.source.files]
        return "".join(f"{line}\n" for line in lines).encode()

    @property
    def inputs(self) -> list[str]:
        """
        List what the source is minted from, relative to the capsule.

        Returns
        -------
        list[str]
            The manifest, and the manifest of the source's extra files when it has any.

        """
        return [path for path in (self.manifest_path, self.files_path) if path is not None]

    @property
    def digest(self) -> str:
        """
        Digest what the manifest says about the content of the source's files.

        Returns
        -------
        str
            The digest (see ``records_digest``).

        """
        return records_digest(self.manifest.records)


def plan_source(*, source: Source, base: pathlib.Path | None = None) -> SourcePlan:
    """
    Load a source's manifest and check that the source can be minted from it.

    Parameters
    ----------
    source : Source
        The source.
    base : pathlib.Path or None, default=None
        The directory a relative manifest path is taken from, if not the current one.

    Returns
    -------
    SourcePlan
        The manifest, read and checked.

    Raises
    ------
    SourceError
        If the manifest cannot be read, lists nothing that can be minted, or lists files that
        cannot be minted and those are not skipped.

    """
    manifest_file = load_manifest(location=source.manifest, base=base)
    files = "".join(json.dumps(record_as_object(record)) + "\n" for record in source.files).encode()
    try:
        manifest = read_manifest(
            content=manifest_file.content,
            format_name=source.format_name,
            files=files if source.files else None,
        )
    except ManifestError as error:
        message = f"The manifest of source {source.name} ({source.manifest}) cannot be read. {error}"
        raise SourceError(message) from error
    if manifest.unsupported and source.unsupported == "error":
        examples = [f"{entry.path} ({entry.reason})" for entry in manifest.unsupported[:_REPORTED]]
        message = (
            f"{len(manifest.unsupported)} files of source {source.name} cannot be minted, such as: "
            f"{'; '.join(examples)}. Set `unsupported` to `skip` to leave them out."
        )
        raise SourceError(message)
    if not manifest.records:
        message = f"The manifest of source {source.name} ({source.manifest}) lists no file that can be minted."
        raise SourceError(message)
    return SourcePlan(source=source, manifest_file=manifest_file, manifest=manifest)


def source_provenance(plan: SourcePlan, /) -> dict:
    """
    Describe a source for the capsule's provenance.

    Parameters
    ----------
    plan : SourcePlan
        The source's manifest, read and checked.

    Returns
    -------
    dict
        Where the source and its manifest are in the capsule, where the manifest downloads from,
        and what it lists.

    """
    source, records = plan.source, plan.manifest.records
    sizes = [record.size for record in records]
    return {
        "name": source.name,
        "path": plan.path,
        "format": source.format_name,
        "manifest": plan.manifest_path,
        "manifest_url": plan.manifest_file.url,
        "manifest_sha256": hashlib.sha256(plan.manifest_file.content).hexdigest(),
        "files_manifest": plan.files_path,
        "url": source.url,
        "version": source.version,
        "number_of_files": len(records),
        # Unknown until the source is minted, when a record gives no size.
        "number_of_bytes": None if None in sizes else sum(size for size in sizes if size is not None),
        "number_skipped": len(plan.manifest.unsupported),
        "digest": plan.digest,
    }


def _tracked_content_is(*, capsule: Capsule, path: str, content: bytes) -> bool:
    target = capsule.path / path
    if target.is_symlink():
        key = run(command=["git", "annex", "lookupkey", "--", path], cwd=capsule.path, check=False).stdout.strip()
        match = _SHA256_KEY_RE.fullmatch(key)
        return match is not None and match["sha256"] == hashlib.sha256(content).hexdigest()
    return target.is_file() and target.read_bytes() == content


def _write_tracked(*, capsule: Capsule, path: str, content: bytes, url: str | None) -> bool:
    if _tracked_content_is(capsule=capsule, path=path, content=content):
        return False
    target = capsule.path / path
    target.parent.mkdir(parents=True, exist_ok=True)
    # An annexed manifest is a link into the annex, which must not be written through.
    target.unlink(missing_ok=True)
    target.write_bytes(content)
    if url is None:
        run(command=["git", "annex", "add", "--quiet", "--force-small", "--", path], cwd=capsule.path)
        return True
    run(command=["git", "annex", "add", "--quiet", "--force-large", "--", path], cwd=capsule.path)
    key = run(command=["git", "annex", "lookupkey", "--", path], cwd=capsule.path).stdout.strip()
    run(command=["git", "annex", "registerurl", key, url], cwd=capsule.path)
    return True


def write_manifest(*, capsule: Capsule, plan: SourcePlan) -> bool:
    """
    Store what a source is minted from in the capsule, staged, unless the capsule already holds it.

    Parameters
    ----------
    capsule : Capsule
        The capsule.
    plan : SourcePlan
        The source's manifest, read and checked.

    Returns
    -------
    bool
        Whether anything was written or removed, which leaves it for the caller to commit.

    """
    manifest_file = plan.manifest_file
    if manifest_file.url is None and not _tracked_content_is(
        capsule=capsule,
        path=plan.manifest_path,
        content=manifest_file.content,
    ):
        _log.info("%s was read from a file, so it is kept in git rather than annexed.", plan.manifest_path)
    changed = _write_tracked(
        capsule=capsule,
        path=plan.manifest_path,
        content=manifest_file.content,
        url=manifest_file.url,
    )
    files_content = plan.files_content
    files_path = Capsule.files_path(plan.source.name)
    if files_content is not None:
        changed |= _write_tracked(capsule=capsule, path=files_path, content=files_content, url=None)
    elif (capsule.path / files_path).exists():
        # The source no longer has extra files, so neither does the capsule.
        run(command=["git", "rm", "--quiet", "--force", "--", files_path], cwd=capsule.path)
        changed = True
    return changed


def _last_commit(*, capsule: Capsule, path: str) -> str | None:
    result = run(command=["git", "log", "-1", "--format=%H", "--", path], cwd=capsule.path, check=False)
    return result.stdout.strip() or None


def needs_minting(*, capsule: Capsule, plan: SourcePlan) -> bool:
    """
    Check whether a source has yet to be minted from the manifest that the capsule holds.

    A source is up to date when it was last committed after what it is minted from was.

    Parameters
    ----------
    capsule : Capsule
        The capsule, whose manifest is committed.
    plan : SourcePlan
        The source's manifest, read and checked.

    Returns
    -------
    bool
        Whether to mint the source.

    """
    directory = capsule.path / plan.path
    if not directory.is_dir() or not any(directory.iterdir()):
        return True
    source_commit = _last_commit(capsule=capsule, path=plan.path)
    if source_commit is None:
        return True
    # The manifest of extra files is looked at even when the source has none left, since removing
    # it is a change too.
    for path in (plan.manifest_path, Capsule.files_path(plan.source.name)):
        input_commit = _last_commit(capsule=capsule, path=path)
        if input_commit is None:
            if path == plan.manifest_path:
                return True
            continue
        is_ancestor = run(
            command=["git", "merge-base", "--is-ancestor", input_commit, source_commit],
            cwd=capsule.path,
            check=False,
        )
        if is_ancestor.returncode != 0:
            return True
    return False


def mint_source(*, capsule: Capsule, plan: SourcePlan, log_path: pathlib.Path | None = None) -> None:
    """
    Mint a source from its committed manifest, as a recorded run.

    Parameters
    ----------
    capsule : Capsule
        The capsule, whose manifest is committed.
    plan : SourcePlan
        The source's manifest, read and checked.
    log_path : pathlib.Path or None, default=None
        Where to write what the run printed, if anywhere.

    Raises
    ------
    MintError
        If the run fails, in which case the source is left as it was committed.

    """
    source = plan.source
    mint_command = ["generic-stamped-capsule", "mint", "--format", source.format_name]
    if source.unsupported != "error":
        mint_command += ["--unsupported", source.unsupported]
    if plan.files_path is not None:
        mint_command += ["--files", plan.files_path]
    mint_command += [plan.manifest_path, plan.path]
    command = [
        "datalad",
        "run",
        "--explicit",
        "--message",
        f"Mint {plan.path} from {plan.manifest_path}",
        *(argument for path in plan.inputs for argument in ("--input", path)),
        "--output",
        plan.path,
        shlex.join(mint_command),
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
    if log_path is not None:
        log_path.parent.mkdir(parents=True, exist_ok=True)
        log_path.write_text(result.stdout)
    if result.returncode == 0:
        return
    # What a failed run staged or left behind is not the source.
    run(command=["git", "reset", "--quiet", "--", plan.path], cwd=capsule.path, check=False)
    remove_tree(capsule.path / plan.path)
    if run(command=["git", "ls-files", "--", plan.path], cwd=capsule.path, check=False).stdout.strip():
        run(command=["git", "checkout", "--quiet", "--", plan.path], cwd=capsule.path, check=False)
    message = f"Source {source.name} could not be minted (exit code {result.returncode}).\n{result.stdout}"
    raise MintError(message)


def add_source(*, capsule: Capsule, source: Source, base: pathlib.Path | None = None) -> SourcePlan:
    """
    Give a capsule a source, or bring the one it has up to date with its manifest.

    Parameters
    ----------
    capsule : Capsule
        The capsule.
    source : Source
        The source.
    base : pathlib.Path or None, default=None
        The directory a relative manifest path is taken from, if not the current one.

    Returns
    -------
    SourcePlan
        The source's manifest, read and checked.

    """
    plan = plan_source(source=source, base=base)
    if write_manifest(capsule=capsule, plan=plan):
        commit(
            root=capsule.path,
            paths=[plan.manifest_path, Capsule.files_path(source.name)],
            message=f"Add the manifest of source {source.name}",
        )
    if needs_minting(capsule=capsule, plan=plan):
        mint_source(capsule=capsule, plan=plan)
    return plan
