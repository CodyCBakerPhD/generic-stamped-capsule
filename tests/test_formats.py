import json

import pytest

import generic_stamped_capsule

SHA256 = "8d1e87886816241d34c0ca248fc564d325c3aae1a35d0b22e01900ab1bd1a442"
API_URL = "https://api.dandiarchive.org/api/assets/a5ad932b-b893-4522-b989-8f406d78e4e0/download/"
BLOB_URL = "https://dandiarchive.s3.amazonaws.com/blobs/063/b97/063b9771-b0c0-4b84-8b7d-fb52929b3087"
ZARR_URL = "https://dandiarchive.s3.amazonaws.com/zarr/2a5d2a54-6c5e-4d1f-9a0e-1d2c3b4a5f60/"


def _asset(**fields: object) -> dict:
    return {
        "path": "sub-01/sub-01_ecephys.nwb",
        "contentSize": 796920,
        "contentUrl": [API_URL, BLOB_URL],
        "digest": {"dandi:dandi-etag": "0ad86bddb4a52602f21bdf403af5462c-1", "dandi:sha2-256": SHA256},
        "encodingFormat": "application/x-nwb",
        **fields,
    }


def _read_dandi(*assets: dict) -> generic_stamped_capsule.Manifest:
    return generic_stamped_capsule.read_manifest(content=json.dumps(list(assets)).encode(), format_name="dandi")


def test_every_format_names_its_manifest() -> None:
    suffixes = {name: manifest_format.suffix for name, manifest_format in generic_stamped_capsule.FORMATS.items()}

    assert suffixes == {"urls": "urls.jsonl", "dandi": "assets.jsonld"}


def test_urls_are_read_one_record_per_line() -> None:
    lines = [
        json.dumps({"path": "a.nwb", "url": "https://example.org/a.nwb", "size": 3, "sha256": SHA256}),
        "",
        json.dumps({"path": "b.nwb", "urls": ["https://example.org/b.nwb", "https://mirror.example.org/b.nwb"]}),
    ]

    manifest = generic_stamped_capsule.read_manifest(content="\n".join(lines).encode(), format_name="urls")

    assert [record.path for record in manifest.records] == ["a.nwb", "b.nwb"]
    assert manifest.records[1].urls == ("https://example.org/b.nwb", "https://mirror.example.org/b.nwb")
    assert manifest.unsupported == []


@pytest.mark.parametrize(
    ("line", "reported"),
    [
        ("not json", "Line 2"),
        (json.dumps({"path": "../b.nwb", "url": "https://example.org/b.nwb"}), "Line 2"),
        (json.dumps(["b.nwb"]), "Line 2"),
    ],
)
def test_a_line_that_cannot_be_read_is_named(line: str, reported: str) -> None:
    content = "\n".join([json.dumps({"path": "a.nwb", "url": "https://example.org/a.nwb"}), line]).encode()

    with pytest.raises(generic_stamped_capsule.ManifestError, match=reported):
        generic_stamped_capsule.read_manifest(content=content, format_name="urls")


def test_records_that_clash_are_refused() -> None:
    line = json.dumps({"path": "a.nwb", "url": "https://example.org/a.nwb"})

    with pytest.raises(generic_stamped_capsule.ManifestError, match="more than once"):
        generic_stamped_capsule.read_manifest(content=f"{line}\n{line}\n".encode(), format_name="urls")


def test_an_unknown_format_is_refused() -> None:
    with pytest.raises(generic_stamped_capsule.ManifestError, match="Unknown manifest format"):
        generic_stamped_capsule.read_manifest(content=b"", format_name="bids")


def test_a_dandi_asset_becomes_a_record_of_its_blob() -> None:
    manifest = _read_dandi(_asset())

    assert manifest.records == [
        generic_stamped_capsule.Record(
            path="sub-01/sub-01_ecephys.nwb",
            urls=(BLOB_URL,),
            size=796920,
            algorithm="sha256",
            digest=SHA256,
        ),
    ]
    assert manifest.unsupported == []


def test_a_dandi_asset_served_only_by_the_api_keeps_that_url() -> None:
    manifest = _read_dandi(_asset(contentUrl=[API_URL]))

    assert manifest.records[0].urls == (API_URL,)


def test_a_dandi_asset_without_a_sha256_is_minted_by_its_url() -> None:
    manifest = _read_dandi(_asset(digest={"dandi:dandi-etag": "0ad86bddb4a52602f21bdf403af5462c-1"}))

    assert (manifest.records[0].algorithm, manifest.records[0].digest) == (None, None)
    assert manifest.records[0].size == 796920


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        ({"contentUrl": [API_URL, ZARR_URL], "encodingFormat": "application/x-zarr"}, "Zarr"),
        ({"contentUrl": [API_URL, ZARR_URL], "encodingFormat": None}, "Zarr"),
        ({"contentUrl": []}, "no contentUrl"),
        ({"contentUrl": None}, "no contentUrl"),
    ],
)
def test_a_dandi_asset_that_is_not_one_file_is_unsupported(fields: dict, reason: str) -> None:
    manifest = _read_dandi(_asset(), _asset(path="sub-02/sub-02_ecephys.nwb.zarr", **fields))

    assert [record.path for record in manifest.records] == ["sub-01/sub-01_ecephys.nwb"]
    assert [entry.path for entry in manifest.unsupported] == ["sub-02/sub-02_ecephys.nwb.zarr"]
    assert reason in manifest.unsupported[0].reason


@pytest.mark.parametrize(
    "content",
    [
        b"not json",
        json.dumps({"path": "a.nwb"}).encode(),
        json.dumps([{"contentUrl": [BLOB_URL]}]).encode(),
        json.dumps([_asset(path="../a.nwb")]).encode(),
    ],
)
def test_a_dandi_manifest_that_cannot_be_read_is_refused(content: bytes) -> None:
    with pytest.raises(generic_stamped_capsule.ManifestError):
        generic_stamped_capsule.read_manifest(content=content, format_name="dandi")


def test_more_files_are_read_beside_those_of_the_manifest() -> None:
    files = json.dumps({"path": "dandiset.yaml", "url": "https://example.org/dandiset.yaml"}).encode()

    manifest = generic_stamped_capsule.read_manifest(
        content=json.dumps([_asset()]).encode(),
        format_name="dandi",
        files=files,
    )

    assert [record.path for record in manifest.records] == ["sub-01/sub-01_ecephys.nwb", "dandiset.yaml"]


def test_a_file_that_the_manifest_already_lists_is_refused() -> None:
    files = json.dumps({"path": "sub-01/sub-01_ecephys.nwb", "url": "https://example.org/other.nwb"}).encode()

    with pytest.raises(generic_stamped_capsule.ManifestError, match="more than once"):
        generic_stamped_capsule.read_manifest(content=json.dumps([_asset()]).encode(), format_name="dandi", files=files)
