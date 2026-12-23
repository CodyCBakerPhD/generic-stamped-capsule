"""Run the ``generic-stamped-capsule`` command line."""

import argparse
import dataclasses
import json
import logging
import pathlib
import sys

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
    "main",
]

# Each flag is one word. Its `dest` is the keyword argument of the function it sets, so that a
# command and the function behind it name the same things (see AGENTS.md).


def _add_capsule_argument(parser: argparse.ArgumentParser, /) -> None:
    parser.add_argument(
        "--capsule",
        dest="path",
        type=pathlib.Path,
        default=pathlib.Path(),
        help="The capsule's directory. The current one when not given.",
    )


def _add_persistent_argument(parser: argparse.ArgumentParser, /) -> None:
    parser.add_argument(
        "--persistent",
        dest="private",
        action="store_false",
        help="Let git-annex record this clone as a location of content. A job's clone is ephemeral, so it is not.",
    )


def _add_execute_command(commands: "argparse._SubParsersAction[argparse.ArgumentParser]", /) -> None:
    parser = commands.add_parser(
        "execute",
        help="Run a specification in its capsule: form, claim, mint its sources, run its operation, record.",
    )
    parser.add_argument("spec", type=pathlib.Path, help="The specification, a capsule.toml.")
    _add_capsule_argument(parser)
    parser.add_argument("--force", action="store_true", help="Run even if the same inputs already succeeded.")
    parser.add_argument("--push", dest="push_to", default=None, metavar="REMOTE", help="Push to this remote.")
    parser.add_argument(
        "--branch",
        default=None,
        help="Hold the capsule on this branch of the repository that contains it, as a worktree at its directory.",
    )
    parser.add_argument("--claim", dest="claim_only", action="store_true", help="Only form and claim.")
    parser.add_argument(
        "--reserve",
        dest="memory_reserve_gib",
        type=float,
        default=0,
        metavar="GIB",
        help="Cap the run's memory at the machine's less this many GiB, so that running out fails the run.",
    )
    _add_persistent_argument(parser)
    parser.set_defaults(handler=_execute)


def _add_source_command(commands: "argparse._SubParsersAction[argparse.ArgumentParser]", /) -> None:
    parser = commands.add_parser(
        "source",
        help="Give a capsule a source: keep its manifest, and mint sourcedata/NAME from it as a recorded run.",
    )
    _add_capsule_argument(parser)
    parser.add_argument("--name", required=True, help="What the source is called.")
    parser.add_argument("--manifest", required=True, help="Its manifest: an http(s) URL, or a file.")
    parser.add_argument("--format", dest="format_name", choices=list(FORMATS), default="urls")
    parser.add_argument("--unsupported", choices=UNSUPPORTED_POLICIES, default="error")
    _add_persistent_argument(parser)
    parser.set_defaults(handler=_source)


def _add_run_command(commands: "argparse._SubParsersAction[argparse.ArgumentParser]", /) -> None:
    parser = commands.add_parser(
        "run",
        help="Run a command in an image over a capsule's sources, streamed, as a recorded run.",
    )
    _add_capsule_argument(parser)
    parser.add_argument("--container", dest="container_name", required=True, help="What to register the image as.")
    parser.add_argument("--image", required=True, help="What Apptainer pulls, or the path of a SIF file.")
    parser.add_argument("--option", dest="options", action="append", help="An option for `apptainer exec`.")
    parser.add_argument("--input", dest="inputs", action="append", default=[], help="What the command reads.")
    parser.add_argument("--output", dest="outputs", action="append", help="A directory it writes (derivatives).")
    parser.add_argument("--timeout", dest="time_limit_minutes", type=float, default=0, help="Minutes (0: none).")
    parser.add_argument("--message", default=None, help="What the run is, for its commit.")
    parser.add_argument("--script", default=None, help="A shell script for the image's `sh`, instead of COMMAND.")
    parser.add_argument("arguments", nargs="*", metavar="COMMAND", help="The command and its arguments, after `--`.")
    parser.set_defaults(handler=_run)


def _add_collect_command(commands: "argparse._SubParsersAction[argparse.ArgumentParser]", /) -> None:
    parser = commands.add_parser(
        "collect",
        help=(
            "Tabulate capsules where they are hosted, one row per capsule, from a shallow clone of each branch. "
            "What cannot be read is named after the table is written, and the command then exits 1."
        ),
    )
    parser.add_argument(
        "--superdataset",
        dest="superdatasets",
        action="append",
        default=[],
        metavar="URL",
        help="A repository whose default branch lists capsules as submodules, each with its branch.",
    )
    parser.add_argument(
        "--capsule",
        dest="capsules",
        action="append",
        nargs=2,
        default=[],
        metavar=("URL", "BRANCH"),
        help="A capsule named directly: a repository and the branch that holds it.",
    )
    parser.add_argument(
        "--include",
        dest="patterns",
        action="append",
        default=None,
        metavar="PATTERN",
        help="Only the submodules whose path matches this shell-style pattern. Every one with a branch by default.",
    )
    parser.add_argument(
        "--beside",
        dest="same_repository",
        action="store_true",
        help="Clone each listed capsule from its superdataset's own repository, whatever URL its submodule names.",
    )
    parser.add_argument(
        "--output",
        type=pathlib.Path,
        default=pathlib.Path("capsules.tsv"),
        help="The table to write, with its sidecar beside it as a .json.",
    )
    parser.add_argument("--workers", type=int, default=8, help="How many repositories are cloned at once.")
    parser.set_defaults(handler=_collect)


def _add_recorded_commands(commands: "argparse._SubParsersAction[argparse.ArgumentParser]", /) -> None:
    # What the run records of every capsule run. Their arguments are added to, never renamed (see AGENTS.md).
    mint_parser = commands.add_parser(
        "mint",
        help="Mint a source from its manifest. This is what the run record of a source runs.",
    )
    mint_parser.add_argument("--format", dest="format_name", choices=list(FORMATS), default="urls")
    mint_parser.add_argument("--unsupported", choices=UNSUPPORTED_POLICIES, default="error")
    mint_parser.add_argument("--files", dest="files_path", type=pathlib.Path, default=None, help="More URL records.")
    mint_parser.add_argument("manifest_path", type=pathlib.Path, metavar="MANIFEST")
    mint_parser.add_argument("directory", type=pathlib.Path, metavar="DIRECTORY")
    mint_parser.set_defaults(handler=_mint)

    stream_parser = commands.add_parser(
        "stream",
        help="Run a command in an image over streamed paths. This is what the run record of an operation runs.",
    )
    stream_parser.add_argument("--image", type=pathlib.Path, required=True, help="The SIF image.")
    stream_parser.add_argument(
        "--annex",
        action="store_true",
        help="The command reads annexed files itself: give it the capsule's git directory and configuration.",
    )
    stream_parser.add_argument("--path", dest="paths", action="append", default=[], help="A path to stream.")
    stream_parser.add_argument("--option", dest="options", action="append", default=[], help="For `apptainer exec`.")
    stream_parser.add_argument("--outputs", nargs="*", default=[], help="Directories to make for the command.")
    stream_parser.add_argument("arguments", nargs="+", metavar="COMMAND", help="The command, after `--`.")
    stream_parser.set_defaults(handler=_stream)

    gzip_parser = commands.add_parser(
        "gzip",
        help="Write a gzipped copy of files, the same for the same file. This is what the run record of a gzip runs.",
    )
    gzip_parser.add_argument(
        "--limit",
        dest="size_limit_bytes",
        type=int,
        default=None,
        metavar="BYTES",
        help="Keep a file over this many bytes gzipped only, and fail for one that is over it even gzipped.",
    )
    gzip_parser.add_argument("paths", type=pathlib.Path, nargs="+", metavar="FILE")
    gzip_parser.set_defaults(handler=_gzip)


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="generic-stamped-capsule",
        description=(
            "Run any containerized operation over remote URLs, streamed through datalad-fuse, "
            "and record it as a STAMPED job capsule."
        ),
    )
    parser.add_argument("--version", action="version", version=framework_version())
    parser.add_argument("--verbosity", choices=["debug", "info", "warning", "error"], default="info")
    commands = parser.add_subparsers(dest="command", required=True)
    _add_execute_command(commands)

    create_parser = commands.add_parser("create", help="Make a directory a capsule.")
    create_parser.add_argument("path", type=pathlib.Path, help="The capsule's directory.")
    _add_persistent_argument(create_parser)
    create_parser.set_defaults(handler=_create)

    _add_source_command(commands)
    _add_run_command(commands)

    status_parser = commands.add_parser("status", help="Print a capsule's status, read from what it holds.")
    status_parser.add_argument("path", type=pathlib.Path, nargs="?", default=pathlib.Path())
    status_parser.set_defaults(handler=_status)

    _add_collect_command(commands)
    _add_recorded_commands(commands)
    return parser


def _execute(arguments: argparse.Namespace, /) -> int:
    result = execute(
        spec=load_spec(arguments.spec),
        path=arguments.path,
        force=arguments.force,
        push_to=arguments.push_to,
        branch=arguments.branch,
        claim_only=arguments.claim_only,
        private=arguments.private,
        memory_reserve_gib=arguments.memory_reserve_gib,
    )
    print(f"{result.capsule.path}: {result.outcome}")
    return result.exit_code


def _create(arguments: argparse.Namespace, /) -> int:
    capsule = create_capsule(path=arguments.path, private=arguments.private)
    print(capsule.path)
    return 0


def _source(arguments: argparse.Namespace, /) -> int:
    capsule = create_capsule(path=arguments.path, private=arguments.private)
    source = Source(
        name=arguments.name,
        manifest=arguments.manifest,
        format_name=arguments.format_name,
        unsupported=arguments.unsupported,
    )
    plan = add_source(capsule=capsule, source=source)
    print(f"{capsule.path / plan.path}: {len(plan.manifest.records)} files")
    return 0


def _run(arguments: argparse.Namespace, /) -> int:
    if (arguments.script is None) == (not arguments.arguments):
        message = "Give either --script or a COMMAND after `--`."
        raise SpecError(message)
    capsule = open_capsule(arguments.path)
    container = Container(
        name=arguments.container_name,
        image=arguments.image,
        options=tuple(arguments.options) if arguments.options is not None else ("--cleanenv",),
    )
    ensure_container(capsule=capsule, container=container, stream_paths=["sourcedata"])
    result = run_operation(
        capsule=capsule,
        container_name=container.name,
        command=arguments.script if arguments.script is not None else arguments.arguments,
        inputs=arguments.inputs,
        outputs=arguments.outputs or ["derivatives"],
        message=arguments.message or f"Run {container.name}",
        time_limit_minutes=arguments.time_limit_minutes,
    )
    status = capsule_status(capsule.path)
    commit(root=capsule.path, paths=[LOGS], message=f"Record the run of {container.name} ({status})")
    print(f"{capsule.path}: {status}")
    return 0 if status == "successful" else result.exit_code or 1


def _status(arguments: argparse.Namespace, /) -> int:
    print(capsule_status(arguments.path.resolve()))
    return 0


def _collect(arguments: argparse.Namespace, /) -> int:
    collection = collect(
        read=capsule_summary,
        superdatasets=arguments.superdatasets,
        capsules=[CapsuleLocation(url=url, branch=branch) for url, branch in arguments.capsules],
        include=match_paths(arguments.patterns) if arguments.patterns else None,
        same_repository=arguments.same_repository,
        workers=arguments.workers,
    )
    written = write_table(rows=collection.rows, path=arguments.output)
    print("\n".join(str(path) for path in written))
    for problem in collection.problems:
        print(problem, file=sys.stderr)
    return 0 if collection.complete else 1


def _mint(arguments: argparse.Namespace, /) -> int:
    result = mint(
        manifest_path=arguments.manifest_path,
        directory=arguments.directory,
        format_name=arguments.format_name,
        unsupported=arguments.unsupported,
        files_path=arguments.files_path,
    )
    print(json.dumps(dataclasses.asdict(result), indent=2))
    return 0


def _gzip(arguments: argparse.Namespace, /) -> int:
    for path in arguments.paths:
        result = gzip_file(path=path, size_limit_bytes=arguments.size_limit_bytes)
        kept = "" if result.kept else f", kept gzipped only, being over {arguments.size_limit_bytes} bytes"
        print(f"{result.gzipped_path}: {result.size} bytes, {result.gzipped_size} gzipped{kept}")
    return 0


def _stream(arguments: argparse.Namespace, /) -> int:
    return stream(
        image=arguments.image,
        paths=arguments.paths,
        options=arguments.options,
        command=arguments.arguments,
        outputs=arguments.outputs,
        annex=arguments.annex,
    )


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
    arguments = _build_parser().parse_args(argv)
    logging.basicConfig(level=arguments.verbosity.upper(), format="%(levelname)s %(name)s: %(message)s")
    try:
        exit_code: int = arguments.handler(arguments)
    except (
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
    ) as error:
        # What a caller got wrong, or what a tool or a server could not do, is said without a traceback.
        print(f"error: {error}", file=sys.stderr)
        return 1
    return exit_code
