"""
Run the ``generic-stamped-capsule`` command line, a group of commands that other packages add their own to.

``cli`` is a `click <https://click.palletsprojects.com>`_ group. A package that forms capsules
of its own kind attaches a group of its commands to it, so that what its capsules run reads as
commands of the framework, as in ``generic-stamped-capsule dandi-validations validate ...``::

    [project.entry-points."generic_stamped_capsule.commands"]
    dandi-validations = "dandi_validations:commands"

The entry point names a click command or group, which the ``generic-stamped-capsule`` executable
then offers under that name wherever the package is installed. A program that imports ``cli`` can
also attach one itself, with ``cli.add_command``.
"""

import dataclasses
import importlib.metadata
import json
import logging
import pathlib
import sys
import typing

import click

from ._capsule import LOGS, CapsuleError, capsule_status, create_capsule, framework_version, open_capsule
from ._collect import CapsuleLocation, capsule_summary, collect, match_paths, write_table
from ._compress import SizeLimitError, gzip_file
from ._container import Container, ContainerError, ensure_container
from ._execute import execute
from ._formats import FORMATS, ManifestError
from ._git import commit
from ._manifest import ManifestNotFoundError
from ._memory import MemoryCapError
from ._mint import UNSUPPORTED_POLICIES, MintError, mint
from ._process import CommandError
from ._records import RecordError
from ._run import run_operation
from ._source import Source, SourceError, add_source
from ._spec import SpecError, load_spec
from ._stream import StreamError, stream

__all__ = [
    "PLUGIN_ENTRY_POINT_GROUP",
    "PluginGroup",
    "ReportedError",
    "cli",
    "main",
]

_log = logging.getLogger(__name__)

_PROGRAM = "generic-stamped-capsule"
# Where a package registers the click command or group that it adds to the command line.
PLUGIN_ENTRY_POINT_GROUP = "generic_stamped_capsule.commands"

# What a caller got wrong, or what a tool or a server could not do, which is said without a traceback.
_REPORTED_ERRORS = (
    CapsuleError,
    CommandError,
    ContainerError,
    ManifestError,
    ManifestNotFoundError,
    MemoryCapError,
    MintError,
    RecordError,
    SizeLimitError,
    SourceError,
    SpecError,
    StreamError,
)


class ReportedError(click.ClickException):
    """
    Signal what a caller got wrong, which the command line says in one line, without a traceback.

    The group raises it in place of the framework's own errors. A command that a package adds
    raises it for its own.
    """

    def show(self, file: typing.IO[typing.Any] | None = None) -> None:
        """
        Print the error.

        Parameters
        ----------
        file : typing.IO or None, default=None
            Where to print it, if not the standard error.

        """
        click.echo(f"error: {self.format_message()}", file=file if file is not None else sys.stderr)


class PluginGroup(click.Group):
    """
    Group the framework's commands with those that other packages register for it.

    A package registers a click command or group as an entry point of ``PLUGIN_ENTRY_POINT_GROUP``,
    under the name it is to have on the command line. It is loaded only when it is named or
    listed, and one that cannot be loaded says so when it is run, without taking the others with
    it. A command of the framework keeps its name, whatever a package registers.
    """

    @staticmethod
    def _entry_points() -> dict[str, importlib.metadata.EntryPoint]:
        return {
            entry_point.name: entry_point
            for entry_point in importlib.metadata.entry_points(group=PLUGIN_ENTRY_POINT_GROUP)
        }

    def list_commands(self, ctx: click.Context) -> list[str]:
        """
        List the commands of the framework and those that packages registered.

        Parameters
        ----------
        ctx : click.Context
            The context of the invocation.

        Returns
        -------
        list[str]
            Their names, sorted.

        """
        return sorted({*super().list_commands(ctx), *self._entry_points()})

    def get_command(self, ctx: click.Context, cmd_name: str) -> click.Command | None:
        """
        Find a command of the framework, or else the one that a package registered under the name.

        Parameters
        ----------
        ctx : click.Context
            The context of the invocation.
        cmd_name : str
            The command's name.

        Returns
        -------
        click.Command or None
            The command, if there is one.

        """
        command = super().get_command(ctx, cmd_name)
        if command is not None:
            return command
        entry_point = self._entry_points().get(cmd_name)
        if entry_point is None:
            return None
        try:
            loaded = entry_point.load()
        except Exception as error:  # noqa: BLE001
            # Whatever a package's import raises must not take the framework's own commands with it.
            return _unavailable(name=cmd_name, reason=f"{type(error).__name__}: {error}")
        if not isinstance(loaded, click.Command):
            return _unavailable(name=cmd_name, reason=f"{entry_point.value} is not a click command or group.")
        return loaded

    def invoke(self, ctx: click.Context) -> object:
        """
        Run the command that was named, and report the framework's own errors in one line.

        Parameters
        ----------
        ctx : click.Context
            The context of the invocation.

        Returns
        -------
        object
            What the command returned.

        Raises
        ------
        ReportedError
            In place of an error of the framework, with its message.

        """
        try:
            return super().invoke(ctx)
        except _REPORTED_ERRORS as error:
            raise ReportedError(str(error)) from error


def _unavailable(*, name: str, reason: str) -> click.Command:
    def _report() -> None:
        message = f"The commands that a package registered as {name!r} cannot be loaded. {reason}"
        raise ReportedError(message)

    return click.Command(name=name, callback=_report, help=f"Not available: {reason}", short_help="Not available.")


def _exit(exit_code: int, /) -> None:
    # A command's exit code is the process's, however the group is run.
    if exit_code != 0:
        click.get_current_context().exit(exit_code)


# Each flag is one word. Its parameter is the keyword argument of the function it sets, so that a
# command and the function behind it name the same things (see AGENTS.md).

_capsule_option = click.option(
    "--capsule",
    "path",
    type=click.Path(path_type=pathlib.Path),
    default=pathlib.Path(),
    help="The capsule's directory. The current one when not given.",
)
_persistent_option = click.option(
    "--persistent",
    "private",
    is_flag=True,
    flag_value=False,
    default=True,
    help="Let git-annex record this clone as a location of content. A job's clone is ephemeral, so it is not.",
)


@click.group(
    cls=PluginGroup,
    name=_PROGRAM,
    help=(
        "Run any containerized operation over remote URLs, streamed through datalad-fuse, "
        "and record it as a STAMPED job capsule.\n\n"
        f"A package adds commands of its own as entry points of `{PLUGIN_ENTRY_POINT_GROUP}`."
    ),
)
@click.version_option(version=framework_version(), message="%(version)s")
@click.option(
    "--verbosity",
    type=click.Choice(["debug", "info", "warning", "error"]),
    default="info",
    show_default=True,
    help="How much to log.",
)
def cli(verbosity: str) -> None:
    """
    Set up logging for whichever command runs.

    Parameters
    ----------
    verbosity : str
        The logging level.

    """
    logging.basicConfig(level=verbosity.upper(), format="%(levelname)s %(name)s: %(message)s")


@cli.command(
    name="execute",
    help="Run a specification in its capsule: form, claim, mint its sources, run its operation, record.",
)
@click.argument("spec", type=click.Path(path_type=pathlib.Path))
@_capsule_option
@click.option("--force", is_flag=True, help="Run even if the same inputs already succeeded.")
@click.option("--push", "push_to", default=None, metavar="REMOTE", help="Push to this remote.")
@click.option(
    "--branch",
    default=None,
    help="Hold the capsule on this branch of the repository that contains it, as a worktree at its directory.",
)
@click.option("--claim", "claim_only", is_flag=True, help="Only form and claim.")
@click.option(
    "--reserve",
    "memory_reserve_gib",
    type=float,
    default=0,
    metavar="GIB",
    help="Cap the run's memory at the machine's less this many GiB, so that running out fails the run.",
)
@_persistent_option
def _execute(
    *,
    spec: pathlib.Path,
    path: pathlib.Path,
    force: bool,
    push_to: str | None,
    branch: str | None,
    claim_only: bool,
    memory_reserve_gib: float,
    private: bool,
) -> None:
    result = execute(
        spec=load_spec(spec),
        path=path,
        force=force,
        push_to=push_to,
        branch=branch,
        claim_only=claim_only,
        private=private,
        memory_reserve_gib=memory_reserve_gib,
    )
    click.echo(f"{result.capsule.path}: {result.outcome}")
    _exit(result.exit_code)


@cli.command(name="create", help="Make a directory a capsule.")
@click.argument("path", type=click.Path(path_type=pathlib.Path))
@_persistent_option
def _create(*, path: pathlib.Path, private: bool) -> None:
    capsule = create_capsule(path=path, private=private)
    click.echo(capsule.path)


@cli.command(
    name="source",
    help="Give a capsule a source: keep its manifest, and mint sourcedata/NAME from it as a recorded run.",
)
@_capsule_option
@click.option("--name", required=True, help="What the source is called.")
@click.option("--manifest", required=True, help="Its manifest: an http(s) URL, or a file.")
@click.option("--format", "format_name", type=click.Choice(list(FORMATS)), default="urls", show_default=True)
@click.option("--unsupported", type=click.Choice(UNSUPPORTED_POLICIES), default="error", show_default=True)
@_persistent_option
def _source(*, path: pathlib.Path, name: str, manifest: str, format_name: str, unsupported: str, private: bool) -> None:
    capsule = create_capsule(path=path, private=private)
    source = Source(name=name, manifest=manifest, format_name=format_name, unsupported=unsupported)  # type: ignore[arg-type]
    plan = add_source(capsule=capsule, source=source)
    click.echo(f"{capsule.path / plan.path}: {len(plan.manifest.records)} files")


@cli.command(
    name="run",
    help="Run a command in an image over a capsule's sources, streamed, as a recorded run.",
)
@_capsule_option
@click.option("--container", "container_name", required=True, help="What to register the image as.")
@click.option("--image", required=True, help="What Apptainer pulls, or the path of a SIF file.")
@click.option("--option", "options", multiple=True, help="An option for `apptainer exec`. [default: --cleanenv]")
@click.option("--input", "inputs", multiple=True, help="What the command reads.")
@click.option("--output", "outputs", multiple=True, help="A directory it writes. [default: derivatives]")
@click.option("--timeout", "time_limit_minutes", type=float, default=0, help="Minutes (0: none).")
@click.option("--message", default=None, help="What the run is, for its commit.")
@click.option("--script", default=None, help="A shell script for the image's `sh`, instead of COMMAND.")
@click.argument("arguments", nargs=-1, type=click.UNPROCESSED, metavar="[-- COMMAND...]")
def _run(
    *,
    path: pathlib.Path,
    container_name: str,
    image: str,
    options: tuple[str, ...],
    inputs: tuple[str, ...],
    outputs: tuple[str, ...],
    time_limit_minutes: float,
    message: str | None,
    script: str | None,
    arguments: tuple[str, ...],
) -> None:
    if (script is None) == (not arguments):
        error = "Give either --script or a COMMAND after `--`."
        raise SpecError(error)
    capsule = open_capsule(path)
    container = Container(name=container_name, image=image, options=options or ("--cleanenv",))
    ensure_container(capsule=capsule, container=container, stream_paths=["sourcedata"])
    result = run_operation(
        capsule=capsule,
        container_name=container.name,
        command=script if script is not None else list(arguments),
        inputs=list(inputs),
        outputs=list(outputs) or ["derivatives"],
        message=message or f"Run {container.name}",
        time_limit_minutes=time_limit_minutes,
    )
    status = capsule_status(capsule.path)
    commit(root=capsule.path, paths=[LOGS], message=f"Record the run of {container.name} ({status})")
    click.echo(f"{capsule.path}: {status}")
    _exit(0 if status == "successful" else result.exit_code or 1)


@cli.command(name="status", help="Print a capsule's status, read from what it holds.")
@click.argument("path", type=click.Path(path_type=pathlib.Path), default=pathlib.Path())
def _status(*, path: pathlib.Path) -> None:
    click.echo(capsule_status(path.resolve()))


@cli.command(
    name="collect",
    help=(
        "Tabulate capsules where they are hosted, one row per capsule, from a shallow clone of each branch. "
        "What cannot be read is named after the table is written, and the command then exits 1."
    ),
)
@click.option(
    "--superdataset",
    "superdatasets",
    multiple=True,
    metavar="URL",
    help="A repository whose default branch lists capsules as submodules, each with its branch.",
)
@click.option(
    "--capsule",
    "capsules",
    nargs=2,
    multiple=True,
    metavar="URL BRANCH",
    help="A capsule named directly: a repository and the branch that holds it.",
)
@click.option(
    "--include",
    "patterns",
    multiple=True,
    metavar="PATTERN",
    help="Only the submodules whose path matches this shell-style pattern. Every one with a branch by default.",
)
@click.option(
    "--beside",
    "same_repository",
    is_flag=True,
    help="Clone each listed capsule from its superdataset's own repository, whatever URL its submodule names.",
)
@click.option(
    "--output",
    type=click.Path(path_type=pathlib.Path),
    default=pathlib.Path("capsules.tsv"),
    show_default=True,
    help="The table to write, with its sidecar beside it as a .json.",
)
@click.option("--workers", type=int, default=8, show_default=True, help="How many repositories are cloned at once.")
def _collect(
    *,
    superdatasets: tuple[str, ...],
    capsules: tuple[tuple[str, str], ...],
    patterns: tuple[str, ...],
    same_repository: bool,
    output: pathlib.Path,
    workers: int,
) -> None:
    collection = collect(
        read=capsule_summary,
        superdatasets=superdatasets,
        capsules=[CapsuleLocation(url=url, branch=branch) for url, branch in capsules],
        include=match_paths(patterns) if patterns else None,
        same_repository=same_repository,
        workers=workers,
    )
    written = write_table(rows=collection.rows, path=output)
    click.echo("\n".join(str(written_path) for written_path in written))
    for problem in collection.problems:
        click.echo(problem, err=True)
    _exit(0 if collection.complete else 1)


# What the run records of every capsule run. Their arguments are added to, never renamed (see AGENTS.md).


@cli.command(name="mint", help="Mint a source from its manifest. This is what the run record of a source runs.")
@click.option("--format", "format_name", type=click.Choice(list(FORMATS)), default="urls", show_default=True)
@click.option("--unsupported", type=click.Choice(UNSUPPORTED_POLICIES), default="error", show_default=True)
@click.option(
    "--files",
    "files_path",
    type=click.Path(path_type=pathlib.Path),
    default=None,
    help="More URL records.",
)
@click.argument("manifest_path", type=click.Path(path_type=pathlib.Path), metavar="MANIFEST")
@click.argument("directory", type=click.Path(path_type=pathlib.Path))
def _mint(
    *,
    format_name: str,
    unsupported: str,
    files_path: pathlib.Path | None,
    manifest_path: pathlib.Path,
    directory: pathlib.Path,
) -> None:
    result = mint(
        manifest_path=manifest_path,
        directory=directory,
        format_name=format_name,
        unsupported=unsupported,  # type: ignore[arg-type]
        files_path=files_path,
    )
    click.echo(json.dumps(dataclasses.asdict(result), indent=2))


_OUTPUTS_FLAG = "--outputs"
_OUTPUTS_KEY = f"{__name__}.outputs"
_COMMAND_KEY = f"{__name__}.command"


class _LauncherCommand(click.Command):
    """
    Read what a run record gives the launcher after its options: ``--outputs PATH... -- COMMAND...``.

    ``datalad run`` fills ``{outputs}`` with however many paths a run declares, and a click option
    takes a fixed number of values. The outputs and the command are therefore read here, before
    click reads the options.
    """

    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        """
        Set the outputs and the command aside, and leave the options to click.

        Parameters
        ----------
        ctx : click.Context
            The context of the invocation.
        args : list[str]
            The arguments of the command.

        Returns
        -------
        list[str]
            What click leaves unparsed.

        """
        args, command = list(args), []
        if "--" in args:
            separator = args.index("--")
            args, command = args[:separator], args[separator + 1 :]
        outputs: list[str] = []
        if _OUTPUTS_FLAG in args:
            start = args.index(_OUTPUTS_FLAG)
            end = start + 1
            while end < len(args) and not args[end].startswith("-"):
                end += 1
            outputs = args[start + 1 : end]
            del args[start:end]
        ctx.meta[_OUTPUTS_KEY] = outputs
        ctx.meta[_COMMAND_KEY] = command
        return super().parse_args(ctx, args)


@cli.command(
    name="stream",
    cls=_LauncherCommand,
    options_metavar="[OPTIONS] [--outputs PATH...]",
    help=(
        "Run a command in an image over streamed paths. This is what the run record of an operation runs.\n\n"
        "--outputs names what the command writes: directories to make for it, and files, whose directories are made."
    ),
)
@click.option("--image", type=click.Path(path_type=pathlib.Path), required=True, help="The SIF image.")
@click.option(
    "--annex",
    is_flag=True,
    help="The command reads annexed files itself: give it the capsule's git directory and configuration.",
)
@click.option("--path", "paths", multiple=True, help="A path to stream.")
@click.option("--option", "options", multiple=True, help="For `apptainer exec`.")
@click.argument("arguments", nargs=-1, type=click.UNPROCESSED, metavar="-- COMMAND...")
@click.pass_context
def _stream(
    ctx: click.Context,
    /,
    *,
    image: pathlib.Path,
    annex: bool,
    paths: tuple[str, ...],
    options: tuple[str, ...],
    arguments: tuple[str, ...],
) -> None:
    command = [*arguments, *ctx.meta[_COMMAND_KEY]]
    if not command:
        message = "Give the COMMAND to run after `--`."
        raise click.UsageError(message, ctx=ctx)
    exit_code = stream(
        image=image,
        paths=list(paths),
        options=list(options),
        command=command,
        outputs=ctx.meta[_OUTPUTS_KEY],
        annex=annex,
    )
    _exit(exit_code)


@cli.command(
    name="gzip",
    help="Write a gzipped copy of files, the same for the same file. This is what the run record of a gzip runs.",
)
@click.option(
    "--limit",
    "size_limit_bytes",
    type=int,
    default=None,
    metavar="BYTES",
    help="Keep a file over this many bytes gzipped only, and fail for one that is over it even gzipped.",
)
@click.argument("paths", nargs=-1, required=True, type=click.Path(path_type=pathlib.Path), metavar="FILE...")
def _gzip(*, size_limit_bytes: int | None, paths: tuple[pathlib.Path, ...]) -> None:
    for path in paths:
        result = gzip_file(path=path, size_limit_bytes=size_limit_bytes)
        kept = "" if result.kept else f", kept gzipped only, being over {size_limit_bytes} bytes"
        click.echo(f"{result.gzipped_path}: {result.size} bytes, {result.gzipped_size} gzipped{kept}")


def main(argv: list[str] | None = None, /) -> int:
    """
    Run the ``generic-stamped-capsule`` command line.

    Parameters
    ----------
    argv : list[str] or None, default=None
        The arguments, if not those of this process.

    Returns
    -------
    int
        The exit code.

    """
    try:
        result = cli.main(args=argv, prog_name=_PROGRAM, standalone_mode=False)
    except click.ClickException as error:
        error.show()
        return error.exit_code
    except click.Abort:
        click.echo("Aborted.", err=True)
        return 1
    return result if isinstance(result, int) else 0
