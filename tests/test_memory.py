import pathlib
import subprocess
import sys

import pytest

import generic_stamped_capsule

MIB = 1024**2
# Fills a GiB, so that every page of it is held.
NEEDS_A_GIB = "data = b'x' * 1024**3"


def test_no_reserve_means_no_cap() -> None:
    assert generic_stamped_capsule.memory_limit_bytes(0) is None


def test_a_reserve_of_more_than_the_machine_has_is_refused() -> None:
    with pytest.raises(generic_stamped_capsule.MemoryCapError, match=r"no more than the 1e\+06 GiB of memory"):
        generic_stamped_capsule.memory_limit_bytes(1e6)


@pytest.mark.datalad
def test_a_run_that_cannot_be_capped_is_refused_before_it_is_claimed(tmp_path: pathlib.Path) -> None:
    (tmp_path / "files.urls.jsonl").write_text('{"path": "a.txt", "url": "https://example.org/a.txt", "size": 1}\n')
    (tmp_path / "capsule.toml").write_text(
        '[capsule]\nname = "capped"\n[[sources]]\nname = "files"\nmanifest = "files.urls.jsonl"\n'
        '[container]\nname = "alpine"\nimage = "alpine.sif"\n[run]\ncommand = "true"\n',
    )
    spec = generic_stamped_capsule.load_spec(tmp_path / "capsule.toml")

    with pytest.raises(generic_stamped_capsule.MemoryCapError):
        generic_stamped_capsule.claim_run(spec=spec, path=tmp_path / "capsule", memory_reserve_gib=1e6)

    assert not (tmp_path / "capsule").exists()


def test_a_capped_command_that_needs_more_is_stopped_and_counted() -> None:
    # GitHub-hosted runners, where the tests run, can cap memory. Elsewhere this is skipped.
    try:
        with generic_stamped_capsule.memory_cap(256 * MIB) as cap:
            fits = subprocess.run(
                cap.command(["cat", "/proc/self/cgroup"]),
                capture_output=True,
                text=True,
                check=False,
            )
            needs_more = subprocess.run(
                cap.command([sys.executable, "-c", NEEDS_A_GIB]),
                capture_output=True,
                text=True,
                check=False,
            )
            usage = cap.usage()
            directory: pathlib.Path = cap.directory
    except generic_stamped_capsule.MemoryCapError as error:
        pytest.skip(f"This machine cannot cap memory: {error}")
    assert fits.returncode == 0, fits.stderr
    assert fits.stdout.strip().endswith(f"/{directory.name}")
    # The kernel stops the command, and only the command: this process goes on.
    assert needs_more.returncode == -9
    assert usage["limit_bytes"] == 256 * MIB
    assert usage["oom_kills"] >= 1
    assert usage["peak_bytes"] is None or usage["peak_bytes"] <= 256 * MIB
    assert not directory.exists()
