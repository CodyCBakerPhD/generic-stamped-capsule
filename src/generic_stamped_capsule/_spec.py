"""
Read a capsule's specification: the one file that says what an operation is.

Everything that differs between two operations is in it, and everything else is this framework::

    [capsule]
    name = "dandi+validate"
    description = "dandi validate of Dandiset 000628"

    [[sources]]
    name = "000628"
    manifest = "https://dandiarchive.s3.amazonaws.com/dandisets/000628/draft/assets.jsonld"
    format = "dandi"
    files = [{ path = "dandiset.yaml", url = "https://dandiarchive.s3.amazonaws.com/.../draft/dandiset.yaml" }]

    [container]
    name = "dandi-validation"
    image = "oras://ghcr.io/dandi-validations/dandi-validation:sif-d0.82.0s0.14.0n0.7.2p4.2.0h6.2.0b3.1.1"

    [run]
    command = "dandi validate --format json_lines --output derivatives/validation.jsonl sourcedata/000628"

A capsule keeps the specification of its latest run as ``code/capsule.toml``.
"""

import dataclasses
import pathlib
import tomllib
import typing

from ._capsule import CODE, DERIVATIVES, FRAMEWORK_DESCRIPTION_KEYS, NAME_RE, Capsule
from ._container import Container, ContainerError
from ._records import RecordError, parse_record
from ._source import Source, SourceError

__all__ = [
    "SPEC_FILE_NAME",
    "STREAM_MODES",
    "Operation",
    "Spec",
    "SpecError",
    "load_spec",
    "parse_spec",
]

SPEC_FILE_NAME = "capsule.toml"
_CAPSULE_KEYS = {"name", "description"}
_SOURCE_KEYS = {"name", "manifest", "format", "unsupported", "url", "version", "files"}
_CONTAINER_KEYS = {"name", "image", "options"}
_RUN_KEYS = {"command", "code", "inputs", "outputs", "timeout", "stream", "fetch"}
_TABLES = {"capsule", "sources", "container", "run", "dataset_description"}
_LISTS_OF_TABLES = ("GeneratedBy", "SourceDatasets")

StreamMode = typing.Literal["mount", "adapter"]
STREAM_MODES: tuple[StreamMode, ...] = typing.get_args(StreamMode)


class SpecError(ValueError):
    """Signal a specification that does not say what an operation is."""


@dataclasses.dataclass(frozen=True)
class Operation:
    """
    Describe what a capsule runs.

    Attributes
    ----------
    command : str or list[str]
        A shell script for the image's ``sh``, or a command and its arguments to run without a shell.
        It runs in the capsule's directory, so it names its inputs and outputs relative to it.
    code : tuple[str, ...]
        Files to copy into the capsule's ``code/``, relative to the specification, each of which
        the run records as an input.
    inputs : tuple[str, ...] or None
        What the command reads, relative to the capsule, if not every source and every file of
        ``code``.
    outputs : tuple[str, ...]
        The directories that the command writes into, relative to the capsule. Each is emptied and
        made before a run.
    time_limit_minutes : float
        Stop the run after this many minutes (0 for no limit).
    stream : {"mount", "adapter"}
        Who streams the content of the sources. With ``mount``, the host mounts the capsule with
        datalad-fuse, so the command reads plain files and the image needs nothing. With
        ``adapter``, the command reads the annexed files itself, with datalad-fuse's adapter, so the
        image needs git-annex and datalad-fuse, and nothing is mounted.
    fetch : tuple[str, ...]
        Files of the capsule whose whole content the command needs on disk, relative to the
        capsule, which DataLad downloads before each run. A file that a tool only looks for, such
        as a Dandiset's ``dandiset.yaml``, is one.

    """

    command: str | list[str]
    code: tuple[str, ...] = ()
    inputs: tuple[str, ...] | None = None
    outputs: tuple[str, ...] = (DERIVATIVES,)
    time_limit_minutes: float = 0
    stream: StreamMode = "mount"
    fetch: tuple[str, ...] = ()


@dataclasses.dataclass(frozen=True)
class Spec:
    """
    Hold a capsule's specification.

    Attributes
    ----------
    name : str
        What the operation is called.
    description : str
        What it does, in a line.
    sources : tuple[Source, ...]
        What it reads.
    container : Container
        The image it runs in.
    operation : Operation
        What it runs.
    directory : pathlib.Path or None
        The directory of the specification, which relative manifests, images and code are taken from.
    text : str or None
        The specification as it was written, which the capsule keeps.
    dataset_description : dict
        What the consumer adds to the capsule's ``dataset_description.json``, such as provenance
        of its own under a key of its own. Its ``GeneratedBy`` and ``SourceDatasets`` are added to
        the framework's.

    """

    name: str
    description: str
    sources: tuple[Source, ...]
    container: Container
    operation: Operation
    directory: pathlib.Path | None = None
    text: str | None = None
    dataset_description: dict = dataclasses.field(default_factory=dict)

    @property
    def code_paths(self) -> list[str]:
        """
        Locate the operation's code in the capsule.

        Returns
        -------
        list[str]
            Where each file of ``code`` is copied to, relative to the capsule.

        """
        return [f"{CODE}/{pathlib.PurePosixPath(path).name}" for path in self.operation.code]

    @property
    def inputs(self) -> list[str]:
        """
        List what the run records as its inputs.

        Returns
        -------
        list[str]
            The operation's inputs, or every file of its code and every source.

        """
        if self.operation.inputs is not None:
            return list(self.operation.inputs)
        return [*self.code_paths, *(Capsule.source_path(source.name) for source in self.sources)]


def _table(*, document: dict, name: str, keys: set[str], required: set[str]) -> dict:
    table = document.get(name)
    if not isinstance(table, dict):
        message = f"The specification needs a [{name}] table."
        raise SpecError(message)
    _check_keys(table=table, where=f"[{name}]", keys=keys, required=required)
    return table


def _check_keys(*, table: dict, where: str, keys: set[str], required: set[str]) -> None:
    unknown = sorted(set(table) - keys)
    if unknown:
        message = f"{where} has unknown keys: {', '.join(unknown)}. It takes: {', '.join(sorted(keys))}."
        raise SpecError(message)
    missing = sorted(required - set(table))
    if missing:
        message = f"{where} lacks: {', '.join(missing)}."
        raise SpecError(message)


def _strings(*, value: object, where: str) -> tuple[str, ...]:
    if not isinstance(value, list) or not all(isinstance(item, str) and item for item in value):
        message = f"{where} must be a list of non-empty strings."
        raise SpecError(message)
    return tuple(value)


def _capsule_paths(*, value: object, where: str) -> tuple[str, ...]:
    paths = _strings(value=value, where=where)
    for path in paths:
        parts = pathlib.PurePosixPath(path).parts
        if pathlib.PurePosixPath(path).is_absolute() or ".." in parts or not parts:
            message = f"{where} must name paths inside the capsule, which {path!r} is not."
            raise SpecError(message)
    return paths


def _operation(table: dict, /) -> Operation:
    command = table["command"]
    is_script = isinstance(command, str) and bool(command.strip())
    is_arguments = isinstance(command, list) and bool(command) and all(isinstance(word, str) for word in command)
    if not is_script and not is_arguments:
        message = "[run] command must be a shell script (a string) or a command and its arguments (a list of strings)."
        raise SpecError(message)
    code = _strings(value=table.get("code", []), where="[run] code")
    names = [pathlib.PurePosixPath(path).name for path in code]
    if len(set(names)) != len(names) or SPEC_FILE_NAME in names:
        message = f"[run] code must name files with distinct names, none of them {SPEC_FILE_NAME}."
        raise SpecError(message)
    outputs = _capsule_paths(value=table.get("outputs", [DERIVATIVES]), where="[run] outputs")
    if not outputs:
        message = "[run] outputs must name at least one path, since a capsule without results reads as failed."
        raise SpecError(message)
    timeout = table.get("timeout", 0)
    if isinstance(timeout, bool) or not isinstance(timeout, int | float) or timeout < 0:
        message = "[run] timeout must be a number of minutes, 0 for no limit."
        raise SpecError(message)
    inputs = _capsule_paths(value=table["inputs"], where="[run] inputs") if "inputs" in table else None
    stream = table.get("stream", "mount")
    if stream not in STREAM_MODES:
        message = f"[run] stream must be one of {', '.join(STREAM_MODES)}, not {stream!r}."
        raise SpecError(message)
    return Operation(
        command=command,
        code=code,
        inputs=inputs,
        outputs=outputs,
        time_limit_minutes=timeout,
        stream=stream,
        fetch=_capsule_paths(value=table.get("fetch", []), where="[run] fetch"),
    )


def _dataset_description(document: dict, /) -> dict:
    table = document.get("dataset_description", {})
    if not isinstance(table, dict):
        message = "[dataset_description] must be a table."
        raise SpecError(message)
    reserved = sorted(set(table) & FRAMEWORK_DESCRIPTION_KEYS)
    if reserved:
        message = f"[dataset_description] cannot set what the framework writes: {', '.join(reserved)}."
        raise SpecError(message)
    for key in _LISTS_OF_TABLES:
        value = table.get(key, [])
        if not isinstance(value, list) or not all(isinstance(entry, dict) for entry in value):
            message = f"[dataset_description] {key} must be a list of tables, which are added to the framework's."
            raise SpecError(message)
    return table


def _sources(document: dict, /) -> list[Source]:
    source_tables = document.get("sources", [])
    if not isinstance(source_tables, list) or not source_tables:
        message = "The specification needs at least one [[sources]] table."
        raise SpecError(message)
    sources = []
    for index, table in enumerate(source_tables):
        where = f"[[sources]] {index + 1}"
        if not isinstance(table, dict):
            message = "Each source is a [[sources]] table."
            raise SpecError(message)
        _check_keys(table=table, where=where, keys=_SOURCE_KEYS, required={"name", "manifest"})
        files = table.get("files", [])
        if not isinstance(files, list):
            message = f"{where} files must be a list of URL records."
            raise SpecError(message)
        try:
            sources.append(
                Source(
                    name=table["name"],
                    manifest=table["manifest"],
                    format_name=table.get("format", "urls"),
                    unsupported=table.get("unsupported", "error"),
                    url=table.get("url"),
                    version=table.get("version"),
                    files=tuple(parse_record(record) for record in files),
                ),
            )
        except (SourceError, RecordError) as error:
            message = f"{where}: {error}"
            raise SpecError(message) from error
    names = [source.name for source in sources]
    if len(set(names)) != len(names):
        message = "Every [[sources]] table needs a name of its own."
        raise SpecError(message)
    return sources


def _container(document: dict, /) -> Container:
    table = _table(document=document, name="container", keys=_CONTAINER_KEYS, required={"name", "image"})
    try:
        return Container(
            name=table["name"],
            image=table["image"],
            options=_strings(value=table.get("options", ["--cleanenv"]), where="[container] options"),
        )
    except ContainerError as error:
        raise SpecError(str(error)) from error


def parse_spec(*, text: str, directory: pathlib.Path | None = None) -> Spec:
    """
    Read a specification.

    Parameters
    ----------
    text : str
        The specification, as TOML.
    directory : pathlib.Path or None, default=None
        The directory that its relative paths are taken from, if not the current one.

    Returns
    -------
    Spec
        The specification.

    Raises
    ------
    SpecError
        If it is not TOML, lacks a table or a key, or holds one that the framework does not know.

    """
    try:
        document = tomllib.loads(text)
    except tomllib.TOMLDecodeError as error:
        message = f"The specification is not TOML: {error}"
        raise SpecError(message) from error
    unknown = sorted(set(document) - _TABLES)
    if unknown:
        message = f"The specification has unknown tables: {', '.join(unknown)}."
        raise SpecError(message)

    capsule_table = _table(document=document, name="capsule", keys=_CAPSULE_KEYS, required={"name"})
    name = capsule_table["name"]
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        message = f"[capsule] name must match {NAME_RE.pattern}, which {name!r} does not."
        raise SpecError(message)

    sources = _sources(document)
    container = _container(document)

    run_table = _table(document=document, name="run", keys=_RUN_KEYS, required={"command"})
    return Spec(
        name=name,
        description=str(capsule_table.get("description", "")),
        sources=tuple(sources),
        container=container,
        operation=_operation(run_table),
        directory=directory,
        text=text,
        dataset_description=_dataset_description(document),
    )


def load_spec(path: pathlib.Path, /) -> Spec:
    """
    Read a specification from its file.

    Parameters
    ----------
    path : pathlib.Path
        The specification, a TOML file.

    Returns
    -------
    Spec
        The specification, whose relative paths are taken from the file's directory.

    Raises
    ------
    SpecError
        If there is no such file, or it cannot be read as a specification.

    """
    if not path.is_file():
        message = f"There is no specification at {path}."
        raise SpecError(message)
    return parse_spec(text=path.read_text(), directory=path.resolve().parent)
