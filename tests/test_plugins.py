"""How another package adds its own commands to the ``generic-stamped-capsule`` command line."""

import importlib.metadata
import pathlib
import subprocess
import sys
import textwrap

import click
import pytest

import generic_stamped_capsule


@click.group(name="validations", help="Validate a dataset in a capsule.")
def validations() -> None:
    """Group the commands that a package adds."""


@validations.command(name="validate")
@click.option("--folder", required=True)
@click.option("--fail", is_flag=True)
def _validate(*, folder: str, fail: bool) -> None:
    click.echo(f"validated {folder}")
    if fail:
        # An error of the framework that a package's command raises is reported as the framework's own are.
        message = f"{folder} is not a capsule."
        raise generic_stamped_capsule.CapsuleError(message)


def _register(monkeypatch: pytest.MonkeyPatch, /, **values: str) -> None:
    entry_points = [
        importlib.metadata.EntryPoint(name=name, value=value, group=generic_stamped_capsule.PLUGIN_ENTRY_POINT_GROUP)
        for name, value in values.items()
    ]

    def stand_in(*, group: str) -> list[importlib.metadata.EntryPoint]:
        return entry_points if group == generic_stamped_capsule.PLUGIN_ENTRY_POINT_GROUP else []

    monkeypatch.setattr(importlib.metadata, "entry_points", stand_in)


def test_a_package_registers_its_commands_as_an_entry_point(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _register(monkeypatch, validations=f"{__name__}:validations")

    assert generic_stamped_capsule.main(["validations", "validate", "--folder", "sourcedata/000006"]) == 0
    assert capsys.readouterr().out == "validated sourcedata/000006\n"

    # The group is listed among the framework's own commands, with its own help.
    assert generic_stamped_capsule.main(["--help"]) == 0
    listed = capsys.readouterr().out
    assert "validations  Validate a dataset in a capsule." in listed
    assert "execute" in listed
    assert generic_stamped_capsule.main(["validations", "--help"]) == 0
    assert "validate" in capsys.readouterr().out


def test_an_error_of_the_framework_in_a_packages_command_is_said_in_a_line(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _register(monkeypatch, validations=f"{__name__}:validations")

    assert generic_stamped_capsule.main(["validations", "validate", "--folder", "nowhere", "--fail"]) == 1
    assert capsys.readouterr().err == "error: nowhere is not a capsule.\n"


def test_a_group_is_attached_by_a_program_that_imports_the_command_line() -> None:
    # A program of the package's own, which attaches the group and then runs the framework's command line.
    program = textwrap.dedent(
        f"""
        import sys

        import generic_stamped_capsule

        sys.path.insert(0, {str(pathlib.Path(__file__).parent.parent)!r})
        from tests.test_plugins import validations

        generic_stamped_capsule.cli.add_command(validations)
        sys.exit(generic_stamped_capsule.main(["validations", "validate", "--folder", "sourcedata/000006"]))
        """,
    )

    result = subprocess.run([sys.executable, "-c", program], capture_output=True, text=True, check=False)

    assert (result.returncode, result.stdout) == (0, "validated sourcedata/000006\n"), result.stderr


@pytest.mark.parametrize(
    ("value", "reported"),
    [
        ("no_such_package_of_commands:commands", "ModuleNotFoundError"),
        (f"{__name__}:_register", "is not a click command or group"),
    ],
)
def test_commands_that_cannot_be_loaded_say_so_and_leave_the_others(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: pathlib.Path,
    value: str,
    reported: str,
) -> None:
    _register(monkeypatch, broken=value)

    assert generic_stamped_capsule.main(["status", str(tmp_path)]) == 0
    assert capsys.readouterr().out.strip() == "unknown"
    assert generic_stamped_capsule.main(["--help"]) == 0
    assert "broken   Not available." in capsys.readouterr().out
    assert generic_stamped_capsule.main(["broken"]) == 1
    error = capsys.readouterr().err
    assert error.startswith("error: The commands that a package registered as 'broken' cannot be loaded.")
    assert reported in error


def test_a_package_cannot_take_the_name_of_a_command_of_the_framework(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: pathlib.Path,
) -> None:
    _register(monkeypatch, status=f"{__name__}:validations")

    assert generic_stamped_capsule.main(["status", str(tmp_path)]) == 0
    assert capsys.readouterr().out.strip() == "unknown"
