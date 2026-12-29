"""
Write a gzipped copy of a file, the same for the same file, and keep a file under a size limit.

This is what the run record that gzips a capsule's results runs::

    generic-stamped-capsule gzip --limit 104857600 derivatives/validation.jsonl

A host such as GitHub serves a gzipped file as it is, rather than compressing it again for each
reader. The copy records neither the file's name nor a time, so the same file always gives the
same copy, and a rerun the same commit.
"""

import dataclasses
import gzip
import pathlib
import shutil

__all__ = [
    "GZIP_SUFFIX",
    "GzipResult",
    "SizeLimitError",
    "gzip_file",
]

GZIP_SUFFIX = ".gz"
_COMPRESS_LEVEL = 9


class SizeLimitError(RuntimeError):
    """Signal a file that is over a size limit, even gzipped."""


@dataclasses.dataclass(frozen=True)
class GzipResult:
    """
    Report a gzipped copy.

    Attributes
    ----------
    path : pathlib.Path
        The file.
    gzipped_path : pathlib.Path
        Its gzipped copy, beside it.
    size : int
        The size of the file, in bytes.
    gzipped_size : int
        The size of the copy, in bytes.
    kept : bool
        Whether the file is kept beside its copy, which it is unless it is over the size limit.

    """

    path: pathlib.Path
    gzipped_path: pathlib.Path
    size: int
    gzipped_size: int
    kept: bool


def gzip_file(*, path: pathlib.Path, size_limit_bytes: int | None = None) -> GzipResult:
    """
    Write a gzipped copy of a file beside it, the same for the same file.

    Parameters
    ----------
    path : pathlib.Path
        The file.
    size_limit_bytes : int or None, default=None
        The largest file to keep. A file over it is removed, and kept gzipped only.

    Returns
    -------
    GzipResult
        The copy, and whether the file was kept.

    Raises
    ------
    SizeLimitError
        If even the copy is over the size limit, which is then removed too.

    """
    gzipped_path = path.with_name(path.name + GZIP_SUFFIX)
    with (
        path.open("rb") as source,
        gzipped_path.open("wb") as raw,
        gzip.GzipFile(filename="", mode="wb", fileobj=raw, compresslevel=_COMPRESS_LEVEL, mtime=0) as copy,
    ):
        shutil.copyfileobj(source, copy)
    size, gzipped_size = path.stat().st_size, gzipped_path.stat().st_size
    if size_limit_bytes is not None and gzipped_size >= size_limit_bytes:
        gzipped_path.unlink()
        message = (
            f"{path} ({size} bytes, {gzipped_size} gzipped) is over the limit of {size_limit_bytes} bytes for a "
            "file, even gzipped."
        )
        raise SizeLimitError(message)
    kept = size_limit_bytes is None or size < size_limit_bytes
    if not kept:
        path.unlink()
    return GzipResult(path=path, gzipped_path=gzipped_path, size=size, gzipped_size=gzipped_size, kept=kept)
