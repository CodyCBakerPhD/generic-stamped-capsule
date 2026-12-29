"""
Read a manifest of remote files, in whichever format an archive publishes it.

The framework's own format, ``urls``, is JSON Lines with one URL record per line (see
``_records``). Every other format is an adapter that turns an archive's own manifest into those
records, so that a capsule can keep the manifest exactly as the archive served it, as the tracked
input that its source is minted from. An adapter is all that a new archive needs.
"""

import collections.abc
import dataclasses
import json

from ._records import Record, RecordError, check_records, parse_record

__all__ = [
    "FORMATS",
    "Format",
    "Manifest",
    "ManifestError",
    "Unsupported",
    "read_manifest",
]

_DANDI_SHA256 = "dandi:sha2-256"
_DANDI_ZARR = "application/x-zarr"


class ManifestError(ValueError):
    """Signal a manifest that cannot be read in the format it was given as."""


@dataclasses.dataclass(frozen=True)
class Unsupported:
    """
    Name a file of a manifest that cannot be minted, and why.

    Attributes
    ----------
    path : str
        The file's path in the source.
    reason : str
        Why it cannot be one annexed file with a URL.

    """

    path: str
    reason: str


@dataclasses.dataclass(frozen=True)
class Manifest:
    """
    Hold what a manifest says, as URL records.

    Attributes
    ----------
    records : list[Record]
        The files that can be minted, in the manifest's order.
    unsupported : list[Unsupported]
        The files that cannot.

    """

    records: list[Record]
    unsupported: list[Unsupported]


@dataclasses.dataclass(frozen=True)
class Format:
    """
    Describe a manifest format.

    Attributes
    ----------
    name : str
        What a source names the format by.
    suffix : str
        What a capsule names the manifest by, after the source's name: ``sourcedata/{name}.{suffix}``.
    description : str
        What the format is.
    read : collections.abc.Callable[[bytes], Manifest]
        Reads a manifest's content into records.

    """

    name: str
    suffix: str
    description: str
    read: collections.abc.Callable[[bytes], Manifest]


def _read_urls(content: bytes, /) -> Manifest:
    records = []
    for number, line in enumerate(content.decode().splitlines(), start=1):
        if not line.strip():
            continue
        try:
            records.append(parse_record(json.loads(line)))
        except (json.JSONDecodeError, RecordError) as error:
            message = f"Line {number}: {error}"
            raise ManifestError(message) from error
    return Manifest(records=records, unsupported=[])


def _is_api_download(url: str, /) -> bool:
    # The API's download URL redirects to the object's own URL, which is the one to stream from.
    return url.rstrip("/").endswith("/download")


def _read_dandi(content: bytes, /) -> Manifest:
    try:
        assets = json.loads(content)
    except json.JSONDecodeError as error:
        message = f"Not JSON: {error}"
        raise ManifestError(message) from error
    if not isinstance(assets, list):
        message = "A DANDI manifest (assets.jsonld) is a JSON array of assets."
        raise ManifestError(message)

    records, unsupported = [], []
    for index, asset in enumerate(assets):
        if not isinstance(asset, dict) or not isinstance(asset.get("path"), str):
            message = f"Asset {index} has no path."
            raise ManifestError(message)
        path = asset["path"]
        urls = [url for url in asset.get("contentUrl") or [] if isinstance(url, str)]
        if asset.get("encodingFormat") == _DANDI_ZARR or any(url.endswith("/") and "/zarr/" in url for url in urls):
            unsupported.append(Unsupported(path=path, reason="a Zarr asset is a directory of objects, not one file"))
            continue
        if not urls:
            unsupported.append(Unsupported(path=path, reason="the asset has no contentUrl"))
            continue
        direct = [url for url in urls if not _is_api_download(url)]
        try:
            record = parse_record(
                {
                    "path": path,
                    "urls": direct or urls,
                    "size": asset.get("contentSize"),
                    "sha256": (asset.get("digest") or {}).get(_DANDI_SHA256),
                },
            )
        except RecordError as error:
            message = f"Asset {index}: {error}"
            raise ManifestError(message) from error
        records.append(record)
    return Manifest(records=records, unsupported=unsupported)


FORMATS = {
    "urls": Format(
        name="urls",
        suffix="urls.jsonl",
        description=(
            "JSON Lines, one file per line: `path`, `url` (or `urls`), and optionally `size` and one of "
            "`sha256`, `sha512`, `sha1` or `md5`."
        ),
        read=_read_urls,
    ),
    "dandi": Format(
        name="dandi",
        suffix="assets.jsonld",
        description="The `assets.jsonld` manifest of a Dandiset version, as a DANDI archive's bucket serves it.",
        read=_read_dandi,
    ),
}


def read_manifest(*, content: bytes, format_name: str, files: bytes | None = None) -> Manifest:
    """
    Read a manifest into URL records, and check that they make one tree of files.

    Parameters
    ----------
    content : bytes
        The manifest, as it is stored.
    format_name : str
        The format it is in, one of ``FORMATS``.
    files : bytes or None, default=None
        More files to put beside those of the manifest, as a ``urls`` manifest. A Dandiset's
        ``dandiset.yaml`` is one, which its ``assets.jsonld`` does not list.

    Returns
    -------
    Manifest
        Its records, and the files it lists that cannot be minted.

    Raises
    ------
    ManifestError
        If the format is unknown, the manifest cannot be read in it, or its records clash.

    """
    if format_name not in FORMATS:
        message = f"Unknown manifest format {format_name!r}. The formats are: {', '.join(FORMATS)}."
        raise ManifestError(message)
    manifest = FORMATS[format_name].read(content)
    if files is not None:
        manifest = Manifest(records=[*manifest.records, *_read_urls(files).records], unsupported=manifest.unsupported)
    try:
        check_records(manifest.records)
    except RecordError as error:
        raise ManifestError(str(error)) from error
    return manifest
