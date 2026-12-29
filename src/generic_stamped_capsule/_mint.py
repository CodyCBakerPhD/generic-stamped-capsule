r"""
Mint a source: a tree of annexed files that each know their URL, and whose content stays remote.

This is the first of a capsule's two operations, and what its ``[DATALAD RUNCMD]`` record runs::

    generic-stamped-capsule mint --format FORMAT [--files sourcedata/NAME.files.jsonl] \
        sourcedata/NAME.SUFFIX sourcedata/NAME

It reads the manifest and registers every file with ``datalad addurls``. A file whose manifest
gives a digest gets the git-annex key of that digest, without any request. A file without one gets
a key made from its URL, for which git-annex asks the server for the file's size. Either way no
content is downloaded, and the files are left staged, so that ``datalad run`` saves them in the
run's own commit.

datalad-fuse later reads each file's URLs from git-annex, and serves its content on demand.
"""

import collections
import dataclasses
import json
import os
import pathlib
import shlex
import tempfile
import typing
import urllib.error
import urllib.request

from ._formats import read_manifest
from ._git import repository_root
from ._process import CommandError, remove_tree, run
from ._records import DIGEST_BACKENDS, Record

__all__ = [
    "UNSUPPORTED_POLICIES",
    "MintError",
    "MintResult",
    "mint",
]

UnsupportedPolicy = typing.Literal["error", "skip"]
UNSUPPORTED_POLICIES: tuple[UnsupportedPolicy, ...] = typing.get_args(UnsupportedPolicy)

_PROBE_TIMEOUT_SECONDS = 60
_REPORTED = 5


class MintError(RuntimeError):
    """Signal a source that could not be minted whole."""


@dataclasses.dataclass(frozen=True)
class MintResult:
    """
    Report what minting a source registered.

    Attributes
    ----------
    files : int
        How many files were registered with their URLs.
    bytes : int
        Their total size, which was not downloaded.
    by_backend : dict[str, int]
        How many files got a key of each git-annex backend.
    skipped : list[str]
        The paths that the manifest lists but that cannot be minted, when those are skipped.

    """

    files: int
    bytes: int
    by_backend: dict[str, int]
    skipped: list[str]


def _probe_size(url: str, /) -> int:
    request = urllib.request.Request(url, method="HEAD")  # noqa: S310
    try:
        with urllib.request.urlopen(request, timeout=_PROBE_TIMEOUT_SECONDS) as response:  # noqa: S310
            length = response.headers.get("Content-Length")
    except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
        message = f"Could not ask {url} for its size, which its key needs: {error}"
        raise MintError(message) from error
    if length is None or not length.isdigit():
        message = f"{url} does not say its size, which its key needs. Give `size` in its record."
        raise MintError(message)
    return int(length)


def _addurls(*, root: pathlib.Path, target: str, records: list[Record], key: str | None) -> None:
    rows = [
        {"path": record.path, "url": record.url, "size": str(record.size), "digest": record.digest or ""}
        for record in records
    ]
    with tempfile.TemporaryDirectory() as scratch:
        rows_file = pathlib.Path(scratch) / "records.json"
        rows_file.write_text(json.dumps(rows))
        # `--fast` makes a key from the URL, and `--key` one from the digest. Neither downloads.
        how = ["--fast"] if key is None else ["--key", key]
        command = [
            "datalad",
            "addurls",
            "-d",
            str(root),
            "--nosave",
            "--exclude-autometa",
            ".*",
            *how,
            str(rows_file),
            "{url}",
            # Braces in the source's own path are not fields of a record.
            f"{target.replace('{', '{{').replace('}', '}}')}/{{path}}",
        ]
        try:
            run(command=command, cwd=root)
        except CommandError as error:
            message = f"`{shlex.join(command[:2])}` could not register every file.\n{error}"
            raise MintError(message) from error


def _register_other_urls(*, root: pathlib.Path, target: str, records: list[Record]) -> None:
    several = [record for record in records if len(record.urls) > 1]
    if not several:
        return
    paths = "".join(f"{target}/{record.path}\n" for record in several)
    keys = run(command=["git", "annex", "lookupkey", "--batch"], cwd=root, stdin=paths).stdout.splitlines()
    lines = "".join(f"{key} {url}\n" for key, record in zip(keys, several, strict=True) for url in record.urls[1:])
    run(command=["git", "annex", "registerurl", "--batch"], cwd=root, stdin=lines)


def _registered(*, root: pathlib.Path, target: str) -> dict[str, tuple[str, int]]:
    found = run(
        command=["git", "annex", "find", "--in=web", "--format=${file}\\t${backend}\\t${bytesize}\\n", "--", target],
        cwd=root,
    )
    registered = {}
    for line in found.stdout.splitlines():
        path, backend, size = line.split("\t")
        registered[path] = (backend, int(size) if size.isdigit() else 0)
    return registered


def mint(
    *,
    manifest_path: pathlib.Path,
    directory: pathlib.Path,
    format_name: str = "urls",
    unsupported: UnsupportedPolicy = "error",
    files_path: pathlib.Path | None = None,
) -> MintResult:
    """
    Mint a source from its manifest, replacing what the directory held.

    Parameters
    ----------
    manifest_path : pathlib.Path
        The manifest, a file of the capsule.
    directory : pathlib.Path
        Where to mint the source, a directory of the capsule.
    format_name : str, default="urls"
        The manifest's format, one of ``FORMATS``.
    unsupported : {"error", "skip"}, default="error"
        What to do about files that the manifest lists but that cannot be minted, such as a Zarr
        asset: fail, or leave them out and name them in the result.
    files_path : pathlib.Path or None, default=None
        A ``urls`` manifest of more files to mint beside those of the manifest, if any.

    Returns
    -------
    MintResult
        What was registered.

    Raises
    ------
    MintError
        If the manifest's content is not present, it lists nothing that can be minted, it lists
        files that cannot be minted and those are not skipped, or a file did not get its URL.

    """
    for path in filter(None, (manifest_path, files_path)):
        if not path.is_file():
            message = f"The content of {path} is not present. `datalad get` it first."
            raise MintError(message)
    manifest = read_manifest(
        content=manifest_path.read_bytes(),
        format_name=format_name,
        files=files_path.read_bytes() if files_path is not None else None,
    )
    if manifest.unsupported and unsupported == "error":
        examples = [f"{entry.path} ({entry.reason})" for entry in manifest.unsupported[:_REPORTED]]
        message = f"{len(manifest.unsupported)} files cannot be minted, such as: {'; '.join(examples)}."
        raise MintError(message)
    if not manifest.records:
        message = f"{manifest_path} lists no file that can be minted."
        raise MintError(message)

    directory = pathlib.Path(os.path.abspath(directory))  # noqa: PTH100
    directory.parent.mkdir(parents=True, exist_ok=True)
    root = repository_root(directory.parent)
    target = directory.relative_to(root).as_posix()
    remove_tree(directory)

    by_algorithm: dict[str | None, list[Record]] = collections.defaultdict(list)
    for record in manifest.records:
        if record.algorithm is not None and record.size is None:
            # A key of a digest also names the size, which datalad-fuse reads from it.
            by_algorithm[record.algorithm].append(dataclasses.replace(record, size=_probe_size(record.url)))
        else:
            by_algorithm[record.algorithm].append(record)
    for algorithm, records in by_algorithm.items():
        # `et:` gives the key the file's extension, as the capsule's backend (SHA256E) does.
        key = None if algorithm is None else f"et:{DIGEST_BACKENDS[algorithm]}-s{{size}}--{{digest}}"
        _addurls(root=root, target=target, records=records, key=key)
    _register_other_urls(root=root, target=target, records=manifest.records)

    registered = _registered(root=root, target=target)
    missing = [record.path for record in manifest.records if f"{target}/{record.path}" not in registered]
    if missing:
        message = (
            f"{len(missing)} of {len(manifest.records)} files did not get their URL, such as {missing[:_REPORTED]}."
        )
        raise MintError(message)
    return MintResult(
        files=len(registered),
        bytes=sum(size for _, size in registered.values()),
        by_backend=dict(collections.Counter(backend for backend, _ in registered.values())),
        skipped=[entry.path for entry in manifest.unsupported],
    )
