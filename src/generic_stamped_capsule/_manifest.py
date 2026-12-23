"""Load a source's manifest from wherever it is kept, a URL or a file."""

import dataclasses
import pathlib
import time
import urllib.error
import urllib.parse
import urllib.request

__all__ = [
    "ManifestFile",
    "ManifestNotFoundError",
    "is_url",
    "load_manifest",
]

_TIMEOUT_SECONDS = 120
_RETRY_DELAYS = (2, 4, 8)
# What S3 answers with for an object of a versioned bucket, and for one of an unversioned bucket.
_S3_VERSION_HEADER = "x-amz-version-id"
_S3_NO_VERSION = "null"


class ManifestNotFoundError(RuntimeError):
    """Signal a manifest that could not be loaded from where it was said to be."""


@dataclasses.dataclass(frozen=True)
class ManifestFile:
    """
    Hold a manifest as it is stored.

    Attributes
    ----------
    content : bytes
        The manifest.
    url : str or None
        A URL that serves exactly this content, which git-annex records for it. For an object of a
        versioned S3 bucket, it is the URL of the version that was downloaded, which stays
        downloadable after the object changes. ``None`` for a manifest that was read from a file.

    """

    content: bytes
    url: str | None = None


def is_url(location: str, /) -> bool:
    """
    Tell a URL from a file path.

    Parameters
    ----------
    location : str
        Where a manifest or an image is kept.

    Returns
    -------
    bool
        Whether it is an http(s) URL.

    """
    return urllib.parse.urlsplit(location).scheme in {"http", "https"}


def _versioned(*, url: str, version: str | None) -> str:
    if not version or version == _S3_NO_VERSION:
        return url
    parsed = urllib.parse.urlsplit(url)
    query = urllib.parse.parse_qsl(parsed.query, keep_blank_values=True)
    if any(name == "versionId" for name, _ in query):
        return url
    query.append(("versionId", version))
    return urllib.parse.urlunsplit(parsed._replace(query=urllib.parse.urlencode(query)))


def _download(url: str, /) -> ManifestFile:
    for delay in (*_RETRY_DELAYS, None):
        try:
            with urllib.request.urlopen(url, timeout=_TIMEOUT_SECONDS) as response:  # noqa: S310
                content = response.read()
                version = response.headers.get(_S3_VERSION_HEADER)
        except urllib.error.HTTPError as error:
            if error.code < 500 or delay is None:
                message = f"Could not download {url}: HTTP {error.code} {error.reason}"
                raise ManifestNotFoundError(message) from error
        except (urllib.error.URLError, TimeoutError, ConnectionError) as error:
            if delay is None:
                message = f"Could not download {url}: {error}"
                raise ManifestNotFoundError(message) from error
        else:
            return ManifestFile(content=content, url=_versioned(url=url, version=version))
        time.sleep(delay)
    message = f"Could not download {url}."
    raise ManifestNotFoundError(message)


def load_manifest(*, location: str, base: pathlib.Path | None = None) -> ManifestFile:
    """
    Load a manifest from a URL or from a file.

    Parameters
    ----------
    location : str
        An http(s) URL, or the path of a file.
    base : pathlib.Path or None, default=None
        The directory a relative path is taken from, if not the current one.

    Returns
    -------
    ManifestFile
        The manifest, with the URL it downloads from when it was downloaded.

    Raises
    ------
    ManifestNotFoundError
        If the URL cannot be downloaded, or there is no such file.

    """
    if is_url(location):
        return _download(location)
    path = pathlib.Path(location)
    if base is not None and not path.is_absolute():
        path = base / path
    if not path.is_file():
        message = f"There is no manifest at {path}."
        raise ManifestNotFoundError(message)
    return ManifestFile(content=path.read_bytes())
