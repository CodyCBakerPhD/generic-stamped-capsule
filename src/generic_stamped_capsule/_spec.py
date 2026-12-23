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

An operation of several steps names them in order instead, each a command of its own, which runs
as a recorded run of its own::

    [run]
    code = ["summarize.py"]
    gzip = ["derivatives/validation.jsonl"]

    [[steps]]
    name = "validate"
    command = [
        "dandi", "validate", "--format", "json_lines", "--output", "derivatives/validation.jsonl", "sourcedata/000628",
    ]
    outputs = ["derivatives/validation.jsonl"]
    exit_codes = [0, 1]
    creates = ["derivatives/validation.jsonl"]

    [[steps]]
    name = "summarize"
    command = ["python", "code/summarize.py", "derivatives/validation.jsonl", "derivatives/summary.txt"]
    inputs = ["derivatives/validation.jsonl"]
    outputs = ["derivatives/summary.txt"]

A capsule keeps the specification of its latest run as ``code/capsule.toml``.
"""

import dataclasses
import pathlib
import tomllib
import typing

from ._capsule import CODE, DERIVATIVES, FRAMEWORK_DESCRIPTION_KEYS, LOGS, NAME_RE, Capsule
from ._container import Container, ContainerError
from ._records import RecordError, parse_record
from ._source import Source, SourceError

__all__ = [
    "SINGLE_STEP_NAME",
    "SPEC_FILE_NAME",
    "STREAM_MODES",
    "Operation",
    "Spec",
    "SpecError",
    "Step",
    "load_spec",
    "parse_spec",
]

SPEC_FILE_NAME = "capsule.toml"
_CAPSULE_KEYS = {"name", "description"}
_SOURCE_KEYS = {"name", "manifest", "format", "unsupported", "url", "version", "files"}
_CONTAINER_KEYS = {"name", "image", "options"}
_RUN_KEYS = {"command", "code", "inputs", "outputs", "timeout", "stream", "fetch", "gzip", "size_limit"}
_STEP_KEYS = {"name", "command", "inputs", "outputs", "exit_codes", "creates"}
_TABLES = {"capsule", "sources", "container", "run", "steps", "dataset_description"}
# The name of the one step of an operation that [run] command describes.
SINGLE_STEP_NAME = "run"
_GZIP_SUFFIX = ".gz"
_LISTS_OF_TABLES = ("GeneratedBy", "SourceDatasets")

StreamMode = typing.Literal["mount", "adapter"]
STREAM_MODES: tuple[StreamMode, ...] = typing.get_args(StreamMode)


class SpecError(ValueError):
    """Signal a specification that does not say what an operation is."""


@dataclasses.dataclass(frozen=True)
class Step:
    """
    Describe one step of an operation, which runs in the image as a recorded run of its own.

    Attributes
    ----------
    name : str
        What the step is called, which names the directory of its logs, ``logs/{name}/``.
    command : str or list[str]
        A shell script for the image's ``sh``, or a command and its arguments to run without a shell.
        It runs in the capsule's directory, so it names its inputs and outputs relative to it.
    inputs : tuple[str, ...]
        What it reads besides the operation's inputs, relative to the capsule, such as what an
        earlier step wrote.
    outputs : tuple[str, ...]
        What it writes, relative to the capsule: directories, or files, whose names have a suffix.
        Its record commits them. A step without outputs leaves no record of its own.
    exit_codes : tuple[int, ...]
        The exit codes that mean the step completed, such as 1 for a validator that exits 1 when
        it reports an error. Its record keeps the exit code, which ``datalad rerun`` then expects.
    creates : tuple[str, ...]
        Files that the step must have written to count as completed, whatever its exit code.

    """

    name: str
    command: str | list[str]
    inputs: tuple[str, ...] = ()
    outputs: tuple[str, ...] = (DERIVATIVES,)
    exit_codes: tuple[int, ...] = (0,)
    creates: tuple[str, ...] = ()


@dataclasses.dataclass(frozen=True)
class Operation:
    """
    Describe what a capsule runs: its steps, in order, and what they share.

    Attributes
    ----------
    steps : tuple[Step, ...]
        The steps, which run in this order. The first that does not complete fails the run.
    code : tuple[str, ...]
        Files to copy into the capsule's ``code/``, relative to the specification, each of which
        every step records as an input.
    inputs : tuple[str, ...] or None
        What every step reads, relative to the capsule, if not every source and every file of
        ``code``.
    time_limit_minutes : float
        Stop the run after this many minutes over all its steps (0 for no limit).
    stream : {"mount", "adapter"}
        Who streams the content of the sources. With ``mount``, the host mounts the capsule with
        datalad-fuse, so the command reads plain files and the image needs nothing. With
        ``adapter``, the command reads the annexed files itself, with datalad-fuse's adapter, so the
        image needs git-annex and datalad-fuse, and nothing is mounted.
    fetch : tuple[str, ...]
        Files of the capsule whose whole content the command needs on disk, relative to the
        capsule, which DataLad downloads before each run. A file that a tool only looks for, such
        as a Dandiset's ``dandiset.yaml``, is one.
    gzip : tuple[str, ...]
        Files that the steps write, of which a gzipped copy is written beside each, as a recorded
        run of its own once every step completed. The copy holds neither a name nor a time, so the
        same file always gives the same copy.
    size_limit_bytes : int or None
        The largest file that a run may leave, such as the 100 MiB that GitHub takes. A larger file
        with a gzipped copy under it is kept gzipped only. Any other fails the run.

    """

    steps: tuple[Step, ...]
    code: tuple[str, ...] = ()
    inputs: tuple[str, ...] | None = None
    time_limit_minutes: float = 0
    stream: StreamMode = "mount"
    fetch: tuple[str, ...] = ()
    gzip: tuple[str, ...] = ()
    size_limit_bytes: int | None = None

    @property
    def outputs(self) -> tuple[str, ...]:
        """
        List everything that the run writes besides its logs.

        Returns
        -------
        tuple[str, ...]
            The outputs of every step, and the gzipped copies, each once.

        """
        written = [output for step in self.steps for output in step.outputs]
        written += [f"{path}{_GZIP_SUFFIX}" for path in self.gzip]
        return tuple(dict.fromkeys(written))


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


def _command(*, value: object, where: str) -> str | list[str]:
    is_script = isinstance(value, str) and bool(value.strip())
    is_arguments = isinstance(value, list) and bool(value) and all(isinstance(word, str) for word in value)
    if not is_script and not is_arguments:
        message = f"{where} must be a shell script (a string) or a command and its arguments (a list of strings)."
        raise SpecError(message)
    return typing.cast("str | list[str]", value)


def _step(*, table: object, index: int, outputs: tuple[str, ...]) -> Step:
    where = f"[[steps]] {index + 1}"
    if not isinstance(table, dict):
        message = "Each step is a [[steps]] table."
        raise SpecError(message)
    _check_keys(table=table, where=where, keys=_STEP_KEYS, required={"name", "command"})
    name = table["name"]
    if not isinstance(name, str) or not NAME_RE.fullmatch(name):
        message = f"{where} name must match {NAME_RE.pattern}, which {name!r} does not."
        raise SpecError(message)
    exit_codes = table.get("exit_codes", [0])
    if (
        not isinstance(exit_codes, list)
        or not exit_codes
        or not all(isinstance(code, int) and not isinstance(code, bool) and 0 <= code < 256 for code in exit_codes)
    ):
        message = f"{where} exit_codes must be a list of exit codes, from 0 to 255."
        raise SpecError(message)
    return Step(
        name=name,
        command=_command(value=table["command"], where=f"{where} command"),
        inputs=_capsule_paths(value=table.get("inputs", []), where=f"{where} inputs"),
        outputs=_capsule_paths(value=table["outputs"], where=f"{where} outputs") if "outputs" in table else outputs,
        exit_codes=tuple(exit_codes),
        creates=_capsule_paths(value=table.get("creates", []), where=f"{where} creates"),
    )


def _steps(*, document: dict, table: dict, outputs: tuple[str, ...]) -> tuple[Step, ...]:
    step_tables = document.get("steps")
    if ("command" in table) == (step_tables is not None):
        message = "The specification needs either [run] command or [[steps]] tables, and not both."
        raise SpecError(message)
    if step_tables is None:
        return (
            Step(
                name=SINGLE_STEP_NAME,
                command=_command(value=table["command"], where="[run] command"),
                outputs=outputs,
            ),
        )
    if not isinstance(step_tables, list) or not step_tables:
        message = "[[steps]] must hold at least one step."
        raise SpecError(message)
    steps = tuple(_step(table=step, index=index, outputs=outputs) for index, step in enumerate(step_tables))
    names = [step.name for step in steps]
    if len(set(names)) != len(names):
        message = "Every [[steps]] table needs a name of its own."
        raise SpecError(message)
    if not any(output.split("/", 1)[0] != LOGS for step in steps for output in step.outputs):
        message = "The steps must write something besides logs, since a capsule without results reads as failed."
        raise SpecError(message)
    return steps


def _size_limit(value: object, /) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int) or value <= 0:
        message = "[run] size_limit must be a number of bytes."
        raise SpecError(message)
    return value


def _operation(*, document: dict, table: dict) -> Operation:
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
        steps=_steps(document=document, table=table, outputs=outputs),
        code=code,
        inputs=inputs,
        time_limit_minutes=timeout,
        stream=stream,
        fetch=_capsule_paths(value=table.get("fetch", []), where="[run] fetch"),
        gzip=_capsule_paths(value=table.get("gzip", []), where="[run] gzip"),
        size_limit_bytes=_size_limit(table.get("size_limit")),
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

    # An operation of several steps may leave [run] out, when its steps share nothing.
    run_table: dict | None = {} if "run" not in document and "steps" in document else None
    if run_table is None:
        run_table = _table(document=document, name="run", keys=_RUN_KEYS, required=set())
    return Spec(
        name=name,
        description=str(capsule_table.get("description", "")),
        sources=tuple(sources),
        container=container,
        operation=_operation(document=document, table=run_table),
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
