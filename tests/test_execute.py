import hashlib
import json
import pathlib
import shutil
import subprocess

import pytest

import generic_stamped_capsule

from .conftest import FileServer, git, tool_environment

pytestmark = [pytest.mark.datalad, pytest.mark.container]

# The whole operation of these tests: the SHA-256 of every file of the source.
CHECKSUMS = "cd sourcedata/files && find . -type f | sort | xargs sha256sum > ../../derivatives/sha256sums.txt"


def _write_spec(
    *,
    directory: pathlib.Path,
    file_server: FileServer,
    image: pathlib.Path | str,
    command: str = CHECKSUMS,
    extra: str = "",
    options: list[str] | None = None,
) -> generic_stamped_capsule.Spec:
    directory.mkdir(parents=True, exist_ok=True)
    # One file has no digest, so both kinds of key are streamed.
    records = [
        file_server.record(path, digest=index > 0, size=index > 0) for index, path in enumerate(file_server.files)
    ]
    (directory / "files.urls.jsonl").write_text("".join(json.dumps(record) + "\n" for record in records))
    (directory / "capsule.toml").write_text(
        f"""
[capsule]
name = "checksums"
description = "SHA-256 of every file of a source"

[[sources]]
name = "files"
manifest = "files.urls.jsonl"

[container]
name = "alpine"
image = "{image}"
options = {json.dumps(options or ["--cleanenv"])}

[run]
command = {json.dumps(command)}
{extra}
""",
    )
    return generic_stamped_capsule.load_spec(directory / "capsule.toml")


def _expected_checksums(file_server: FileServer, /) -> str:
    return "".join(
        f"{hashlib.sha256(file_server.files[path]).hexdigest()}  ./{path}\n" for path in sorted(file_server.files)
    )


def _run_record(path: pathlib.Path, /, *, grep: str) -> dict:
    message = git(path, "log", "-1", "--format=%B", f"--grep={grep}")
    return json.loads(message.split("=== Do not change lines below ===")[1].split("^^^")[0])


def test_an_operation_reads_its_source_through_the_stream_and_is_recorded(
    tmp_path: pathlib.Path,
    file_server: FileServer,
    image: pathlib.Path,
) -> None:
    spec = _write_spec(directory=tmp_path / "operation", file_server=file_server, image=image)

    result = generic_stamped_capsule.execute(spec=spec, path=tmp_path / "capsule")

    capsule = result.capsule.path
    assert (result.outcome, result.exit_code) == ("successful", 0)
    assert (capsule / "derivatives" / "sha256sums.txt").read_text() == _expected_checksums(file_server)
    assert git(capsule, "log", "--format=%s").splitlines() == [
        "Record checksums (successful)",
        "[DATALAD RUNCMD] checksums: SHA-256 of every file of a source",
        "[DATALAD] Configure containerized environment 'alpine'",
        "[DATALAD RUNCMD] Mint sourcedata/files from sourcedata/files.urls.jsonl",
        "Submit checksums",
        "Start the capsule",
    ]
    record = _run_record(capsule, grep="RUNCMD. checksums")
    assert record["cmd"] == (
        "generic-stamped-capsule stream --image code/envs/alpine/image --path=sourcedata --option=--cleanenv "
        f"--outputs {{outputs}} -- sh -c '{CHECKSUMS}'"
    )
    assert record["inputs"] == ["sourcedata/files"]
    assert record["outputs"] == ["derivatives"]
    assert record["extra_inputs"] == ["code/envs/alpine/image"]
    # Only the image's content is in the capsule: every file of the source was read from its URL.
    assert git(capsule, "annex", "find", "--in=here").splitlines() == ["code/envs/alpine/image"]
    assert git(capsule, "status", "--porcelain") == ""


def test_a_run_leaves_its_provenance_and_its_logs(
    tmp_path: pathlib.Path,
    file_server: FileServer,
    image: pathlib.Path,
) -> None:
    spec = _write_spec(directory=tmp_path / "operation", file_server=file_server, image=image)

    capsule = generic_stamped_capsule.execute(spec=spec, path=tmp_path / "capsule").capsule.path

    assert generic_stamped_capsule.capsule_status(capsule) == "successful"
    assert (capsule / "code" / "capsule.toml").read_text() == spec.text
    assert len(list((capsule / "code").glob("submitted_date-*_time-*"))) == 1
    provenance = generic_stamped_capsule.read_provenance(capsule)
    assert provenance["name"] == "checksums"
    assert provenance["framework_version"] == generic_stamped_capsule.framework_version()
    assert provenance["run"]["steps"] == [
        {
            "name": "run",
            "command": CHECKSUMS,
            "inputs": [],
            "outputs": ["derivatives"],
            "exit_codes": [0],
            "creates": [],
        },
    ]
    assert provenance["sources"][0]["number_of_files"] == len(file_server.files)
    assert provenance["container"]["sha256"] == hashlib.sha256(image.read_bytes()).hexdigest()
    logs = {str(path.relative_to(capsule / "logs")) for path in (capsule / "logs").rglob("*") if path.is_file()}
    assert logs == {
        "run/duct_info.json",
        "run/duct_usage.jsonl",
        "run/duct_stdout",
        "run/duct_stderr",
        "fuse.log",
        "run.json",
        "run.log",
        "source-files.log",
    }
    # What the mount logs is kept apart from what the operation prints.
    assert "fusefs" not in (capsule / "logs" / "run" / "duct_stderr").read_text()
    assert "fusefs(ok)" in (capsule / "logs" / "fuse.log").read_text()
    run = json.loads((capsule / "logs" / "run.json").read_text())
    assert (run["exit_code"], run["stopped"]) == (0, False)
    assert run["host"]["datalad-fuse"] is not None
    assert json.loads((capsule / "logs" / "run" / "duct_info.json").read_text())["execution_summary"]["exit_code"] == 0
    assert [(step["name"], step["exit_code"], step["completed"]) for step in run["steps"]] == [("run", 0, True)]


def test_a_capsule_that_already_ran_on_the_same_inputs_is_left_alone(
    tmp_path: pathlib.Path,
    file_server: FileServer,
    image: pathlib.Path,
) -> None:
    spec = _write_spec(directory=tmp_path / "operation", file_server=file_server, image=image)
    capsule = generic_stamped_capsule.execute(spec=spec, path=tmp_path / "capsule").capsule.path
    ran_once = git(capsule, "rev-parse", "HEAD")

    again = generic_stamped_capsule.execute(spec=spec, path=capsule)

    assert (again.outcome, again.exit_code) == ("up-to-date", 0)
    assert git(capsule, "rev-parse", "HEAD") == ran_once

    forced = generic_stamped_capsule.execute(spec=spec, path=capsule, force=True)

    assert (forced.outcome, forced.exit_code) == ("successful", 0)
    subjects = git(capsule, "log", "--format=%s", f"{ran_once.strip()}..HEAD").splitlines()
    # The source and the image are the capsule's, so neither is made again.
    assert subjects == [
        "Record checksums (successful)",
        "[DATALAD RUNCMD] checksums: SHA-256 of every file of a source",
        "Submit checksums",
    ]
    assert (capsule / "derivatives" / "sha256sums.txt").read_text() == _expected_checksums(file_server)


def test_a_failed_operation_keeps_its_logs_and_no_results(
    tmp_path: pathlib.Path,
    file_server: FileServer,
    image: pathlib.Path,
) -> None:
    command = "echo partial > derivatives/partial.txt && echo broken >&2 && exit 3"
    spec = _write_spec(directory=tmp_path / "operation", file_server=file_server, image=image, command=command)

    result = generic_stamped_capsule.execute(spec=spec, path=tmp_path / "capsule")

    capsule = result.capsule.path
    assert (result.outcome, result.exit_code) == ("failed", 3)
    assert not (capsule / "derivatives").exists()
    assert git(capsule, "ls-files", "derivatives") == ""
    assert "broken\n" in (capsule / "logs" / "run" / "duct_stderr").read_text()
    assert "[DATALAD RUNCMD]" in (capsule / "logs" / "failed_run_record.txt").read_text()
    assert (capsule / "logs" / "error.txt").read_text() == "run exited with 3, which is not one of [0].\n"
    assert json.loads((capsule / "logs" / "run.json").read_text())["exit_code"] == 3
    assert git(capsule, "log", "-1", "--format=%s").strip() == "Record checksums (failed)"
    assert git(capsule, "status", "--porcelain") == ""


def test_a_failure_replaces_the_results_of_an_earlier_run(
    tmp_path: pathlib.Path,
    file_server: FileServer,
    image: pathlib.Path,
) -> None:
    succeeding = _write_spec(directory=tmp_path / "operation", file_server=file_server, image=image)
    capsule = generic_stamped_capsule.execute(spec=succeeding, path=tmp_path / "capsule").capsule.path
    failing = _write_spec(directory=tmp_path / "operation", file_server=file_server, image=image, command="exit 1")

    result = generic_stamped_capsule.execute(spec=failing, path=capsule)

    assert result.outcome == "failed"
    assert git(capsule, "ls-files", "derivatives") == ""


def test_an_operation_that_outlives_its_time_limit_is_stopped(
    tmp_path: pathlib.Path,
    file_server: FileServer,
    image: pathlib.Path,
) -> None:
    command = "echo partial > derivatives/partial.txt && sleep 300"
    spec = _write_spec(
        directory=tmp_path / "operation",
        file_server=file_server,
        image=image,
        command=command,
        extra="timeout = 0.05",
    )

    result = generic_stamped_capsule.execute(spec=spec, path=tmp_path / "capsule")

    capsule = result.capsule.path
    assert (result.outcome, result.exit_code) == ("failed", generic_stamped_capsule.TIMEOUT_EXIT_CODE)
    assert not (capsule / "derivatives").exists()
    run = json.loads((capsule / "logs" / "run.json").read_text())
    assert (run["exit_code"], run["stopped"]) == (124, True)
    assert "generic-stamped-capsule-" not in pathlib.Path("/proc/mounts").read_text()


def test_the_code_of_an_operation_is_kept_and_recorded_as_its_input(
    tmp_path: pathlib.Path,
    file_server: FileServer,
    image: pathlib.Path,
) -> None:
    operation = tmp_path / "operation"
    operation.mkdir()
    (operation / "count.sh").write_text('find "$1" -type f | wc -l > derivatives/count.txt\n')
    spec = _write_spec(directory=operation, file_server=file_server, image=image, extra='code = ["count.sh"]')
    assert spec.text is not None
    spec = generic_stamped_capsule.parse_spec(
        text=spec.text.replace(json.dumps(CHECKSUMS), '["sh", "code/count.sh", "sourcedata/files"]'),
        directory=operation,
    )

    capsule = generic_stamped_capsule.execute(spec=spec, path=tmp_path / "capsule").capsule.path

    assert (capsule / "derivatives" / "count.txt").read_text().strip() == str(len(file_server.files))
    assert (capsule / "code" / "count.sh").read_text() == (operation / "count.sh").read_text()
    record = _run_record(capsule, grep="RUNCMD. checksums")
    assert record["inputs"] == ["code/count.sh", "sourcedata/files"]
    assert record["cmd"].endswith("-- sh code/count.sh sourcedata/files")

    identity = generic_stamped_capsule.read_provenance(capsule)["identity"]
    (operation / "count.sh").write_text('find "$1" -type f | wc -l > derivatives/files.txt\n')
    plans = [generic_stamped_capsule.plan_source(source=source, base=operation) for source in spec.sources]
    assert generic_stamped_capsule.run_identity(spec=spec, plans=plans) != identity


def test_a_claimed_capsule_reads_as_stalled_until_it_runs(
    tmp_path: pathlib.Path,
    file_server: FileServer,
    image: pathlib.Path,
) -> None:
    spec = _write_spec(directory=tmp_path / "operation", file_server=file_server, image=image)

    result = generic_stamped_capsule.execute(spec=spec, path=tmp_path / "capsule", claim_only=True)

    capsule = result.capsule.path
    assert (result.outcome, result.exit_code) == ("claimed", 0)
    assert generic_stamped_capsule.capsule_status(capsule) == "stalled"
    assert git(capsule, "log", "--format=%s").splitlines() == ["Submit checksums", "Start the capsule"]
    assert not (capsule / "sourcedata" / "files").exists()


def test_a_step_that_fails_before_the_operation_is_recorded_as_a_failed_run(
    tmp_path: pathlib.Path,
    file_server: FileServer,
) -> None:
    spec = _write_spec(directory=tmp_path / "operation", file_server=file_server, image="missing.sif")

    result = generic_stamped_capsule.execute(spec=spec, path=tmp_path / "capsule")

    capsule = result.capsule.path
    assert (result.outcome, result.exit_code) == ("failed", 1)
    assert "There is no image" in (capsule / "logs" / "error.txt").read_text()
    assert git(capsule, "log", "-1", "--format=%s").strip() == "Record checksums (failed)"
    assert git(capsule, "status", "--porcelain") == ""


def test_a_pushed_capsule_reruns_in_a_fresh_clone(
    tmp_path: pathlib.Path,
    file_server: FileServer,
    image: pathlib.Path,
) -> None:
    # An image that is served over the web is one that git-annex can download again.
    shutil.copyfile(image, file_server.directory / "alpine.sif")
    spec = _write_spec(
        directory=tmp_path / "operation",
        file_server=file_server,
        image=file_server.url_of("alpine.sif"),
    )
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--quiet", "--bare", str(remote)], check=True)
    capsule = generic_stamped_capsule.create_capsule(path=tmp_path / "capsule").path
    git(capsule, "remote", "add", "origin", str(remote))

    result = generic_stamped_capsule.execute(spec=spec, path=capsule, push_to="origin")

    assert result.outcome == "successful"
    branch = git(capsule, "symbolic-ref", "--short", "HEAD").strip()
    assert git(remote, "rev-parse", branch) == git(capsule, "rev-parse", "HEAD")
    assert "git-annex" in git(remote, "branch", "--format=%(refname:short)").split()

    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "--quiet", str(remote), str(clone)], check=True)
    generic_stamped_capsule.ensure_annex(root=clone, remote="origin")
    assert not (clone / "code" / "envs" / "alpine" / "image").exists()
    run_commit = git(clone, "log", "-1", "--format=%H", "--grep=RUNCMD. checksums").strip()
    # Without its results, the clone can only get them back by running the operation again.
    git(clone, "rm", "-r", "--quiet", "derivatives")
    git(clone, "commit", "--quiet", "-m", "Remove the results")

    rerun = subprocess.run(
        ["datalad", "rerun", "--assume-ready", "inputs", run_commit],
        cwd=clone,
        capture_output=True,
        text=True,
        check=False,
        env=tool_environment(),
    )

    assert rerun.returncode == 0, rerun.stdout + rerun.stderr
    assert (clone / "derivatives" / "sha256sums.txt").read_text() == _expected_checksums(file_server)
    assert git(clone, "log", "-1", "--format=%s").startswith("[DATALAD RUNCMD] checksums")
    assert git(clone, "status", "--porcelain") == ""
    assert git(clone, "annex", "find", "--in=here").splitlines() == ["code/envs/alpine/image"]


def test_a_claimed_run_is_completed_in_a_second_step(
    tmp_path: pathlib.Path,
    file_server: FileServer,
    image: pathlib.Path,
) -> None:
    spec = _write_spec(directory=tmp_path / "operation", file_server=file_server, image=image)

    claim = generic_stamped_capsule.claim_run(spec=spec, path=tmp_path / "capsule")

    assert claim is not None
    capsule = claim.capsule.path
    claimed = git(capsule, "rev-parse", "HEAD")
    assert generic_stamped_capsule.capsule_status(capsule) == "stalled"
    assert git(capsule, "log", "-1", "--format=%s").strip() == "Submit checksums"
    assert claim.provenance == generic_stamped_capsule.read_provenance(capsule)

    result = generic_stamped_capsule.complete_run(claim)

    assert (result.outcome, result.exit_code) == ("successful", 0)
    assert git(capsule, "merge-base", "--is-ancestor", claimed.strip(), "HEAD") == ""
    assert generic_stamped_capsule.claim_run(spec=spec, path=capsule) is None


def test_a_file_that_a_command_needs_on_disk_is_fetched_and_the_rest_stays_remote(
    tmp_path: pathlib.Path,
    file_server: FileServer,
    image: pathlib.Path,
) -> None:
    # Without a mount, an annexed file is a link without content, unless it is fetched.
    command = (
        "cat sourcedata/files/participants.tsv > derivatives/participants.tsv; "
        "test -e sourcedata/files/sub-01/sub-01_recording.dat || echo remote > derivatives/recording.txt"
    )
    spec = _write_spec(
        directory=tmp_path / "operation",
        file_server=file_server,
        image=image,
        command=command,
        extra='stream = "adapter"\nfetch = ["sourcedata/files/participants.tsv"]',
    )

    result = generic_stamped_capsule.execute(spec=spec, path=tmp_path / "capsule")

    capsule = result.capsule.path
    assert result.outcome == "successful"
    assert (capsule / "derivatives" / "participants.tsv").read_bytes() == file_server.files["participants.tsv"]
    assert (capsule / "derivatives" / "recording.txt").read_text() == "remote\n"
    assert git(capsule, "annex", "find", "--in=here").splitlines() == [
        "code/envs/alpine/image",
        "sourcedata/files/participants.tsv",
    ]
    record = _run_record(capsule, grep="RUNCMD. checksums")
    assert record["extra_inputs"] == ["code/envs/alpine/image", "sourcedata/files/participants.tsv"]
    assert record["cmd"].startswith(
        "generic-stamped-capsule stream --image code/envs/alpine/image --annex --option=--cleanenv --outputs",
    )
    assert not (capsule / "logs" / "fuse.log").exists()
    assert generic_stamped_capsule.read_provenance(capsule)["run"]["stream"] == "adapter"


def test_a_command_that_streams_by_itself_gets_the_git_directory_of_a_capsule_on_a_branch(
    tmp_path: pathlib.Path,
    file_server: FileServer,
    image: pathlib.Path,
) -> None:
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--quiet", "--bare", str(remote)], check=True)
    repository = tmp_path / "repository"
    repository.mkdir()
    git(repository, "init", "--quiet")
    git(repository, "commit", "--quiet", "--allow-empty", "-m", "Start main")
    git(repository, "remote", "add", "origin", str(remote))
    # What git-annex and datalad-fuse's adapter need of the image's view: the capsule's git
    # directory, which for a worktree is in the clone, and a configuration of git's own.
    command = (
        "(test -f .git/HEAD && test -d .git/annex && echo found || echo missing) > derivatives/git_directory.txt; "
        "env | grep '^GIT_CONFIG' | sort > derivatives/git_configuration.txt"
    )
    # Apptainer binds /tmp by default, where the tests keep the clone, which would hide a missing bind.
    options = ["--cleanenv", "--no-mount", "tmp"]

    def run_with(stream: str) -> pathlib.Path:
        spec = _write_spec(
            directory=tmp_path / "operation",
            file_server=file_server,
            image=image,
            command=command,
            extra=f'stream = "{stream}"',
            options=options,
        )
        capsule = repository / "capsules" / "checksums"
        result = generic_stamped_capsule.execute(spec=spec, path=capsule, branch="checksums")
        assert result.outcome == "successful"
        return capsule

    capsule = run_with("adapter")

    assert (capsule / "derivatives" / "git_directory.txt").read_text() == "found\n"
    configuration = dict(
        line.split("=", 1) for line in (capsule / "derivatives" / "git_configuration.txt").read_text().splitlines()
    )
    assert configuration["GIT_CONFIG_GLOBAL"] == "/dev/null"
    assert configuration["GIT_CONFIG_NOSYSTEM"] == "1"
    settings = {
        configuration[f"GIT_CONFIG_KEY_{index}"]: configuration[f"GIT_CONFIG_VALUE_{index}"]
        for index in range(int(configuration["GIT_CONFIG_COUNT"]))
    }
    assert settings == {
        "user.name": "Tests",
        "user.email": "tests@example.invalid",
        "remote.origin.annex-ignore": "true",
    }

    # A command that reads through the mount needs no git, and is given none.
    capsule = run_with("mount")

    assert (capsule / "derivatives" / "git_directory.txt").read_text() == "missing\n"
    assert (capsule / "derivatives" / "git_configuration.txt").read_text() == ""


@pytest.mark.parametrize("fetch", [[], ["sourcedata/files/participants.tsv"]])
def test_what_is_fetched_follows_the_specification_from_run_to_run(
    tmp_path: pathlib.Path,
    file_server: FileServer,
    image: pathlib.Path,
    fetch: list[str],
) -> None:
    fetching = _write_spec(
        directory=tmp_path / "operation",
        file_server=file_server,
        image=image,
        extra='fetch = ["sourcedata/files/sub-01/sub-01_notes.txt"]',
    )
    capsule = generic_stamped_capsule.execute(spec=fetching, path=tmp_path / "capsule").capsule.path
    changed = _write_spec(
        directory=tmp_path / "operation",
        file_server=file_server,
        image=image,
        extra=f"fetch = {json.dumps(fetch)}",
    )

    result = generic_stamped_capsule.execute(spec=changed, path=capsule)

    assert result.outcome == "successful"
    extra_inputs = _run_record(capsule, grep="RUNCMD. checksums")["extra_inputs"]
    assert extra_inputs == ["code/envs/alpine/image", *fetch]
    assert git(capsule, "status", "--porcelain") == ""
