import tomllib

import pytest

import generic_stamped_capsule

SPECIFICATION = {
    "capsule": {"name": "dandi+validate", "description": 'dandi validate of "000628"\nwith a newline'},
    "sources": [
        {
            "name": "000628",
            "manifest": "https://dandiarchive.s3.amazonaws.com/dandisets/000628/draft/assets.jsonld",
            "format": "dandi",
            "files": [{"path": "dandiset.yaml", "url": "https://example.org/dandiset.yaml?versionId=v1"}],
        },
        {"name": "reference", "manifest": "reference.urls.jsonl"},
    ],
    "container": {"name": "dandi-validation", "image": "oras://ghcr.io/x:sif-1", "options": ["--cleanenv"]},
    "run": {"command": ["bash", "code/validate.sh", "{braces}"], "timeout": 330, "stream": "adapter"},
    "dataset_description": {
        "Name": "DANDI Validations: dandi validate of Dandiset 000628",
        "GeneratedBy": [{"Name": "dandi validate", "Version": "bec91fa"}],
        "DandiValidations": {
            "dandiset_id": "000628",
            "assets": 12,
            "ratio": 0.5,
            "streamed": True,
            "empty": [],
            "validator_versions": {"dandi": "0.82.0", "bids-validator-deno": "3.1.1"},
            "sourcedata": {"path": "sourcedata", "manifest url": "https://example.org/a b"},
        },
    },
}


def test_a_specification_is_read_back_as_it_was_written() -> None:
    text = generic_stamped_capsule.format_toml(SPECIFICATION)

    assert tomllib.loads(text) == SPECIFICATION


def test_what_is_written_is_a_specification() -> None:
    spec = generic_stamped_capsule.parse_spec(text=generic_stamped_capsule.format_toml(SPECIFICATION))

    assert spec.name == "dandi+validate"
    assert spec.sources[0].files[0].path == "dandiset.yaml"
    assert spec.operation.steps[0].command == ["bash", "code/validate.sh", "{braces}"]
    assert spec.dataset_description["DandiValidations"]["validator_versions"]["bids-validator-deno"] == "3.1.1"


def test_a_key_without_a_value_is_left_out() -> None:
    document = {"run": {"command": "true", "timeout": None}, "capsule": {"name": "x", "description": None}}

    assert tomllib.loads(generic_stamped_capsule.format_toml(document)) == {
        "run": {"command": "true"},
        "capsule": {"name": "x"},
    }


def test_tables_follow_the_values_of_their_parent() -> None:
    text = generic_stamped_capsule.format_toml({"run": {"options": {"a": 1}, "command": "true"}})

    assert text == '[run]\ncommand = "true"\n\n[run.options]\na = 1\n'
    assert tomllib.loads(text) == {"run": {"options": {"a": 1}, "command": "true"}}


@pytest.mark.parametrize("value", [object(), float("nan"), {1: "a"}, b"bytes"])
def test_a_value_that_toml_cannot_hold_is_refused(value: object) -> None:
    with pytest.raises(generic_stamped_capsule.TomlError):
        generic_stamped_capsule.format_toml({"capsule": {"value": value}})
