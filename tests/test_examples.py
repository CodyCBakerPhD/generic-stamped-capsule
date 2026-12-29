import pathlib

import pytest

import generic_stamped_capsule

EXAMPLES = pathlib.Path(__file__).parent.parent / "examples"


@pytest.mark.parametrize("name", ["checksums", "dandi-validate"])
def test_every_example_is_a_specification(name: str) -> None:
    spec = generic_stamped_capsule.load_spec(EXAMPLES / name / "capsule.toml")

    assert spec.directory == EXAMPLES / name
    for path in spec.operation.code:
        assert (EXAMPLES / name / path).is_file()


def test_the_manifest_of_the_checksums_example_can_be_minted() -> None:
    spec = generic_stamped_capsule.load_spec(EXAMPLES / "checksums" / "capsule.toml")

    plan = generic_stamped_capsule.plan_source(source=spec.sources[0], base=spec.directory)

    assert [record.algorithm for record in plan.manifest.records] == ["sha256", "sha256", None]


def test_the_dandi_example_puts_the_dandiset_yaml_beside_the_assets() -> None:
    spec = generic_stamped_capsule.load_spec(EXAMPLES / "dandi-validate" / "capsule.toml")

    source = spec.sources[0]

    assert (source.format_name, [record.path for record in source.files]) == ("dandi", ["dandiset.yaml"])
    assert spec.inputs == ["code/summarize.py", "sourcedata/000628"]
    assert [(step.name, step.exit_codes) for step in spec.operation.steps] == [
        ("validate", (0, 1)),
        ("summarize", (0,)),
    ]
    assert spec.operation.gzip == ("derivatives/validation.jsonl",)
