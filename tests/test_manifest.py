import pathlib

import pytest

import generic_stamped_capsule

from .conftest import VERSION, VERSIONED_NAME, FileServer


def test_a_manifest_is_loaded_from_a_file(tmp_path: pathlib.Path) -> None:
    (tmp_path / "files.urls.jsonl").write_bytes(b"{}\n")

    manifest = generic_stamped_capsule.load_manifest(location="files.urls.jsonl", base=tmp_path)

    assert manifest == generic_stamped_capsule.ManifestFile(content=b"{}\n", url=None)


def test_a_manifest_that_is_downloaded_keeps_its_url(file_server: FileServer) -> None:
    url = file_server.url_of("participants.tsv")

    manifest = generic_stamped_capsule.load_manifest(location=url)

    assert manifest == generic_stamped_capsule.ManifestFile(content=file_server.files["participants.tsv"], url=url)


def test_a_manifest_of_a_versioned_bucket_keeps_the_url_of_its_version(file_server: FileServer) -> None:
    (file_server.directory / VERSIONED_NAME).write_bytes(b"{}\n")
    url = file_server.url_of(VERSIONED_NAME)

    manifest = generic_stamped_capsule.load_manifest(location=url)

    assert manifest.url == f"{url}?versionId={VERSION}"


@pytest.mark.parametrize("location", ["missing.urls.jsonl", "{server}/missing.urls.jsonl"])
def test_a_manifest_that_is_not_there_is_reported(
    tmp_path: pathlib.Path,
    file_server: FileServer,
    location: str,
) -> None:
    with pytest.raises(generic_stamped_capsule.ManifestNotFoundError):
        generic_stamped_capsule.load_manifest(location=location.format(server=file_server.url), base=tmp_path)
