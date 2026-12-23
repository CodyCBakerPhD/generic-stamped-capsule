import pathlib

import pytest

import generic_stamped_capsule

from .conftest import git


def _provenance(**fields: object) -> dict:
    return {
        "name": "checksums",
        "description": "SHA-256 of every file",
        "framework_version": "0.1.0",
        "sources": [
            {"name": "files", "manifest_url": "https://example.org/files.urls.jsonl", "url": None, "version": None},
        ],
        "container": {"name": "alpine", "image": "docker://alpine:3.20"},
        **fields,
    }


@pytest.mark.parametrize(
    ("files", "status"),
    [
        ([], "unknown"),
        (["code/capsule.toml"], "pending"),
        (["code/envs/alpine/image"], "pending"),
        (["code/capsule.toml", "code/submitted_date-2026+12+19_time-20+41+11"], "stalled"),
        (["code/capsule.toml", "code/submitted_date-2026+12+19_time-20+41+11", "logs/run.json"], "failed"),
        (["code/capsule.toml", "logs/error.txt"], "failed"),
        (["code/capsule.toml", "logs/run.json", "derivatives/results.tsv"], "successful"),
        (["code/capsule.toml", "logs/run.json", "derivatives/sub-01/results.tsv"], "successful"),
    ],
)
def test_the_status_is_read_from_what_a_capsule_holds(tmp_path: pathlib.Path, files: list[str], status: str) -> None:
    for file in files:
        (tmp_path / file).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / file).write_text("content\n")

    assert generic_stamped_capsule.capsule_status(tmp_path) == status
    assert status in generic_stamped_capsule.CAPSULE_STATUSES


def test_empty_directories_do_not_mark_a_run(tmp_path: pathlib.Path) -> None:
    for directory in ("code", "logs", "derivatives/sub-01"):
        (tmp_path / directory).mkdir(parents=True)

    assert generic_stamped_capsule.capsule_status(tmp_path) == "pending"


def test_a_capsule_is_described_as_a_bids_study_dataset() -> None:
    provenance = _provenance()

    description = generic_stamped_capsule.build_dataset_description(provenance=provenance)

    assert description["Name"] == "checksums: SHA-256 of every file"
    assert description["DatasetType"] == "study"
    assert [entry["Name"] for entry in description["GeneratedBy"]] == ["checksums", "generic-stamped-capsule"]
    assert description["GeneratedBy"][0]["Container"] == {"Type": "apptainer", "URI": "docker://alpine:3.20"}
    assert description["GeneratedBy"][1]["Version"] == "0.1.0"
    assert description["SourceDatasets"] == [{"URL": "https://example.org/files.urls.jsonl"}]
    assert description["StampedCapsule"] == provenance


def test_a_source_is_named_by_its_page_and_version_when_it_has_them() -> None:
    source = {
        "name": "000006",
        "manifest_url": "https://example.org/assets.jsonld",
        "url": "https://dandiarchive.org/dandiset/000006",
        "version": "draft",
    }

    description = generic_stamped_capsule.build_dataset_description(provenance=_provenance(sources=[source]))

    assert description["SourceDatasets"] == [{"URL": "https://dandiarchive.org/dandiset/000006", "Version": "draft"}]


def test_a_source_without_any_url_is_not_a_source_dataset() -> None:
    source = {"name": "files", "manifest_url": None, "url": None, "version": None}

    description = generic_stamped_capsule.build_dataset_description(
        provenance=_provenance(sources=[source], description=""),
    )

    assert "SourceDatasets" not in description
    assert description["Name"] == "checksums"
    assert "Description" not in description["GeneratedBy"][0]


def test_reading_the_provenance_of_a_directory_without_any_gives_nothing(tmp_path: pathlib.Path) -> None:
    assert generic_stamped_capsule.read_dataset_description(tmp_path) == {}
    assert generic_stamped_capsule.read_provenance(tmp_path) == {}


def test_a_directory_that_is_not_a_dataset_is_not_a_capsule(tmp_path: pathlib.Path) -> None:
    with pytest.raises(generic_stamped_capsule.CapsuleError, match="not a capsule"):
        generic_stamped_capsule.open_capsule(tmp_path)


@pytest.mark.datalad
def test_a_new_capsule_is_a_datalad_dataset_with_a_private_annex(tmp_path: pathlib.Path) -> None:
    capsule = generic_stamped_capsule.create_capsule(path=tmp_path / "capsule")

    assert (capsule.path / ".datalad" / "config").read_text().startswith('[datalad "dataset"]\n\tid = ')
    attributes = (capsule.path / ".gitattributes").read_text().splitlines()
    assert "* annex.largefiles=nothing" in attributes
    assert "code/envs/** annex.largefiles=anything" in attributes
    assert "sourcedata/*/** annex.largefiles=anything" in attributes
    assert git(capsule.path, "config", "--get", "annex.private").strip() == "true"
    assert git(capsule.path, "log", "--format=%s").splitlines() == ["Start the capsule"]
    assert git(capsule.path, "status", "--porcelain") == ""
    assert generic_stamped_capsule.capsule_status(capsule.path) == "unknown"
    assert generic_stamped_capsule.open_capsule(capsule.path) == capsule


@pytest.mark.datalad
def test_creating_a_capsule_twice_changes_nothing(tmp_path: pathlib.Path) -> None:
    first = generic_stamped_capsule.create_capsule(path=tmp_path / "capsule")
    identifier = (first.path / ".datalad" / "config").read_text()

    second = generic_stamped_capsule.create_capsule(path=tmp_path / "capsule")

    assert second == first
    assert (second.path / ".datalad" / "config").read_text() == identifier
    assert git(second.path, "log", "--format=%s").splitlines() == ["Start the capsule"]


@pytest.mark.datalad
def test_a_capsule_can_start_in_a_worktree_of_an_orphan_branch(tmp_path: pathlib.Path) -> None:
    main = tmp_path / "main"
    main.mkdir()
    git(main, "init", "--quiet")
    git(main, "commit", "--quiet", "--allow-empty", "-m", "Start main")
    worktree = main / "derivatives" / "capsules" / "v1"
    git(main, "worktree", "add", "--quiet", "--orphan", "-b", "v1", str(worktree))

    capsule = generic_stamped_capsule.create_capsule(path=worktree)

    assert git(main, "log", "--format=%s", "v1").splitlines() == ["Start the capsule"]
    assert git(main, "log", "--format=%s", "main").splitlines() == ["Start main"]
    assert generic_stamped_capsule.open_capsule(worktree) == capsule


def test_what_a_consumer_adds_is_merged_into_the_description() -> None:
    provenance = _provenance()
    extra = {
        "Name": "DANDI Validations: dandi validate of Dandiset 000006",
        "GeneratedBy": [{"Name": "dandi validate", "Version": "bec91fa"}],
        "SourceDatasets": [{"URL": "https://dandiarchive.org/dandiset/000006/draft"}],
        "DandiValidations": {"dandiset_id": "000006"},
    }

    description = generic_stamped_capsule.build_dataset_description(provenance=provenance, extra=extra)

    assert description["Name"] == "DANDI Validations: dandi validate of Dandiset 000006"
    assert [entry["Name"] for entry in description["GeneratedBy"]] == [
        "checksums",
        "generic-stamped-capsule",
        "dandi validate",
    ]
    assert description["SourceDatasets"] == [
        {"URL": "https://example.org/files.urls.jsonl"},
        {"URL": "https://dandiarchive.org/dandiset/000006/draft"},
    ]
    assert description["DandiValidations"] == {"dandiset_id": "000006"}
    assert description["StampedCapsule"] == provenance
    assert list(description)[-1] == "StampedCapsule"
