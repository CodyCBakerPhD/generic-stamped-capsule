import hashlib
import json
import pathlib

import pytest

import generic_stamped_capsule

from .conftest import FileServer, git


def _write_manifest(*, path: pathlib.Path, file_server: FileServer) -> pathlib.Path:
    path.write_text("".join(json.dumps(file_server.record(name)) + "\n" for name in file_server.files))
    return path


def test_the_version_is_printed(capsys: pytest.CaptureFixture[str]) -> None:
    assert generic_stamped_capsule.main(["--version"]) == 0
    assert capsys.readouterr().out.strip() == generic_stamped_capsule.framework_version()


def test_a_command_that_is_not_one_is_a_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    assert generic_stamped_capsule.main(["validate"]) == 2
    assert "No such command 'validate'" in capsys.readouterr().err


def test_the_status_of_a_capsule_is_printed(tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]) -> None:
    (tmp_path / "code").mkdir()
    (tmp_path / "code" / "capsule.toml").write_text("")

    exit_code = generic_stamped_capsule.main(["status", str(tmp_path)])

    assert exit_code == 0
    assert capsys.readouterr().out.strip() == "pending"


@pytest.mark.parametrize(
    ("arguments", "reported"),
    [
        (["execute", "{directory}/capsule.toml"], "no specification"),
        (
            ["run", "--capsule", "{directory}", "--container", "alpine", "--image", "a.sif", "--", "true"],
            "not a capsule",
        ),
        (["mint", "{directory}/files.urls.jsonl", "{directory}/sourcedata/files"], "not present"),
    ],
)
def test_what_a_caller_got_wrong_is_said_in_a_line(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
    arguments: list[str],
    reported: str,
) -> None:
    exit_code = generic_stamped_capsule.main([argument.format(directory=tmp_path) for argument in arguments])

    assert exit_code == 1
    error = capsys.readouterr().err
    assert error.startswith("error: ")
    assert reported in error
    assert "Traceback" not in error


@pytest.mark.datalad
def test_a_source_is_added_from_the_command_line(
    tmp_path: pathlib.Path,
    file_server: FileServer,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest = _write_manifest(path=tmp_path / "files.urls.jsonl", file_server=file_server)
    capsule = tmp_path / "capsule"

    exit_code = generic_stamped_capsule.main(
        ["source", "--capsule", str(capsule), "--name", "files", "--manifest", str(manifest)],
    )

    assert exit_code == 0
    assert capsys.readouterr().out.strip() == f"{capsule / 'sourcedata' / 'files'}: {len(file_server.files)} files"
    assert len(git(capsule, "ls-files", "sourcedata/files").splitlines()) == len(file_server.files)
    assert generic_stamped_capsule.capsule_status(capsule) == "unknown"


@pytest.mark.datalad
def test_minting_reports_what_it_registered(
    tmp_path: pathlib.Path,
    file_server: FileServer,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    capsule = generic_stamped_capsule.create_capsule(path=tmp_path / "capsule").path
    (capsule / "sourcedata").mkdir()
    _write_manifest(path=capsule / "sourcedata" / "files.urls.jsonl", file_server=file_server)
    monkeypatch.chdir(capsule)

    exit_code = generic_stamped_capsule.main(["mint", "sourcedata/files.urls.jsonl", "sourcedata/files"])

    assert exit_code == 0
    assert json.loads(capsys.readouterr().out) == {
        "files": len(file_server.files),
        "bytes": sum(len(content) for content in file_server.files.values()),
        "by_backend": {"SHA256E": len(file_server.files)},
        "skipped": [],
    }


@pytest.mark.datalad
@pytest.mark.container
def test_the_two_operations_are_composed_by_hand(
    tmp_path: pathlib.Path,
    file_server: FileServer,
    image: pathlib.Path,
    capfd: pytest.CaptureFixture[str],
) -> None:
    manifest = _write_manifest(path=tmp_path / "files.urls.jsonl", file_server=file_server)
    capsule = tmp_path / "capsule"
    assert (
        generic_stamped_capsule.main(
            ["source", "--capsule", str(capsule), "--name", "files", "--manifest", str(manifest)],
        )
        == 0
    )

    exit_code = generic_stamped_capsule.main(
        [
            "run",
            "--capsule",
            str(capsule),
            "--container",
            "alpine",
            "--image",
            str(image),
            "--input",
            "sourcedata/files",
            "--script",
            "sha256sum sourcedata/files/participants.tsv > derivatives/sha256sum.txt",
        ],
    )

    assert exit_code == 0
    assert capfd.readouterr().out.strip().endswith(f"{capsule}: successful")
    digest = hashlib.sha256(file_server.files["participants.tsv"]).hexdigest()
    assert (capsule / "derivatives" / "sha256sum.txt").read_text() == f"{digest}  sourcedata/files/participants.tsv\n"
    assert git(capsule, "log", "--format=%s").splitlines()[:2] == [
        "Record the run of alpine (successful)",
        "[DATALAD RUNCMD] Run alpine",
    ]
    assert git(capsule, "status", "--porcelain") == ""


@pytest.mark.datalad
@pytest.mark.container
def test_a_command_given_as_arguments_is_run_without_a_shell(
    tmp_path: pathlib.Path,
    file_server: FileServer,
    image: pathlib.Path,
) -> None:
    manifest = _write_manifest(path=tmp_path / "files.urls.jsonl", file_server=file_server)
    capsule = tmp_path / "capsule"
    assert (
        generic_stamped_capsule.main(
            ["source", "--capsule", str(capsule), "--name", "files", "--manifest", str(manifest)],
        )
        == 0
    )

    exit_code = generic_stamped_capsule.main(
        [
            "run",
            "--capsule",
            str(capsule),
            "--container",
            "alpine",
            "--image",
            str(image),
            "--",
            "cp",
            "sourcedata/files/sub-01/sub-01_notes.txt",
            "derivatives/{notes}.txt",
        ],
    )

    assert exit_code == 0
    assert (capsule / "derivatives" / "{notes}.txt").read_bytes() == file_server.files["sub-01/sub-01_notes.txt"]
