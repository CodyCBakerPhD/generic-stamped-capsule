"""
Describe remote files as URL records, the one thing a source is made from.

A record names a file by the path it takes in the source, and by one or more http(s) URLs that
serve its content. It may give the file's size and one digest of its content. Nothing else about an
archive is assumed, so any content that is served over the web can be a source.

A record with a size and a digest is minted under a git-annex key made from them, without any
request. A record without a digest is minted under a key made from its URL, and git-annex asks the
server for its size.
"""

import collections
import dataclasses
import hashlib
import pathlib
import string
import urllib.parse

__all__ = [
    "DIGEST_BACKENDS",
    "Record",
    "RecordError",
    "check_records",
    "parse_record",
    "record_as_object",
    "records_digest",
]

# The digests a record may give, and the git-annex backend that keys content by each.
DIGEST_BACKENDS = {"sha256": "SHA256", "sha512": "SHA512", "sha1": "SHA1", "md5": "MD5"}
_DIGEST_LENGTHS = {"sha256": 64, "sha512": 128, "sha1": 40, "md5": 32}
_URL_SCHEMES = ("http", "https")
_REPORTED = 5


class RecordError(ValueError):
    """Signal a record, or a set of records, that cannot be minted."""


@dataclasses.dataclass(frozen=True)
class Record:
    """
    Describe one remote file.

    Attributes
    ----------
    path : str
        Where the file goes in the source, as a relative POSIX path.
    urls : tuple[str, ...]
        The http(s) URLs that serve its content, the preferred one first.
    size : int or None
        Its size in bytes, if known.
    algorithm : str or None
        The algorithm of ``digest``, one of ``DIGEST_BACKENDS``, if a digest is known.
    digest : str or None
        The digest of its content, as lowercase hexadecimal, if known.

    """

    path: str
    urls: tuple[str, ...]
    size: int | None = None
    algorithm: str | None = None
    digest: str | None = None

    @property
    def url(self) -> str:
        """
        Name the preferred URL.

        Returns
        -------
        str
            The first of the record's URLs.

        """
        return self.urls[0]


def _check_path(path: object, /) -> str:
    if not isinstance(path, str) or not path:
        message = f"A record's path must be a non-empty string, not {path!r}."
        raise RecordError(message)
    if any(character in path for character in "\n\r\t\0\\"):
        message = f"The path {path!r} holds a control character or a backslash."
        raise RecordError(message)
    # An empty part would also read as `//`, which `datalad addurls` takes for a subdataset boundary.
    parts = path.split("/")
    if any(part in {"", ".", "..", ".git"} for part in parts):
        message = f"The path {path!r} must be relative, without empty, `.`, `..` or `.git` parts."
        raise RecordError(message)
    return path


def _check_url(url: object, /) -> str:
    if not isinstance(url, str) or any(character in url for character in string.whitespace):
        message = f"A record's URL must be a string without whitespace, not {url!r}."
        raise RecordError(message)
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme not in _URL_SCHEMES or not parsed.netloc:
        message = f"The URL {url!r} is not an http(s) URL, which is all that datalad-fuse streams."
        raise RecordError(message)
    return url


def _check_size(size: object, /) -> int | None:
    if size is None:
        return None
    if isinstance(size, str) and size.isdigit():
        return int(size)
    if isinstance(size, bool) or not isinstance(size, int) or size < 0:
        message = f"A record's size must be a whole number of bytes, not {size!r}."
        raise RecordError(message)
    return size


def parse_record(raw: object, /) -> Record:
    """
    Read one record from the object that a manifest holds for it.

    Parameters
    ----------
    raw : object
        A mapping with ``path``, with ``url`` or ``urls``, and optionally with ``size`` and one of
        the digests of ``DIGEST_BACKENDS``. Other keys are left alone.

    Returns
    -------
    Record
        The record.

    Raises
    ------
    RecordError
        If the object is not a mapping, or gives a path, URL, size or digest that cannot be used.

    """
    if not isinstance(raw, dict):
        message = f"A record must be an object, not {raw!r}."
        raise RecordError(message)
    path = _check_path(raw.get("path"))
    if ("url" in raw) == ("urls" in raw):
        message = f"The record of {path!r} must give either `url` or `urls`."
        raise RecordError(message)
    given = [raw["url"]] if "url" in raw else raw["urls"]
    if not isinstance(given, list) or not given:
        message = f"The record of {path!r} must give at least one URL."
        raise RecordError(message)
    urls = tuple(_check_url(url) for url in given)

    algorithms = [name for name in DIGEST_BACKENDS if raw.get(name) is not None]
    if len(algorithms) > 1:
        message = f"The record of {path!r} gives several digests ({', '.join(algorithms)}). Give one."
        raise RecordError(message)
    algorithm = algorithms[0] if algorithms else None
    digest = None
    if algorithm is not None:
        digest = raw[algorithm]
        expected = _DIGEST_LENGTHS[algorithm]
        if not isinstance(digest, str) or len(digest) != expected or set(digest) - set("0123456789abcdef"):
            message = f"The {algorithm} of {path!r} must be {expected} lowercase hexadecimal digits, not {digest!r}."
            raise RecordError(message)
    return Record(path=path, urls=urls, size=_check_size(raw.get("size")), algorithm=algorithm, digest=digest)


def record_as_object(record: Record, /) -> dict:
    """
    Write a record as the object that a ``urls`` manifest holds for it.

    Parameters
    ----------
    record : Record
        The record.

    Returns
    -------
    dict
        What ``parse_record`` reads back as the same record.

    """
    raw: dict = {"path": record.path}
    if len(record.urls) == 1:
        raw["url"] = record.url
    else:
        raw["urls"] = list(record.urls)
    if record.size is not None:
        raw["size"] = record.size
    if record.algorithm is not None:
        raw[record.algorithm] = record.digest
    return raw


def check_records(records: list[Record], /) -> None:
    """
    Check that a set of records makes one tree of files.

    Parameters
    ----------
    records : list[Record]
        The records of one source.

    Raises
    ------
    RecordError
        If two records share a path, or one record's path is a directory of another's.

    """
    counts = collections.Counter(record.path for record in records)
    duplicates = sorted(path for path, count in counts.items() if count > 1)
    if duplicates:
        message = f"{len(duplicates)} paths are given more than once, such as {duplicates[:_REPORTED]}."
        raise RecordError(message)
    directories = {str(parent) for path in counts for parent in pathlib.PurePosixPath(path).parents}
    clashes = sorted(set(counts) & directories)
    if clashes:
        message = f"{len(clashes)} paths are both a file and a directory, such as {clashes[:_REPORTED]}."
        raise RecordError(message)


def records_digest(records: list[Record], /) -> str:
    """
    Digest what a set of records says about the content of its files.

    A file is identified by its path, its size and its digest, or by its preferred URL when it has
    no digest. So a change of URL alone, for content that a digest already identifies, is not a
    change of the source.

    Parameters
    ----------
    records : list[Record]
        The records of one source.

    Returns
    -------
    str
        The SHA-256 of those identities, sorted by path, as hexadecimal.

    """
    lines = sorted(
        "\t".join(
            [
                record.path,
                "" if record.size is None else str(record.size),
                f"{record.algorithm}:{record.digest}" if record.algorithm else record.url,
            ],
        )
        for record in records
    )
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()
