import json
import pathlib
import subprocess

import pytest

import generic_stamped_capsule

from .conftest import FileServer, git

pytestmark = pytest.mark.datalad


def _spec(*, directory: pathlib.Path, file_server: FileServer) -> generic_stamped_capsule.Spec:
    directory.mkdir()
    (directory / "files.urls.jsonl").write_text(json.dumps(file_server.record("participants.tsv")) + "\n")
    (directory / "capsule.toml").write_text(
        """
[capsule]
name = "checksums"

[[sources]]
name = "files"
manifest = "files.urls.jsonl"

[container]
name = "alpine"
image = "alpine.sif"

[run]
command = "sha256sum sourcedata/files/* > derivatives/sha256sums.txt"
""",
    )
    return generic_stamped_capsule.load_spec(directory / "capsule.toml")


@pytest.fixture
def repository(tmp_path: pathlib.Path) -> pathlib.Path:
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--quiet", "--bare", "--initial-branch", "main", str(remote)], check=True)
    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "--quiet", str(remote), str(clone)], check=True, capture_output=True)
    git(clone, "commit", "--quiet", "--allow-empty", "-m", "Start main")
    git(clone, "push", "--quiet", "origin", "main")
    return clone


def test_a_capsule_is_held_on_a_branch_of_its_repository(
    tmp_path: pathlib.Path,
    repository: pathlib.Path,
    file_server: FileServer,
) -> None:
    spec = _spec(directory=tmp_path / "operation", file_server=file_server)
    capsule = repository / "capsules" / "checksums"

    result = generic_stamped_capsule.execute(
        spec=spec,
        path=capsule,
        branch="capsule-checksums",
        push_to="origin",
        claim_only=True,
    )

    assert result.outcome == "claimed"
    assert git(capsule, "symbolic-ref", "--short", "HEAD").strip() == "capsule-checksums"
    assert git(capsule, "log", "--format=%s").splitlines() == ["Submit checksums", "Start the capsule"]
    # The branch shares nothing with main, which holds none of the capsule's files.
    assert git(repository, "log", "--format=%s", "main").splitlines() == ["Start main"]
    assert git(repository, "ls-files") == ""
    remote_heads = git(repository, "ls-remote", "--heads", "origin")
    assert f"{git(capsule, 'rev-parse', 'HEAD').strip()}\trefs/heads/capsule-checksums" in remote_heads


def test_a_later_job_takes_the_capsule_from_the_remote(
    tmp_path: pathlib.Path,
    repository: pathlib.Path,
    file_server: FileServer,
) -> None:
    spec = _spec(directory=tmp_path / "operation", file_server=file_server)
    first = generic_stamped_capsule.execute(
        spec=spec,
        path=repository / "capsules" / "checksums",
        branch="capsule-checksums",
        push_to="origin",
        claim_only=True,
    )
    claimed = git(first.capsule.path, "rev-parse", "HEAD")
    later = tmp_path / "later"
    subprocess.run(
        ["git", "clone", "--quiet", "--branch", "main", str(tmp_path / "remote.git"), str(later)],
        check=True,
        capture_output=True,
    )

    added = generic_stamped_capsule.checkout_branch(
        path=later / "capsules" / "checksums",
        branch="capsule-checksums",
        remote="origin",
    )

    assert added
    assert git(later / "capsules" / "checksums", "rev-parse", "HEAD") == claimed
    assert generic_stamped_capsule.capsule_status(later / "capsules" / "checksums") == "stalled"
    assert not generic_stamped_capsule.checkout_branch(
        path=later / "capsules" / "checksums",
        branch="capsule-checksums",
        remote="origin",
    )


def test_a_branch_needs_a_repository_to_be_a_branch_of(tmp_path: pathlib.Path) -> None:
    with pytest.raises(generic_stamped_capsule.CommandError, match="not inside a clone"):
        generic_stamped_capsule.checkout_branch(path=tmp_path / "capsule", branch="capsule-checksums")
