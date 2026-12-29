import pytest

import generic_stamped_capsule

SHA256 = "8d1e87886816241d34c0ca248fc564d325c3aae1a35d0b22e01900ab1bd1a442"
MD5 = "0ad86bddb4a52602f21bdf403af5462c"
URL = "https://example.org/files/a.nwb"


def test_a_full_record_is_read() -> None:
    record = generic_stamped_capsule.parse_record({"path": "sub-01/a.nwb", "url": URL, "size": 12, "sha256": SHA256})

    assert record == generic_stamped_capsule.Record(
        path="sub-01/a.nwb",
        urls=(URL,),
        size=12,
        algorithm="sha256",
        digest=SHA256,
    )
    assert record.url == URL


def test_a_record_needs_only_a_path_and_a_url() -> None:
    record = generic_stamped_capsule.parse_record({"path": "a.nwb", "url": URL})

    assert (record.size, record.algorithm, record.digest) == (None, None, None)


def test_several_urls_keep_their_order() -> None:
    mirror = "http://mirror.example.org/a.nwb"

    record = generic_stamped_capsule.parse_record({"path": "a.nwb", "urls": [URL, mirror]})

    assert record.urls == (URL, mirror)
    assert record.url == URL


def test_other_keys_are_left_alone() -> None:
    record = generic_stamped_capsule.parse_record({"path": "a.nwb", "url": URL, "encodingFormat": "application/x-nwb"})

    assert record.path == "a.nwb"


def test_a_size_given_as_digits_is_a_number() -> None:
    record = generic_stamped_capsule.parse_record({"path": "a.nwb", "url": URL, "size": "12"})

    assert record.size == 12


@pytest.mark.parametrize(
    ("algorithm", "digest"),
    [("sha256", SHA256), ("md5", MD5), ("sha1", "a" * 40), ("sha512", "b" * 128)],
)
def test_each_digest_names_its_algorithm(algorithm: str, digest: str) -> None:
    record = generic_stamped_capsule.parse_record({"path": "a.nwb", "url": URL, algorithm: digest})

    assert (record.algorithm, record.digest) == (algorithm, digest)
    assert algorithm in generic_stamped_capsule.DIGEST_BACKENDS


@pytest.mark.parametrize(
    "raw",
    [
        "a.nwb",
        {"url": URL},
        {"path": "", "url": URL},
        {"path": "/absolute/a.nwb", "url": URL},
        {"path": "../a.nwb", "url": URL},
        {"path": "sub-01//a.nwb", "url": URL},
        {"path": "sub-01/./a.nwb", "url": URL},
        {"path": ".git/config", "url": URL},
        {"path": "a\nb.nwb", "url": URL},
        {"path": "a.nwb"},
        {"path": "a.nwb", "url": URL, "urls": [URL]},
        {"path": "a.nwb", "urls": []},
        {"path": "a.nwb", "urls": URL},
        {"path": "a.nwb", "url": "s3://bucket/a.nwb"},
        {"path": "a.nwb", "url": "file:///tmp/a.nwb"},
        {"path": "a.nwb", "url": "https://example.org/a b.nwb"},
        {"path": "a.nwb", "url": "https:///a.nwb"},
        {"path": "a.nwb", "url": URL, "size": -1},
        {"path": "a.nwb", "url": URL, "size": 1.5},
        {"path": "a.nwb", "url": URL, "size": True},
        {"path": "a.nwb", "url": URL, "sha256": "abc"},
        {"path": "a.nwb", "url": URL, "sha256": SHA256.upper()},
        {"path": "a.nwb", "url": URL, "sha256": SHA256, "md5": MD5},
    ],
)
def test_a_record_that_cannot_be_minted_is_refused(raw: object) -> None:
    with pytest.raises(generic_stamped_capsule.RecordError):
        generic_stamped_capsule.parse_record(raw)


def _record(path: str, /, **fields: object) -> generic_stamped_capsule.Record:
    return generic_stamped_capsule.parse_record({"path": path, "url": f"https://example.org/{path}", **fields})


def test_distinct_files_make_one_tree() -> None:
    generic_stamped_capsule.check_records([_record("a.nwb"), _record("sub-01/a.nwb"), _record("sub-01/b.nwb")])


@pytest.mark.parametrize(
    "paths",
    [
        ["a.nwb", "a.nwb"],
        ["sub-01", "sub-01/a.nwb"],
        ["sub-01/ses-01/a.nwb", "sub-01/ses-01"],
    ],
)
def test_paths_that_clash_are_refused(paths: list[str]) -> None:
    with pytest.raises(generic_stamped_capsule.RecordError):
        generic_stamped_capsule.check_records([_record(path) for path in paths])


def test_the_digest_does_not_depend_on_the_order_of_the_records() -> None:
    records = [_record("a.nwb", size=1, sha256=SHA256), _record("b.nwb")]

    assert generic_stamped_capsule.records_digest(records) == generic_stamped_capsule.records_digest(records[::-1])


def test_a_new_url_for_the_same_content_is_not_a_change() -> None:
    original = generic_stamped_capsule.parse_record({"path": "a.nwb", "url": URL, "size": 1, "sha256": SHA256})
    moved = generic_stamped_capsule.parse_record(
        {"path": "a.nwb", "url": "https://elsewhere.example.org/a.nwb", "size": 1, "sha256": SHA256},
    )

    assert generic_stamped_capsule.records_digest([moved]) == generic_stamped_capsule.records_digest([original])


@pytest.mark.parametrize(
    "changed",
    [
        {"path": "b.nwb", "url": URL, "size": 1, "sha256": SHA256},
        {"path": "a.nwb", "url": URL, "size": 2, "sha256": SHA256},
        {"path": "a.nwb", "url": URL, "size": 1, "sha256": "0" * 64},
    ],
)
def test_a_change_of_content_changes_the_digest(changed: dict) -> None:
    original = generic_stamped_capsule.parse_record({"path": "a.nwb", "url": URL, "size": 1, "sha256": SHA256})

    changed_digest = generic_stamped_capsule.records_digest([generic_stamped_capsule.parse_record(changed)])

    assert changed_digest != generic_stamped_capsule.records_digest([original])


def test_a_file_without_a_digest_is_identified_by_its_url() -> None:
    here = generic_stamped_capsule.parse_record({"path": "a.nwb", "url": URL})
    there = generic_stamped_capsule.parse_record({"path": "a.nwb", "url": "https://elsewhere.example.org/a.nwb"})

    assert generic_stamped_capsule.records_digest([here]) != generic_stamped_capsule.records_digest([there])


@pytest.mark.parametrize(
    "raw",
    [
        {"path": "a.nwb", "url": URL},
        {"path": "sub-01/a.nwb", "url": URL, "size": 12, "sha256": SHA256},
        {"path": "a.nwb", "urls": [URL, "https://mirror.example.org/a.nwb"], "md5": MD5},
        {"path": "a.nwb", "url": URL, "size": 0},
    ],
)
def test_a_record_is_written_as_it_is_read(raw: dict) -> None:
    record = generic_stamped_capsule.parse_record(raw)

    assert generic_stamped_capsule.record_as_object(record) == raw
    assert generic_stamped_capsule.parse_record(generic_stamped_capsule.record_as_object(record)) == record
