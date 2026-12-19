import hashlib
import json
import pathlib

import pytest

import generic_stamped_capsule

from .conftest import VERSION, VERSIONED_NAME, FileServer, git

pytestmark = pytest.mark.datalad


def _write_manifest(*, path: pathlib.Path, records: list[dict]) -> pathlib.Path:
    path.write_text("".join(json.dumps(record) + "\n" for record in records))
    return path


@pytest.fixture
def capsule(tmp_path: pathlib.Path) -> generic_stamped_capsule.Capsule:
    return generic_stamped_capsule.create_capsule(path=tmp_path / "capsule")


def test_a_source_is_minted_without_downloading_anything(
    tmp_path: pathlib.Path,
    capsule: generic_stamped_capsule.Capsule,
    file_server: FileServer,
) -> None:
    manifest = _write_manifest(
        path=tmp_path / "files.urls.jsonl",
        records=[file_server.record(path) for path in file_server.files],
    )

    plan = generic_stamped_capsule.add_source(
        capsule=capsule,
        source=generic_stamped_capsule.Source(name="files", manifest=str(manifest)),
    )

    assert plan.path == "sourcedata/files"
    assert plan.manifest_path == "sourcedata/files.urls.jsonl"
    for path, content in file_server.files.items():
        link = capsule.path / "sourcedata" / "files" / path
        assert link.is_symlink()
        assert not link.exists()
        key = git(capsule.path, "annex", "lookupkey", "--", f"sourcedata/files/{path}").strip()
        assert key.startswith(f"SHA256E-s{len(content)}--{hashlib.sha256(content).hexdigest()}")
        assert file_server.url_of(path) in git(capsule.path, "annex", "whereis", "--", f"sourcedata/files/{path}")
    assert git(capsule.path, "annex", "find", "--in=here").strip() == ""
    assert git(capsule.path, "status", "--porcelain") == ""


def test_minting_is_a_recorded_run_of_the_manifest(
    tmp_path: pathlib.Path,
    capsule: generic_stamped_capsule.Capsule,
    file_server: FileServer,
) -> None:
    manifest = _write_manifest(path=tmp_path / "files.urls.jsonl", records=[file_server.record("participants.tsv")])

    generic_stamped_capsule.add_source(
        capsule=capsule,
        source=generic_stamped_capsule.Source(name="files", manifest=str(manifest)),
    )

    subjects = git(capsule.path, "log", "--format=%s").splitlines()
    assert subjects == [
        "[DATALAD RUNCMD] Mint sourcedata/files from sourcedata/files.urls.jsonl",
        "Add the manifest of source files",
        "Start the capsule",
    ]
    record = json.loads(
        git(capsule.path, "log", "-1", "--format=%B").split("=== Do not change lines below ===")[1].split("^^^")[0],
    )
    assert record["cmd"] == "generic-stamped-capsule mint --format urls sourcedata/files.urls.jsonl sourcedata/files"
    assert record["inputs"] == ["sourcedata/files.urls.jsonl"]
    assert record["outputs"] == ["sourcedata/files"]
    assert record["exit"] == 0


def test_a_file_without_a_digest_gets_a_key_of_its_url_and_its_size(
    tmp_path: pathlib.Path,
    capsule: generic_stamped_capsule.Capsule,
    file_server: FileServer,
) -> None:
    path = "sub-01/sub-01_recording.dat"
    records = [file_server.record(path, digest=False, size=False), file_server.record("participants.tsv")]
    manifest = _write_manifest(path=tmp_path / "files.urls.jsonl", records=records)

    generic_stamped_capsule.add_source(
        capsule=capsule,
        source=generic_stamped_capsule.Source(name="files", manifest=str(manifest)),
    )

    key = git(capsule.path, "annex", "lookupkey", "--", f"sourcedata/files/{path}").strip()
    assert key.startswith(f"VURL-s{len(file_server.files[path])}--")
    assert not (capsule.path / "sourcedata" / "files" / path).exists()
    assert git(capsule.path, "annex", "lookupkey", "--", "sourcedata/files/participants.tsv").startswith("SHA256E-")


def test_a_digest_without_a_size_asks_the_server_for_it(
    tmp_path: pathlib.Path,
    capsule: generic_stamped_capsule.Capsule,
    file_server: FileServer,
) -> None:
    path = "sub-02/sub-02_recording.dat"
    manifest = _write_manifest(path=tmp_path / "files.urls.jsonl", records=[file_server.record(path, size=False)])

    generic_stamped_capsule.add_source(
        capsule=capsule,
        source=generic_stamped_capsule.Source(name="files", manifest=str(manifest)),
    )

    content = file_server.files[path]
    key = git(capsule.path, "annex", "lookupkey", "--", f"sourcedata/files/{path}").strip()
    assert key == f"SHA256E-s{len(content)}--{hashlib.sha256(content).hexdigest()}.dat"


def test_every_url_of_a_file_is_registered(
    tmp_path: pathlib.Path,
    capsule: generic_stamped_capsule.Capsule,
    file_server: FileServer,
) -> None:
    record = file_server.record("participants.tsv")
    mirror = f"{file_server.url}/./participants.tsv"
    record["urls"] = [record.pop("url"), mirror]
    manifest = _write_manifest(path=tmp_path / "files.urls.jsonl", records=[record])

    generic_stamped_capsule.add_source(
        capsule=capsule,
        source=generic_stamped_capsule.Source(name="files", manifest=str(manifest)),
    )

    whereis = git(capsule.path, "annex", "whereis", "--", "sourcedata/files/participants.tsv")
    assert file_server.url_of("participants.tsv") in whereis
    assert mirror in whereis


def test_a_manifest_read_from_a_file_is_kept_in_git(
    tmp_path: pathlib.Path,
    capsule: generic_stamped_capsule.Capsule,
    file_server: FileServer,
) -> None:
    manifest = _write_manifest(path=tmp_path / "files.urls.jsonl", records=[file_server.record("participants.tsv")])

    generic_stamped_capsule.add_source(
        capsule=capsule,
        source=generic_stamped_capsule.Source(name="files", manifest=str(manifest)),
    )

    stored = capsule.path / "sourcedata" / "files.urls.jsonl"
    assert not stored.is_symlink()
    assert stored.read_bytes() == manifest.read_bytes()


def test_a_downloaded_manifest_is_annexed_with_the_url_of_its_version(
    capsule: generic_stamped_capsule.Capsule,
    file_server: FileServer,
) -> None:
    _write_manifest(path=file_server.directory / VERSIONED_NAME, records=[file_server.record("participants.tsv")])
    url = file_server.url_of(VERSIONED_NAME)

    plan = generic_stamped_capsule.add_source(
        capsule=capsule,
        source=generic_stamped_capsule.Source(name="files", manifest=url),
    )

    assert (capsule.path / plan.manifest_path).is_symlink()
    assert f"{url}?versionId={VERSION}" in git(capsule.path, "annex", "whereis", "--", plan.manifest_path)
    assert generic_stamped_capsule.source_provenance(plan)["manifest_url"] == f"{url}?versionId={VERSION}"


def test_a_source_is_minted_again_only_when_its_manifest_changes(
    tmp_path: pathlib.Path,
    capsule: generic_stamped_capsule.Capsule,
    file_server: FileServer,
) -> None:
    source = generic_stamped_capsule.Source(name="files", manifest=str(tmp_path / "files.urls.jsonl"))
    both = [file_server.record("participants.tsv"), file_server.record("sub-01/sub-01_notes.txt")]
    _write_manifest(path=tmp_path / "files.urls.jsonl", records=both)
    generic_stamped_capsule.add_source(capsule=capsule, source=source)
    minted_once = git(capsule.path, "rev-parse", "HEAD")

    plan = generic_stamped_capsule.add_source(capsule=capsule, source=source)

    assert git(capsule.path, "rev-parse", "HEAD") == minted_once
    assert not generic_stamped_capsule.needs_minting(capsule=capsule, plan=plan)

    _write_manifest(path=tmp_path / "files.urls.jsonl", records=both[:1])
    generic_stamped_capsule.add_source(capsule=capsule, source=source)

    assert git(capsule.path, "rev-parse", "HEAD") != minted_once
    assert git(capsule.path, "ls-files", "sourcedata/files").splitlines() == ["sourcedata/files/participants.tsv"]
    assert not (capsule.path / "sourcedata" / "files" / "sub-01").exists()
    assert git(capsule.path, "status", "--porcelain") == ""


def test_a_dandi_manifest_is_minted_as_the_archive_served_it(
    tmp_path: pathlib.Path,
    capsule: generic_stamped_capsule.Capsule,
    file_server: FileServer,
) -> None:
    path = "sub-01/sub-01_recording.dat"
    content = file_server.files[path]
    assets = [
        {
            "path": path,
            "contentSize": len(content),
            "contentUrl": [f"{file_server.url}/api/assets/1/download/", file_server.url_of(path)],
            "digest": {"dandi:sha2-256": hashlib.sha256(content).hexdigest()},
        },
        {
            "path": "sub-02/sub-02_ecephys.nwb.zarr",
            "contentUrl": [f"{file_server.url}/zarr/2/"],
            "encodingFormat": "application/x-zarr",
        },
    ]
    (tmp_path / "assets.jsonld").write_text(json.dumps(assets))
    source = generic_stamped_capsule.Source(
        name="000006",
        manifest=str(tmp_path / "assets.jsonld"),
        format_name="dandi",
    )

    # A file that cannot be minted fails the minting, which a run records, rather than the plan.
    with pytest.raises(generic_stamped_capsule.MintError, match="Zarr"):
        generic_stamped_capsule.add_source(capsule=capsule, source=source)
    assert not (capsule.path / "sourcedata" / "000006").exists()
    assert git(capsule.path, "status", "--porcelain") == ""

    skipping = generic_stamped_capsule.Source(
        name="000006",
        manifest=str(tmp_path / "assets.jsonld"),
        format_name="dandi",
        unsupported="skip",
    )
    plan = generic_stamped_capsule.add_source(capsule=capsule, source=skipping)

    assert (capsule.path / "sourcedata" / "000006.assets.jsonld").read_text() == json.dumps(assets)
    assert git(capsule.path, "ls-files", "sourcedata/000006").splitlines() == [f"sourcedata/000006/{path}"]
    whereis = git(capsule.path, "annex", "whereis", "--", f"sourcedata/000006/{path}")
    assert file_server.url_of(path) in whereis
    assert "/download/" not in whereis
    provenance = generic_stamped_capsule.source_provenance(plan)
    assert (provenance["number_of_files"], provenance["number_of_bytes"], provenance["number_skipped"]) == (
        1,
        len(content),
        1,
    )


def test_a_file_whose_url_does_not_answer_fails_the_mint_and_leaves_no_source(
    tmp_path: pathlib.Path,
    capsule: generic_stamped_capsule.Capsule,
    file_server: FileServer,
) -> None:
    records = [
        file_server.record("participants.tsv"),
        {"path": "missing.dat", "url": file_server.url_of("missing.dat")},
    ]
    manifest = _write_manifest(path=tmp_path / "files.urls.jsonl", records=records)

    with pytest.raises(generic_stamped_capsule.MintError, match="could not be minted"):
        generic_stamped_capsule.add_source(
            capsule=capsule,
            source=generic_stamped_capsule.Source(name="files", manifest=str(manifest)),
        )

    assert not (capsule.path / "sourcedata" / "files").exists()
    assert git(capsule.path, "ls-files", "sourcedata/files") == ""
    assert git(capsule.path, "status", "--porcelain") == ""


def test_an_empty_manifest_is_refused(tmp_path: pathlib.Path, capsule: generic_stamped_capsule.Capsule) -> None:
    (tmp_path / "files.urls.jsonl").write_text("\n")

    with pytest.raises(generic_stamped_capsule.SourceError, match="lists no file"):
        generic_stamped_capsule.add_source(
            capsule=capsule,
            source=generic_stamped_capsule.Source(name="files", manifest=str(tmp_path / "files.urls.jsonl")),
        )


def test_more_files_are_minted_beside_those_of_the_manifest(
    tmp_path: pathlib.Path,
    capsule: generic_stamped_capsule.Capsule,
    file_server: FileServer,
) -> None:
    manifest = _write_manifest(
        path=tmp_path / "files.urls.jsonl",
        records=[file_server.record("sub-01/sub-01_notes.txt")],
    )
    extra = generic_stamped_capsule.parse_record(
        {"path": "participants.tsv", "url": file_server.url_of("participants.tsv")},
    )
    source = generic_stamped_capsule.Source(name="files", manifest=str(manifest), files=(extra,))

    plan = generic_stamped_capsule.add_source(capsule=capsule, source=source)

    assert plan.inputs == ["sourcedata/files.urls.jsonl", "sourcedata/files.files.jsonl"]
    assert git(capsule.path, "ls-files", "sourcedata/files").splitlines() == [
        "sourcedata/files/participants.tsv",
        "sourcedata/files/sub-01/sub-01_notes.txt",
    ]
    stored = capsule.path / "sourcedata" / "files.files.jsonl"
    assert not stored.is_symlink()
    assert json.loads(stored.read_text()) == {"path": "participants.tsv", "url": file_server.url_of("participants.tsv")}
    record = json.loads(
        git(capsule.path, "log", "-1", "--format=%B").split("=== Do not change lines below ===")[1].split("^^^")[0],
    )
    assert record["inputs"] == plan.inputs
    assert record["cmd"] == (
        "generic-stamped-capsule mint --format urls --files sourcedata/files.files.jsonl "
        "sourcedata/files.urls.jsonl sourcedata/files"
    )
    assert generic_stamped_capsule.source_provenance(plan)["files_manifest"] == "sourcedata/files.files.jsonl"


def test_a_change_of_the_extra_files_mints_the_source_again(
    tmp_path: pathlib.Path,
    capsule: generic_stamped_capsule.Capsule,
    file_server: FileServer,
) -> None:
    manifest = _write_manifest(
        path=tmp_path / "files.urls.jsonl",
        records=[file_server.record("sub-01/sub-01_notes.txt")],
    )
    extra = generic_stamped_capsule.parse_record(
        {"path": "participants.tsv", "url": file_server.url_of("participants.tsv")},
    )
    with_extra = generic_stamped_capsule.Source(name="files", manifest=str(manifest), files=(extra,))
    without_extra = generic_stamped_capsule.Source(name="files", manifest=str(manifest))
    generic_stamped_capsule.add_source(capsule=capsule, source=with_extra)
    minted_once = git(capsule.path, "rev-parse", "HEAD")

    generic_stamped_capsule.add_source(capsule=capsule, source=with_extra)

    assert git(capsule.path, "rev-parse", "HEAD") == minted_once

    generic_stamped_capsule.add_source(capsule=capsule, source=without_extra)

    assert git(capsule.path, "ls-files", "sourcedata").splitlines() == [
        "sourcedata/files.urls.jsonl",
        "sourcedata/files/sub-01/sub-01_notes.txt",
    ]
    assert git(capsule.path, "status", "--porcelain") == ""


def test_a_source_that_cannot_be_minted_is_recorded_as_a_failed_run(
    tmp_path: pathlib.Path,
    file_server: FileServer,
) -> None:
    operation = tmp_path / "operation"
    operation.mkdir()
    assets = [
        {
            "path": "sub-01/sub-01_ecephys.nwb.zarr",
            "contentUrl": [f"{file_server.url}/zarr/1/"],
            "encodingFormat": "application/x-zarr",
        },
        {"path": "participants.tsv", "contentUrl": [file_server.url_of("participants.tsv")], "contentSize": 30},
    ]
    (operation / "assets.jsonld").write_text(json.dumps(assets))
    (operation / "capsule.toml").write_text(
        '[capsule]\nname = "inventory"\n[[sources]]\nname = "000006"\nmanifest = "assets.jsonld"\nformat = "dandi"\n'
        '[container]\nname = "alpine"\nimage = "alpine.sif"\n[run]\ncommand = "true"\n',
    )
    spec = generic_stamped_capsule.load_spec(operation / "capsule.toml")

    result = generic_stamped_capsule.execute(spec=spec, path=tmp_path / "capsule")

    capsule = result.capsule.path
    assert (result.outcome, result.exit_code) == ("failed", 1)
    assert "a Zarr asset is a directory of objects" in (capsule / "logs" / "error.txt").read_text()
    assert "a Zarr asset is a directory of objects" in (capsule / "logs" / "source-000006.log").read_text()
    assert git(capsule, "log", "--format=%s").splitlines() == [
        "Record inventory (failed)",
        "Submit inventory",
        "Start the capsule",
    ]
    assert git(capsule, "status", "--porcelain") == ""


def test_a_manifest_the_caller_already_loaded_is_not_loaded_again(
    capsule: generic_stamped_capsule.Capsule,
    file_server: FileServer,
) -> None:
    # Nothing is served at this URL, so only the manifest that is given can be read.
    url = file_server.url_of("never-served.urls.jsonl")
    content = (json.dumps(file_server.record("participants.tsv")) + "\n").encode()
    given = generic_stamped_capsule.ManifestFile(content=content, url=f"{url}?versionId=v1")

    plan = generic_stamped_capsule.plan_source(
        source=generic_stamped_capsule.Source(name="files", manifest=url),
        manifest_file=given,
    )
    generic_stamped_capsule.write_manifest(capsule=capsule, plan=plan)

    assert plan.manifest_file == given
    assert f"{url}?versionId=v1" in git(capsule.path, "annex", "whereis", "--", plan.manifest_path)
