import pathlib

import pytest

import generic_stamped_capsule

CAPSULE = """
[capsule]
name = "checksums"
"""
SOURCES = """
[[sources]]
name = "files"
manifest = "files.urls.jsonl"
"""
CONTAINER = """
[container]
name = "alpine"
image = "docker://alpine:3.20"
"""
RUN = """
[run]
command = "sha256sum sourcedata/files/* > derivatives/sha256sums.txt"
"""
MINIMAL = CAPSULE + SOURCES + CONTAINER + RUN

FULL = """
[capsule]
name = "dandi+validate"
description = "dandi validate of Dandiset 000628"

[[sources]]
name = "000628"
manifest = "https://dandiarchive.s3.amazonaws.com/dandisets/000628/draft/assets.jsonld"
format = "dandi"
unsupported = "skip"
url = "https://dandiarchive.org/dandiset/000628/draft"
version = "draft"

[[sources]]
name = "reference"
manifest = "reference.urls.jsonl"

[container]
name = "dandi-validation"
image = "oras://ghcr.io/dandi-validations/dandi-validation:sif-d0.82.0"
options = ["--cleanenv", "--nv"]

[run]
command = ["bash", "code/run.sh", "sourcedata/000628"]
code = ["run.sh", "params/default.json"]
outputs = ["derivatives", "intermediate"]
timeout = 330
"""


def test_a_minimal_specification_takes_the_defaults() -> None:
    spec = generic_stamped_capsule.parse_spec(text=MINIMAL)

    assert spec.name == "checksums"
    assert spec.description == ""
    assert spec.sources == (generic_stamped_capsule.Source(name="files", manifest="files.urls.jsonl"),)
    assert spec.sources[0].format_name == "urls"
    assert spec.container == generic_stamped_capsule.Container(name="alpine", image="docker://alpine:3.20")
    assert spec.container.options == ("--cleanenv",)
    assert spec.operation.outputs == ("derivatives",)
    assert spec.operation.time_limit_minutes == 0
    assert spec.inputs == ["sourcedata/files"]
    assert spec.text == MINIMAL


def test_a_full_specification_is_read() -> None:
    spec = generic_stamped_capsule.parse_spec(text=FULL, directory=pathlib.Path("/operations/validate"))

    assert spec.description == "dandi validate of Dandiset 000628"
    assert [source.name for source in spec.sources] == ["000628", "reference"]
    assert spec.sources[0] == generic_stamped_capsule.Source(
        name="000628",
        manifest="https://dandiarchive.s3.amazonaws.com/dandisets/000628/draft/assets.jsonld",
        format_name="dandi",
        unsupported="skip",
        url="https://dandiarchive.org/dandiset/000628/draft",
        version="draft",
    )
    assert spec.container.options == ("--cleanenv", "--nv")
    (step,) = spec.operation.steps
    assert step == generic_stamped_capsule.Step(
        name="run",
        command=["bash", "code/run.sh", "sourcedata/000628"],
        outputs=("derivatives", "intermediate"),
    )
    assert spec.operation.time_limit_minutes == 330
    assert spec.operation.outputs == ("derivatives", "intermediate")
    assert spec.directory == pathlib.Path("/operations/validate")


def test_code_is_copied_flat_and_recorded_as_input_with_every_source() -> None:
    spec = generic_stamped_capsule.parse_spec(text=FULL)

    assert spec.code_paths == ["code/run.sh", "code/default.json"]
    assert spec.inputs == ["code/run.sh", "code/default.json", "sourcedata/000628", "sourcedata/reference"]


def test_inputs_that_are_given_replace_the_defaults() -> None:
    spec = generic_stamped_capsule.parse_spec(text=MINIMAL + 'inputs = ["sourcedata/files/sub-01"]\n')

    assert spec.inputs == ["sourcedata/files/sub-01"]


@pytest.mark.parametrize(
    ("old", "new", "reported"),
    [
        ("[capsule]", "[capsules]", "unknown tables"),
        ('name = "checksums"', 'name = "check sums"', r"\[capsule\] name"),
        ('name = "checksums"', 'title = "checksums"', "unknown keys"),
        ('name = "files"\n', "", "lacks: name"),
        ('name = "files"', 'name = "../files"', "source's name"),
        ('manifest = "files.urls.jsonl"', 'manifest = "files.urls.jsonl"\nformat = "bids"', "Unknown manifest format"),
        ('manifest = "files.urls.jsonl"', 'manifest = "files.urls.jsonl"\nunsupported = "ignore"', "unsupported"),
        ('name = "alpine"', 'name = "al pine"', "container's name"),
        ('image = "docker://alpine:3.20"', 'image = "docker://alpine:3.20"\noptions = "--nv"', "options"),
        ("command = ", "script = ", "unknown keys"),
        (
            'command = "sha256sum sourcedata/files/* > derivatives/sha256sums.txt"',
            'command = " "',
            "must be a shell script",
        ),
        (
            'command = "sha256sum sourcedata/files/* > derivatives/sha256sums.txt"',
            "command = []",
            "must be a shell script",
        ),
        (
            'command = "sha256sum sourcedata/files/* > derivatives/sha256sums.txt"',
            'command = ["sha256sum", 5]',
            "must be",
        ),
        ("[run]", '[run]\ncode = ["a/run.sh", "b/run.sh"]', "distinct names"),
        ("[run]", '[run]\ncode = ["capsule.toml"]', "distinct names"),
        ("[run]", '[run]\noutputs = ["../elsewhere"]', "inside the capsule"),
        ("[run]", "[run]\noutputs = []", "at least one path"),
        ("[run]", '[run]\ninputs = ["/etc/passwd"]', "inside the capsule"),
        ("[run]", "[run]\ntimeout = -5", "timeout"),
        ("[run]", '[run]\ntimeout = "long"', "timeout"),
    ],
)
def test_a_specification_that_does_not_say_what_to_run_is_refused(old: str, new: str, reported: str) -> None:
    assert old in MINIMAL

    with pytest.raises(generic_stamped_capsule.SpecError, match=reported):
        generic_stamped_capsule.parse_spec(text=MINIMAL.replace(old, new, 1))


@pytest.mark.parametrize(
    ("text", "reported"),
    [
        ("[capsule", "not TOML"),
        (MINIMAL.replace("[[sources]]", "[[inputs]]"), "unknown tables"),
        (SOURCES + CONTAINER + RUN, "needs a .capsule. table"),
        (CAPSULE + CONTAINER + RUN, "at least one"),
        (CAPSULE + SOURCES + RUN, "needs a .container. table"),
        (CAPSULE + SOURCES + CONTAINER, "needs a .run. table"),
        (MINIMAL + '\n[[sources]]\nname = "files"\nmanifest = "again.urls.jsonl"\n', "name of its own"),
    ],
)
def test_a_specification_that_lacks_a_part_is_refused(text: str, reported: str) -> None:
    with pytest.raises(generic_stamped_capsule.SpecError, match=reported):
        generic_stamped_capsule.parse_spec(text=text)


def test_a_specification_is_loaded_from_its_file(tmp_path: pathlib.Path) -> None:
    path = tmp_path / "operation" / "capsule.toml"
    path.parent.mkdir()
    path.write_text(MINIMAL)

    spec = generic_stamped_capsule.load_spec(path)

    assert spec.name == "checksums"
    assert spec.directory == path.parent.resolve()


def test_a_missing_specification_is_refused(tmp_path: pathlib.Path) -> None:
    with pytest.raises(generic_stamped_capsule.SpecError, match="no specification"):
        generic_stamped_capsule.load_spec(tmp_path / "capsule.toml")


def test_more_files_of_a_source_are_read_as_url_records() -> None:
    files = 'files = [{ path = "dandiset.yaml", url = "https://example.org/dandiset.yaml" }]\n'

    spec = generic_stamped_capsule.parse_spec(text=CAPSULE + SOURCES + files + CONTAINER + RUN)

    assert spec.sources[0].files == (
        generic_stamped_capsule.Record(path="dandiset.yaml", urls=("https://example.org/dandiset.yaml",)),
    )


@pytest.mark.parametrize(
    ("files", "reported"),
    [
        ('files = "dandiset.yaml"', "list of URL records"),
        ('files = [{ path = "dandiset.yaml" }]', "must give either"),
        ('files = [{ path = "../dandiset.yaml", url = "https://example.org/dandiset.yaml" }]', "must be relative"),
    ],
)
def test_more_files_that_cannot_be_minted_are_refused(files: str, reported: str) -> None:
    with pytest.raises(generic_stamped_capsule.SpecError, match=reported):
        generic_stamped_capsule.parse_spec(text=CAPSULE + SOURCES + files + "\n" + CONTAINER + RUN)


def test_an_operation_that_streams_by_itself_says_so_and_what_it_needs_on_disk() -> None:
    run = RUN + 'stream = "adapter"\nfetch = ["sourcedata/files/dandiset.yaml"]\n'

    spec = generic_stamped_capsule.parse_spec(text=CAPSULE + SOURCES + CONTAINER + run)

    assert spec.operation.stream == "adapter"
    assert spec.operation.fetch == ("sourcedata/files/dandiset.yaml",)
    assert generic_stamped_capsule.parse_spec(text=MINIMAL).operation.stream == "mount"
    assert generic_stamped_capsule.STREAM_MODES == ("mount", "adapter")


def test_a_consumer_adds_to_the_description_of_its_capsules() -> None:
    extra = """
[dataset_description]
Name = "DANDI Validations: dandi validate of Dandiset 000628"

[[dataset_description.GeneratedBy]]
Name = "dandi validate"
Version = "bec91fa"

[dataset_description.DandiValidations]
dandiset_id = "000628"
assets = 12
"""

    spec = generic_stamped_capsule.parse_spec(text=MINIMAL + extra)

    assert spec.dataset_description == {
        "Name": "DANDI Validations: dandi validate of Dandiset 000628",
        "GeneratedBy": [{"Name": "dandi validate", "Version": "bec91fa"}],
        "DandiValidations": {"dandiset_id": "000628", "assets": 12},
    }
    assert generic_stamped_capsule.parse_spec(text=MINIMAL).dataset_description == {}


@pytest.mark.parametrize(
    ("addition", "reported"),
    [
        ('[run2]\nstream = "adapter"', "unknown tables"),
        ('stream = "fuse"', "stream must be one of mount, adapter"),
        ('fetch = "sourcedata/files/dandiset.yaml"', r"\[run\] fetch"),
        ('fetch = ["../dandiset.yaml"]', "inside the capsule"),
        ('[dataset_description]\nStampedCapsule = { name = "mine" }', "cannot set what the framework writes"),
        ('[dataset_description]\nDatasetType = "raw"', "cannot set what the framework writes"),
        ('[dataset_description]\nGeneratedBy = "dandi validate"', "must be a list of tables"),
        ('[dataset_description]\nSourceDatasets = ["https://example.org"]', "must be a list of tables"),
    ],
)
def test_what_the_framework_does_not_know_of_a_run_is_refused(addition: str, reported: str) -> None:
    with pytest.raises(generic_stamped_capsule.SpecError, match=reported):
        generic_stamped_capsule.parse_spec(text=MINIMAL + addition + "\n")


STEPS = """
[run]
code = ["summarize.py"]
gzip = ["derivatives/results.jsonl"]
size_limit = 104857600

[[steps]]
name = "validate"
command = ["validate", "--output", "derivatives/results.jsonl", "sourcedata/files"]
outputs = ["derivatives/results.jsonl"]
exit_codes = [0, 1]
creates = ["derivatives/results.jsonl"]

[[steps]]
name = "summarize"
command = ["python", "code/summarize.py", "derivatives/results.jsonl"]
inputs = ["derivatives/results.jsonl"]
"""


def test_an_operation_of_several_steps_is_read_in_order() -> None:
    spec = generic_stamped_capsule.parse_spec(text=CAPSULE + SOURCES + CONTAINER + STEPS)

    assert spec.operation.steps == (
        generic_stamped_capsule.Step(
            name="validate",
            command=["validate", "--output", "derivatives/results.jsonl", "sourcedata/files"],
            outputs=("derivatives/results.jsonl",),
            exit_codes=(0, 1),
            creates=("derivatives/results.jsonl",),
        ),
        # A step that names no outputs writes the operation's.
        generic_stamped_capsule.Step(
            name="summarize",
            command=["python", "code/summarize.py", "derivatives/results.jsonl"],
            inputs=("derivatives/results.jsonl",),
            outputs=("derivatives",),
        ),
    )
    assert spec.operation.gzip == ("derivatives/results.jsonl",)
    assert spec.operation.size_limit_bytes == 104857600
    assert spec.operation.outputs == ("derivatives/results.jsonl", "derivatives", "derivatives/results.jsonl.gz")
    assert spec.inputs == ["code/summarize.py", "sourcedata/files"]


def test_steps_that_share_nothing_need_no_run_table() -> None:
    steps = '\n[[steps]]\nname = "count"\ncommand = "ls sourcedata/files | wc -l > derivatives/count.txt"\n'

    spec = generic_stamped_capsule.parse_spec(text=CAPSULE + SOURCES + CONTAINER + steps)

    assert [step.name for step in spec.operation.steps] == ["count"]
    assert spec.operation.steps[0].outputs == ("derivatives",)


@pytest.mark.parametrize(
    ("old", "new", "reported"),
    [
        ('name = "summarize"', 'name = "validate"', "name of its own"),
        ('name = "summarize"', 'name = "sum marize"', r"\[\[steps\]\] 2 name"),
        ("exit_codes = [0, 1]", "exit_codes = [0, 256]", "exit codes, from 0 to 255"),
        ("exit_codes = [0, 1]", "exit_codes = []", "exit codes"),
        ("exit_codes = [0, 1]", "exit_codes = [true]", "exit codes"),
        ('creates = ["derivatives/results.jsonl"]', 'creates = ["/tmp/results.jsonl"]', "inside the capsule"),
        ('inputs = ["derivatives/results.jsonl"]', 'input = ["derivatives/results.jsonl"]', "unknown keys"),
        ("size_limit = 104857600", 'size_limit = "100MiB"', "number of bytes"),
        ('gzip = ["derivatives/results.jsonl"]', 'gzip = ["../results.jsonl"]', "inside the capsule"),
        ("[run]\n", '[run]\ncommand = "true"\n', "not both"),
    ],
)
def test_a_step_that_does_not_say_what_it_runs_is_refused(old: str, new: str, reported: str) -> None:
    text = CAPSULE + SOURCES + CONTAINER + STEPS
    assert old in text

    with pytest.raises(generic_stamped_capsule.SpecError, match=reported):
        generic_stamped_capsule.parse_spec(text=text.replace(old, new))


def test_steps_that_write_only_logs_are_refused() -> None:
    steps = '\n[[steps]]\nname = "versions"\ncommand = "env > logs/env.txt"\noutputs = ["logs/env.txt"]\n'

    with pytest.raises(generic_stamped_capsule.SpecError, match="besides logs"):
        generic_stamped_capsule.parse_spec(text=CAPSULE + SOURCES + CONTAINER + steps)
