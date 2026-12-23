import gzip
import json
import os
import pathlib

import pytest

import generic_stamped_capsule


def test_the_same_file_always_gives_the_same_gzipped_copy(tmp_path: pathlib.Path) -> None:
    first, second = tmp_path / "first" / "results.jsonl", tmp_path / "second" / "results.jsonl"
    for path in (first, second):
        path.parent.mkdir()
        path.write_bytes(b'{"id": "X"}\n' * 1000)

    results = [generic_stamped_capsule.gzip_file(path=path) for path in (first, second)]

    assert results[0].gzipped_path == first.with_name("results.jsonl.gz")
    assert results[0].gzipped_path.read_bytes() == results[1].gzipped_path.read_bytes()
    assert gzip.decompress(results[0].gzipped_path.read_bytes()) == first.read_bytes()
    # The copy holds neither the file's name nor a time.
    assert b"results" not in results[0].gzipped_path.read_bytes()
    assert results[0].gzipped_path.read_bytes()[4:8] == b"\x00\x00\x00\x00"
    assert (results[0].size, results[0].kept) == (12000, True)


def test_a_file_over_the_size_limit_is_kept_gzipped_only(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "results.jsonl"
    path.write_bytes(b"x\n" * 5000)

    result = generic_stamped_capsule.gzip_file(path=path, size_limit_bytes=1000)

    assert not result.kept
    assert not path.exists()
    assert gzip.decompress(result.gzipped_path.read_bytes()) == b"x\n" * 5000


def test_a_file_over_the_size_limit_even_gzipped_is_refused(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "noise.bin"
    path.write_bytes(os.urandom(5000))

    with pytest.raises(generic_stamped_capsule.SizeLimitError, match="even gzipped"):
        generic_stamped_capsule.gzip_file(path=path, size_limit_bytes=1000)

    assert path.exists()
    assert not path.with_name("noise.bin.gz").exists()


def test_the_gzip_command_is_what_a_run_record_runs(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.chdir(tmp_path)
    pathlib.Path("results.jsonl").write_bytes(b"x\n" * 5000)

    assert generic_stamped_capsule.main(["gzip", "--limit", "1000", "results.jsonl"]) == 0
    assert "kept gzipped only" in capsys.readouterr().out
    assert generic_stamped_capsule.main(["gzip", "--limit", "10", "results.jsonl.gz"]) == 1
    assert "even gzipped" in capsys.readouterr().err


@pytest.mark.parametrize(
    ("records", "expected"),
    [
        ({}, {"wall_clock_seconds": None, "peak_rss_bytes": None}),
        # A capsule of a single run, as capsules were before they had steps.
        ({"duct_info.json": (12.34, 100)}, {"wall_clock_seconds": 12.3, "peak_rss_bytes": 100}),
        (
            {"validate/duct_info.json": (12.34, 100), "summarize/duct_info.json": (1.0, 300)},
            {"wall_clock_seconds": 13.3, "peak_rss_bytes": 300},
        ),
    ],
)
def test_the_usage_of_a_run_adds_up_its_steps(
    tmp_path: pathlib.Path,
    records: dict[str, tuple[float, int]],
    expected: dict,
) -> None:
    for relative, (wall_clock_time, peak_rss) in records.items():
        path = tmp_path / "logs" / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        summary = {"wall_clock_time": wall_clock_time, "peak_rss": peak_rss}
        path.write_text(json.dumps({"execution_summary": summary}))

    assert generic_stamped_capsule.run_usage(tmp_path) == expected
