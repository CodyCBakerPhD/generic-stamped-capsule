import os
import pathlib
import shlex
import sys

import pytest

import generic_stamped_capsule


def test_a_script_is_given_to_the_shell_of_the_image() -> None:
    script = "dandi validate sourcedata/000628 > derivatives/results.txt || [ $? -eq 1 ]"

    command = generic_stamped_capsule.format_command(script)

    assert shlex.split(command) == ["sh", "-c", script]


def test_arguments_are_run_without_a_shell() -> None:
    arguments = ["bash", "code/run.sh", "sourcedata/my source", "a;b"]

    command = generic_stamped_capsule.format_command(arguments)

    assert shlex.split(command) == arguments


@pytest.mark.parametrize(
    "command",
    [
        "awk '{print $1}' sourcedata/files/table.tsv > derivatives/first.txt",
        ["python", "-c", "print({'a': 1})"],
        "echo ${HOME} {inputs} {outputs}",
    ],
)
def test_braces_are_kept_from_datalad_run(command: str | list[str]) -> None:
    formatted = generic_stamped_capsule.format_command(command)

    # What `datalad run` does to a command before it runs it: fill its own placeholders.
    expanded = formatted.format(inputs="INPUTS", outputs="OUTPUTS")

    words = ["sh", "-c", command] if isinstance(command, str) else command
    assert shlex.split(expanded) == words


def test_the_call_format_runs_the_image_through_the_streaming_launcher() -> None:
    call = generic_stamped_capsule.call_format(options=("--cleanenv",), stream_paths=["sourcedata"])

    assert call == (
        "generic-stamped-capsule stream --image {img} --path=sourcedata --option=--cleanenv "
        "--outputs {{outputs}} -- {cmd}"
    )


def test_the_call_format_quotes_what_it_is_given() -> None:
    options = ("--env", "GREETING=hello world", "--bind", "/data/{shared}:/data")

    call = generic_stamped_capsule.call_format(options=options, stream_paths=["sourcedata", "more data"])

    # What datalad-container, and then `datalad run`, do to a call format before the shell reads it.
    filled = call.format(img="code/envs/x/image", cmd="true").format(outputs="derivatives intermediate")
    assert shlex.split(filled) == [
        "generic-stamped-capsule",
        "stream",
        "--image",
        "code/envs/x/image",
        "--path=sourcedata",
        "--path=more data",
        "--option=--env",
        "--option=GREETING=hello world",
        "--option=--bind",
        "--option=/data/{shared}:/data",
        "--outputs",
        "derivatives",
        "intermediate",
        "--",
        "true",
    ]


def test_a_container_needs_a_name_that_is_safe_as_a_file_name() -> None:
    with pytest.raises(generic_stamped_capsule.ContainerError, match="container's name"):
        generic_stamped_capsule.Container(name="my image", image="docker://alpine:3.20")


def test_the_call_format_of_an_operation_that_streams_by_itself_mounts_nothing() -> None:
    call = generic_stamped_capsule.call_format(options=("--cleanenv",), stream_paths=[], annex=True)

    assert (
        call
        == "generic-stamped-capsule stream --image {img} --annex --option=--cleanenv --outputs {{outputs}} -- {cmd}"
    )


def test_the_tools_run_with_the_interpreters_own_scripts_first(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PATH", "/usr/bin")

    environment = generic_stamped_capsule.tool_environment()

    # A consumer that runs a script of its own commands finds them, and the framework's, the same way.
    assert environment["PATH"].split(os.pathsep) == [str(pathlib.Path(sys.executable).parent), "/usr/bin"]
