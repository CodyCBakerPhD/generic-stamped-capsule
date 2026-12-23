import gzip
import json
import pathlib
import shutil
import subprocess

import pytest

import generic_stamped_capsule

from .conftest import FileServer, git, tool_environment

pytestmark = [pytest.mark.datalad, pytest.mark.container]

# The first step lists the files of the source and exits 1, which it names as an exit code that means it completed.
LIST = "cd sourcedata/files && find . -type f | sort > ../../derivatives/files.txt && exit 1"
CHECKSUM = "cd sourcedata/files && xargs sha256sum < ../../derivatives/files.txt > ../../derivatives/sums.txt"
STEPS = f"""
[run]
gzip = ["derivatives/sums.txt"]

[[steps]]
name = "list"
command = {json.dumps(LIST)}
outputs = ["derivatives/files.txt"]
exit_codes = [0, 1]
creates = ["derivatives/files.txt"]

[[steps]]
name = "checksum"
command = {json.dumps(CHECKSUM)}
inputs = ["derivatives/files.txt"]
outputs = ["derivatives/sums.txt"]
"""


def _write_spec(
    *,
    directory: pathlib.Path,
    file_server: FileServer,
    image: pathlib.Path | str,
    run: str,
) -> generic_stamped_capsule.Spec:
    directory.mkdir(parents=True, exist_ok=True)
    records = [file_server.record(path) for path in sorted(file_server.files)]
    (directory / "files.urls.jsonl").write_text("".join(json.dumps(record) + "\n" for record in records))
    (directory / "capsule.toml").write_text(
        f"""
[capsule]
name = "checksums"

[[sources]]
name = "files"
manifest = "files.urls.jsonl"

[container]
name = "alpine"
image = "{image}"
{run}
""",
    )
    return generic_stamped_capsule.load_spec(directory / "capsule.toml")


def _run_record(path: pathlib.Path, /, *, grep: str) -> dict:
    message = git(path, "log", "-1", "--format=%B", f"--grep={grep}")
    return json.loads(message.split("=== Do not change lines below ===")[1].split("^^^")[0])


def _rerun(path: pathlib.Path, commit: str, /) -> subprocess.CompletedProcess:
    return subprocess.run(
        ["datalad", "rerun", "--assume-ready", "inputs", commit],
        cwd=path,
        capture_output=True,
        text=True,
        check=False,
        env=tool_environment(),
    )


def test_each_step_is_a_recorded_run_of_its_own(
    tmp_path: pathlib.Path,
    file_server: FileServer,
    image: pathlib.Path,
) -> None:
    spec = _write_spec(directory=tmp_path / "operation", file_server=file_server, image=image, run=STEPS)

    result = generic_stamped_capsule.execute(spec=spec, path=tmp_path / "capsule")

    capsule = result.capsule.path
    assert (result.outcome, result.exit_code) == ("successful", 0)
    assert git(capsule, "log", "--format=%s").splitlines() == [
        "Record checksums (successful)",
        "[DATALAD RUNCMD] checksums: gzip",
        "[DATALAD RUNCMD] checksums: checksum",
        "[DATALAD RUNCMD] checksums: list",
        "[DATALAD] Configure containerized environment 'alpine'",
        "[DATALAD RUNCMD] Mint sourcedata/files from sourcedata/files.urls.jsonl",
        "Submit checksums",
        "Start the capsule",
    ]
    # The step that exited with 1 is committed with its exit code, which a rerun expects again.
    listing = _run_record(capsule, grep="RUNCMD. checksums: list")
    assert (listing["exit"], listing["outputs"]) == (1, ["derivatives/files.txt"])
    checksum = _run_record(capsule, grep="RUNCMD. checksums: checksum")
    assert (checksum.get("exit", 0), checksum["inputs"]) == (0, ["sourcedata/files", "derivatives/files.txt"])
    assert _run_record(capsule, grep="RUNCMD. checksums: gzip")["cmd"] == (
        "generic-stamped-capsule gzip derivatives/sums.txt"
    )

    sums = (capsule / "derivatives" / "sums.txt").read_bytes()
    assert gzip.decompress((capsule / "derivatives" / "sums.txt.gz").read_bytes()) == sums
    assert len(sums.splitlines()) == len(file_server.files)
    for step in ("list", "checksum"):
        assert (capsule / "logs" / step / "duct_info.json").is_file()
    run = json.loads((capsule / "logs" / "run.json").read_text())
    assert [(step["name"], step["exit_code"], step["completed"]) for step in run["steps"]] == [
        ("list", 1, True),
        ("checksum", 0, True),
    ]
    usage = generic_stamped_capsule.run_usage(capsule)
    assert usage["wall_clock_seconds"] is not None
    assert usage["peak_rss_bytes"] is not None
    assert generic_stamped_capsule.read_provenance(capsule)["run"]["gzip"] == ["derivatives/sums.txt"]
    assert git(capsule, "status", "--porcelain") == ""


def test_the_steps_rerun_one_by_one_in_a_fresh_clone(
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
        run=STEPS,
    )
    remote = tmp_path / "remote.git"
    subprocess.run(["git", "init", "--quiet", "--bare", str(remote)], check=True)
    capsule = generic_stamped_capsule.create_capsule(path=tmp_path / "capsule").path
    git(capsule, "remote", "add", "origin", str(remote))
    assert generic_stamped_capsule.execute(spec=spec, path=capsule, push_to="origin").outcome == "successful"
    expected = (capsule / "derivatives" / "sums.txt").read_bytes()

    clone = tmp_path / "clone"
    subprocess.run(["git", "clone", "--quiet", str(remote), str(clone)], check=True)
    generic_stamped_capsule.ensure_annex(root=clone, remote="origin")
    commits = {
        step: git(clone, "log", "-1", "--format=%H", f"--grep=RUNCMD. checksums: {step}$").strip()
        for step in ("list", "checksum", "gzip")
    }
    git(clone, "rm", "-r", "--quiet", "derivatives")
    git(clone, "commit", "--quiet", "-m", "Remove the results")

    for step, commit in commits.items():
        rerun = _rerun(clone, commit)
        assert rerun.returncode == 0, f"{step}: {rerun.stdout}{rerun.stderr}"

    assert (clone / "derivatives" / "sums.txt").read_bytes() == expected
    assert gzip.decompress((clone / "derivatives" / "sums.txt.gz").read_bytes()) == expected
    assert git(clone, "status", "--porcelain") == ""


def test_a_step_that_fails_removes_what_the_steps_before_it_wrote(
    tmp_path: pathlib.Path,
    file_server: FileServer,
    image: pathlib.Path,
) -> None:
    failing = STEPS.replace(json.dumps(CHECKSUM), json.dumps("echo partial > derivatives/sums.txt && exit 2"))
    spec = _write_spec(directory=tmp_path / "operation", file_server=file_server, image=image, run=failing)

    result = generic_stamped_capsule.execute(spec=spec, path=tmp_path / "capsule")

    capsule = result.capsule.path
    assert (result.outcome, result.exit_code) == ("failed", 2)
    # The first step's record stays in the history, and its output is removed from the capsule.
    assert "[DATALAD RUNCMD] checksums: list" in git(capsule, "log", "--format=%s").splitlines()
    assert git(capsule, "ls-files", "derivatives") == ""
    assert not (capsule / "derivatives").exists()
    assert (capsule / "logs" / "error.txt").read_text() == "checksum exited with 2, which is not one of [0].\n"
    assert '"exit": 2' in (capsule / "logs" / "failed_run_record.txt").read_text()
    run = json.loads((capsule / "logs" / "run.json").read_text())
    assert [(step["name"], step["completed"]) for step in run["steps"]] == [("list", True), ("checksum", False)]
    assert git(capsule, "log", "-1", "--format=%s").strip() == "Record checksums (failed)"
    assert git(capsule, "status", "--porcelain") == ""


def test_a_step_that_does_not_write_what_it_creates_fails(
    tmp_path: pathlib.Path,
    file_server: FileServer,
    image: pathlib.Path,
) -> None:
    run = STEPS.replace(json.dumps(LIST), json.dumps("exit 1"))
    spec = _write_spec(directory=tmp_path / "operation", file_server=file_server, image=image, run=run)

    result = generic_stamped_capsule.execute(spec=spec, path=tmp_path / "capsule")

    capsule = result.capsule.path
    assert (result.outcome, result.exit_code) == ("failed", 1)
    assert (capsule / "logs" / "error.txt").read_text() == (
        "list exited with 1, but did not write derivatives/files.txt.\n"
    )
    assert [step["name"] for step in json.loads((capsule / "logs" / "run.json").read_text())["steps"]] == ["list"]


@pytest.mark.parametrize(
    ("command", "gzipped", "outcome", "error"),
    [
        # Compressible results over the limit are kept gzipped only.
        ("yes x | head -c 5000 > derivatives/big.txt", True, "successful", None),
        # Results over the limit that are not gzipped fail the run.
        ("yes x | head -c 5000 > derivatives/big.txt", False, "failed", "derivatives/big.txt (5000 bytes)"),
        # So do results that are over it even gzipped.
        ("head -c 5000 /dev/urandom > derivatives/big.txt", True, "failed", "gzip failed"),
    ],
)
def test_a_size_limit_keeps_large_results_gzipped_or_fails_the_run(
    tmp_path: pathlib.Path,
    file_server: FileServer,
    image: pathlib.Path,
    *,
    command: str,
    gzipped: bool,
    outcome: str,
    error: str | None,
) -> None:
    gzip_line = 'gzip = ["derivatives/big.txt"]' if gzipped else ""
    run = f"""
[run]
size_limit = 1000
{gzip_line}

[[steps]]
name = "write"
command = {json.dumps(command)}
outputs = ["derivatives/big.txt"]
"""
    spec = _write_spec(directory=tmp_path / "operation", file_server=file_server, image=image, run=run)

    result = generic_stamped_capsule.execute(spec=spec, path=tmp_path / "capsule")

    capsule = result.capsule.path
    assert result.outcome == outcome
    if error is None:
        assert not (capsule / "derivatives" / "big.txt").exists()
        assert gzip.decompress((capsule / "derivatives" / "big.txt.gz").read_bytes()) == b"x\n" * 2500
        assert git(capsule, "ls-files", "derivatives").splitlines() == ["derivatives/big.txt.gz"]
    else:
        assert error in (capsule / "logs" / "error.txt").read_text()
        assert git(capsule, "ls-files", "derivatives") == ""
    assert git(capsule, "status", "--porcelain") == ""


def test_claiming_a_run_again_removes_what_the_last_one_wrote(
    tmp_path: pathlib.Path,
    file_server: FileServer,
    image: pathlib.Path,
) -> None:
    spec = _write_spec(directory=tmp_path / "operation", file_server=file_server, image=image, run=STEPS)
    capsule = generic_stamped_capsule.execute(spec=spec, path=tmp_path / "capsule").capsule.path

    claim = generic_stamped_capsule.claim_run(spec=spec, path=capsule, force=True)

    assert claim is not None
    # Each file the run wrote is removed, and so is the directory that held only them.
    assert not (capsule / "derivatives").exists()
    assert git(capsule, "ls-files", "derivatives") == ""
    assert generic_stamped_capsule.capsule_status(capsule) == "stalled"


def test_a_claimed_run_is_completed_one_phase_at_a_time_from_the_capsule(
    tmp_path: pathlib.Path,
    file_server: FileServer,
    image: pathlib.Path,
) -> None:
    spec = _write_spec(directory=tmp_path / "operation", file_server=file_server, image=image, run=STEPS)
    claimed = generic_stamped_capsule.claim_run(spec=spec, path=tmp_path / "capsule")
    assert claimed is not None
    capsule = claimed.capsule.path

    # Each phase is given the run as the capsule holds it, as a process of its own would read it.
    claim = generic_stamped_capsule.open_claim(path=capsule)
    assert claim.spec.operation.steps == spec.operation.steps
    assert [plan.digest for plan in claim.plans] == [plan.digest for plan in claimed.plans]
    assert claim.provenance == claimed.provenance

    generic_stamped_capsule.mint_sources(claim)
    assert git(capsule, "log", "-1", "--format=%s").strip() == (
        "[DATALAD RUNCMD] Mint sourcedata/files from sourcedata/files.urls.jsonl"
    )
    minted = git(capsule, "rev-parse", "HEAD")
    # A source that is minted from the manifest the capsule holds is left alone.
    generic_stamped_capsule.mint_sources(generic_stamped_capsule.open_claim(path=capsule))
    assert git(capsule, "rev-parse", "HEAD") == minted

    assert generic_stamped_capsule.run_claimed(generic_stamped_capsule.open_claim(path=capsule)) == 0
    assert git(capsule, "log", "-1", "--format=%s").strip() == "[DATALAD RUNCMD] checksums: gzip"
    assert json.loads((capsule / "logs" / "run.json").read_text())["exit_code"] == 0

    result = generic_stamped_capsule.record_run(generic_stamped_capsule.open_claim(path=capsule))
    assert (result.outcome, result.exit_code) == ("successful", 0)
    assert git(capsule, "log", "-1", "--format=%s").strip() == "Record checksums (successful)"
    assert git(capsule, "status", "--porcelain") == ""


def test_a_run_that_stops_at_its_sources_is_recorded_as_failed(
    tmp_path: pathlib.Path,
    file_server: FileServer,
    image: pathlib.Path,
) -> None:
    spec = _write_spec(directory=tmp_path / "operation", file_server=file_server, image=image, run=STEPS)
    # A file without a digest whose URL does not answer cannot be minted.
    missing = {"path": "missing.dat", "url": file_server.url_of("missing.dat")}
    with (tmp_path / "operation" / "files.urls.jsonl").open("a") as manifest:
        manifest.write(json.dumps(missing) + "\n")
    claimed = generic_stamped_capsule.claim_run(spec=spec, path=tmp_path / "capsule")
    assert claimed is not None
    capsule = claimed.capsule.path

    claim = generic_stamped_capsule.open_claim(path=capsule)
    with pytest.raises(generic_stamped_capsule.MintError):
        generic_stamped_capsule.mint_sources(claim)
    result = generic_stamped_capsule.record_run(claim)

    assert (result.outcome, result.exit_code) == ("failed", 1)
    assert (capsule / "logs" / "error.txt").read_text().startswith("MintError: ")
    assert json.loads((capsule / "logs" / "run.json").read_text())["exit_code"] == 1
    assert git(capsule, "status", "--porcelain") == ""


def test_a_directory_without_a_claimed_run_cannot_be_opened(tmp_path: pathlib.Path) -> None:
    capsule = generic_stamped_capsule.create_capsule(path=tmp_path / "capsule").path

    with pytest.raises(generic_stamped_capsule.CapsuleError, match=r"no code/capsule\.toml"):
        generic_stamped_capsule.open_claim(path=capsule)
