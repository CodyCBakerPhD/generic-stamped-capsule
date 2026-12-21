import json
import pathlib
import subprocess

import pytest

import generic_stamped_capsule

from .conftest import git

_PROVENANCE = {
    "name": "checksums",
    "identity": "0" * 64,
    "created_at": "2026-12-21T00:00:00+00:00",
    "claim": "local:host:1",
    "framework_version": "0.1.0",
    "container": {"name": "alpine", "image": "alpine.sif"},
    "sources": [{"name": "files", "number_of_files": 2, "number_of_bytes": 10}],
}


def _description(provenance: dict, /) -> str:
    return json.dumps({"Name": provenance["name"], "StampedCapsule": provenance})


_SUCCESSFUL = {
    "dataset_description.json": _description(_PROVENANCE),
    "code/capsule.toml": "",
    "logs/run.json": json.dumps({"exit_code": 0, "stopped": False}),
    "logs/duct_info.json": json.dumps({"execution_summary": {"wall_clock_time": 12.345, "peak_rss": 1024}}),
    "derivatives/sha256sums.txt": "abc  file\n",
}
_FAILED = {
    "dataset_description.json": _description({**_PROVENANCE, "name": "failing"}),
    "code/capsule.toml": "",
    "logs/run.json": json.dumps({"exit_code": 2, "stopped": True}),
}


def _bare(path: pathlib.Path, /) -> pathlib.Path:
    subprocess.run(["git", "init", "--quiet", "--bare", "--initial-branch", "main", str(path)], check=True)
    return path


def _push_branch(*, clone: pathlib.Path, branch: str, files: dict[str, str]) -> str:
    git(clone, "checkout", "--quiet", "--orphan", branch)
    git(clone, "rm", "-r", "--quiet", "--force", "--ignore-unmatch", ".")
    for relative, content in files.items():
        file_path = clone / relative
        file_path.parent.mkdir(parents=True, exist_ok=True)
        file_path.write_text(content)
    git(clone, "add", "--all")
    git(clone, "commit", "--quiet", "--allow-empty", "-m", f"Form {branch}")
    git(clone, "push", "--quiet", "origin", branch)
    return git(clone, "rev-parse", "HEAD").strip()


def _list_submodules(*, clone: pathlib.Path, submodules: dict[str, dict[str, str]], commit: str) -> None:
    git(clone, "checkout", "--quiet", "--orphan", "main")
    git(clone, "rm", "-r", "--quiet", "--force", "--ignore-unmatch", ".")
    for name, settings in submodules.items():
        for key, value in settings.items():
            git(clone, "config", "--file", ".gitmodules", f"submodule.{name}.{key}", value)
        git(clone, "update-index", "--add", "--cacheinfo", f"160000,{commit},{settings['path']}")
    git(clone, "add", ".gitmodules")
    git(clone, "commit", "--quiet", "-m", "List the capsules")
    git(clone, "push", "--quiet", "origin", "main")


@pytest.fixture
def superdataset(tmp_path: pathlib.Path) -> str:
    """Make a repository whose main lists two capsules held on its own branches, and one that is not a capsule."""
    remote = _bare(tmp_path / "superdataset.git")
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "--quiet", str(remote), str(clone)], check=True, capture_output=True)
    commit = _push_branch(clone=clone, branch="capsule-checksums", files=_SUCCESSFUL)
    _push_branch(clone=clone, branch="capsule-failing", files=_FAILED)
    _list_submodules(
        clone=clone,
        commit=commit,
        submodules={
            "failing": {
                "path": "capsules/failing",
                "url": "https://example.invalid/elsewhere",
                "branch": "capsule-failing",
            },
            "checksums": {"path": "capsules/checksums", "url": "./", "branch": "capsule-checksums"},
            "dataset": {"path": "inputs/dataset", "url": "https://example.invalid/dataset"},
        },
    )
    return str(remote)


def test_collect_reads_every_capsule_that_a_superdataset_lists(superdataset: str) -> None:
    collection = generic_stamped_capsule.collect(
        read=generic_stamped_capsule.capsule_summary,
        superdatasets=[superdataset],
        same_repository=True,
    )

    assert collection.problems == []
    assert collection.complete
    # The capsules are read in the order of their paths, and a submodule without a branch is not a capsule.
    assert [(row["path"], row["branch"], row["name"], row["status"]) for row in collection.rows] == [
        ("capsules/checksums", "capsule-checksums", "checksums", "successful"),
        ("capsules/failing", "capsule-failing", "failing", "failed"),
    ]
    assert collection.rows[0] == {
        "url": superdataset,
        "branch": "capsule-checksums",
        "path": "capsules/checksums",
        "name": "checksums",
        "status": "successful",
        "identity": "0" * 64,
        "created_at": "2026-12-21T00:00:00+00:00",
        "claim": "local:host:1",
        "framework_version": "0.1.0",
        "image": "alpine.sif",
        "sources": 1,
        "number_of_files": 2,
        "number_of_bytes": 10,
        "exit_code": 0,
        "stopped": False,
        "started_at": None,
        "finished_at": None,
        "wall_clock_seconds": 12.3,
        "peak_rss_bytes": 1024,
    }
    collection.raise_if_incomplete(written=[])


def test_a_reader_gets_each_capsule_in_a_directory_named_by_its_path(superdataset: str) -> None:
    def read(capsule_directory: pathlib.Path, location: generic_stamped_capsule.CapsuleLocation) -> tuple[str, str]:
        return capsule_directory.name, location.name

    collection = generic_stamped_capsule.collect(read=read, superdatasets=[superdataset], same_repository=True)

    assert collection.rows == [("checksums", "checksums"), ("failing", "failing")]


def test_what_cannot_be_read_is_named_and_does_not_stop_the_others(
    tmp_path: pathlib.Path,
    superdataset: str,
) -> None:
    missing = str(tmp_path / "missing.git")

    def read(capsule_directory: pathlib.Path, location: generic_stamped_capsule.CapsuleLocation) -> dict:
        if location.branch == "capsule-failing":
            message = "dataset_description.json is not valid JSON"
            raise ValueError(message)
        return generic_stamped_capsule.capsule_summary(capsule_directory, location)

    collection = generic_stamped_capsule.collect(
        read=read,
        superdatasets=[missing, superdataset],
        capsules=[
            generic_stamped_capsule.CapsuleLocation(url=superdataset, branch="capsule-checksums"),
            generic_stamped_capsule.CapsuleLocation(url=superdataset, branch="capsule-gone"),
        ],
        same_repository=True,
    )

    assert [(row["path"], row["branch"]) for row in collection.rows] == [
        ("capsules/checksums", "capsule-checksums"),
        (None, "capsule-checksums"),
    ]
    assert not collection.complete
    assert len(collection.problems) == 3
    assert collection.problems[0].startswith(f"{missing} cannot be cloned: ")
    assert collection.problems[1] == (
        f"{superdataset} (capsule-failing) cannot be read: dataset_description.json is not valid JSON"
    )
    assert collection.problems[2].startswith(f"{superdataset} (capsule-gone) cannot be cloned: ")

    written = [tmp_path / "capsules.tsv"]
    with pytest.raises(generic_stamped_capsule.IncompleteCollectionError) as raised:
        collection.raise_if_incomplete(written=written)
    assert raised.value.problems == collection.problems
    assert raised.value.written == written
    assert str(raised.value) == "\n".join(collection.problems)


def test_a_damaged_record_is_a_problem_of_capsule_summary(tmp_path: pathlib.Path) -> None:
    remote = _bare(tmp_path / "remote.git")
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "--quiet", str(remote), str(clone)], check=True, capture_output=True)
    _push_branch(clone=clone, branch="damaged", files={**_SUCCESSFUL, "logs/run.json": "{"})

    collection = generic_stamped_capsule.collect(
        read=generic_stamped_capsule.capsule_summary,
        capsules=[generic_stamped_capsule.CapsuleLocation(url=str(remote), branch="damaged")],
    )

    assert collection.rows == []
    (problem,) = collection.problems
    assert problem.startswith(f"{remote} (damaged) cannot be read: ")


def test_a_superdataset_whose_gitmodules_cannot_be_parsed_is_a_problem(tmp_path: pathlib.Path) -> None:
    remote = _bare(tmp_path / "remote.git")
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "--quiet", str(remote), str(clone)], check=True, capture_output=True)
    _push_branch(clone=clone, branch="main", files={".gitmodules": "[submodule\n"})

    collection = generic_stamped_capsule.collect(
        read=generic_stamped_capsule.capsule_summary,
        superdatasets=[str(remote)],
    )

    assert collection.rows == []
    (problem,) = collection.problems
    assert problem.startswith(f"{remote} cannot be read: .gitmodules cannot be parsed: ")


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("https://example.org/capsules.git", "https://example.org/capsules.git"),
        ("./", "https://example.org/group/superdataset"),
        ("./capsules", "https://example.org/group/superdataset/capsules"),
        ("../capsules.git", "https://example.org/group/capsules.git"),
        ("../../other/capsules", "https://example.org/other/capsules"),
    ],
)
def test_a_submodule_url_is_resolved_against_the_superdatasets(
    tmp_path: pathlib.Path,
    url: str,
    expected: str,
) -> None:
    superdataset = tmp_path / "superdataset"
    superdataset.mkdir()
    git(superdataset, "init", "--quiet")
    git(superdataset, "config", "--file", ".gitmodules", "submodule.one.path", "one")
    git(superdataset, "config", "--file", ".gitmodules", "submodule.one.url", url)
    git(superdataset, "config", "--file", ".gitmodules", "submodule.one.branch", "capsule-one")

    (location,) = generic_stamped_capsule.list_capsules(
        superdataset=superdataset,
        url="https://example.org/group/superdataset",
    )
    (beside,) = generic_stamped_capsule.list_capsules(
        superdataset=superdataset,
        url="https://example.org/group/superdataset",
        same_repository=True,
    )

    assert location == generic_stamped_capsule.CapsuleLocation(url=expected, branch="capsule-one", path="one")
    assert beside.url == "https://example.org/group/superdataset"


def test_include_selects_submodules_by_their_path(superdataset: str) -> None:
    collection = generic_stamped_capsule.collect(
        read=lambda _directory, location: location.path,
        superdatasets=[superdataset],
        include=generic_stamped_capsule.match_paths(["capsules/check*"]),
        same_repository=True,
    )

    assert collection.rows == ["capsules/checksums"]


@pytest.mark.parametrize(
    ("location", "name"),
    [
        (generic_stamped_capsule.CapsuleLocation(url="u", branch="b", path="derivatives/capsules/one"), "one"),
        (generic_stamped_capsule.CapsuleLocation(url="u", branch="capsules/two"), "two"),
        (generic_stamped_capsule.CapsuleLocation(url="https://example.org/three.git"), "three"),
        (generic_stamped_capsule.CapsuleLocation(url="https://example.org/"), "example.org"),
        (generic_stamped_capsule.CapsuleLocation(url="/"), "capsule"),
    ],
)
def test_a_location_names_its_clone(location: generic_stamped_capsule.CapsuleLocation, name: str) -> None:
    assert location.name == name


def test_write_table_writes_a_tsv_and_its_sidecar(tmp_path: pathlib.Path) -> None:
    rows: list[dict] = [{"url": "u", "stopped": True, "name": "a\tb", "exit_code": 0}, {"url": "v", "stopped": None}]

    written = generic_stamped_capsule.write_table(rows=rows, path=tmp_path / "records" / "capsules.tsv")

    assert written == [tmp_path / "records" / "capsules.tsv", tmp_path / "records" / "capsules.json"]
    lines = [line.split("\t") for line in written[0].read_text().splitlines()]
    assert lines[0] == list(generic_stamped_capsule.SUMMARY_COLUMNS)
    first = dict(zip(lines[0], lines[1], strict=True))
    assert {key: first[key] for key in ("url", "stopped", "name", "exit_code", "branch")} == {
        "url": "u",
        "stopped": "true",
        "name": "a b",
        "exit_code": "0",
        "branch": "n/a",
    }
    assert lines[2][lines[0].index("stopped")] == "n/a"
    sidecar = json.loads(written[1].read_text())
    assert list(sidecar) == list(generic_stamped_capsule.SUMMARY_COLUMNS)
    assert sidecar["status"]["Description"].startswith("Lifecycle status")


def test_the_collect_command_writes_the_table_then_names_what_it_could_not_read(
    tmp_path: pathlib.Path,
    superdataset: str,
    capsys: pytest.CaptureFixture[str],
) -> None:
    output = tmp_path / "records" / "capsules.tsv"
    complete = [
        "collect",
        "--superdataset",
        superdataset,
        "--beside",
        "--include",
        "capsules/*",
        "--output",
        str(output),
    ]

    assert generic_stamped_capsule.main(complete) == 0
    assert capsys.readouterr().out.splitlines() == [str(output), str(output.with_suffix(".json"))]
    assert len(output.read_text().splitlines()) == 3

    missing = str(tmp_path / "missing.git")
    incomplete = [*complete, "--superdataset", missing, "--capsule", superdataset, "capsule-checksums"]
    assert generic_stamped_capsule.main(incomplete) == 1
    captured = capsys.readouterr()
    assert captured.out.splitlines() == [str(output), str(output.with_suffix(".json"))]
    (problem,) = captured.err.splitlines()
    assert problem.startswith(f"{missing} cannot be cloned: ")
    # The table still holds every capsule that could be read.
    assert len(output.read_text().splitlines()) == 4
