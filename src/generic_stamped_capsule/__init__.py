"""
Run any containerized operation over remote URLs, and record it as a STAMPED job capsule.

A capsule is one DataLad dataset that holds one operation, its inputs, its runs and its results.
Its history is made of two kinds of recorded run:

1. A **source** is minted from a manifest of URLs: every file annexed with its URL, none
   downloaded (``add_source``, ``mint``).
2. The **operation** runs in its image over the sources, whose content it reads on demand through
   a datalad-fuse mount (``ensure_container``, ``run_steps``, ``stream``). Each of its steps is a
   recorded run of its own, and so is the gzip of what they wrote (``gzip_file``).

``execute`` takes a capsule through one run of a specification (``load_spec``), which is all that
an operation needs to supply. ``claim_run`` and ``complete_run`` are its two halves, for a consumer
that acts on the capsule in between. ``complete_run`` is in turn ``mint_sources``, ``run_claimed``
and ``record_run``, each of which can run in a process of its own on a claim that ``open_claim``
reads back from the capsule.

``collect`` reads many capsules where they are hosted, one row each, and names every repository or
capsule it could not read instead of stopping at it.

``cli`` is the ``generic-stamped-capsule`` command line, a click group. A package that forms
capsules of its own kind adds a group of its commands to it, as an entry point of
``PLUGIN_ENTRY_POINT_GROUP``, so that what its capsules run reads as commands of the framework.
"""

from ._capsule import (
    CAPSULE_STATUSES,
    Capsule,
    CapsuleError,
    CapsuleStatus,
    build_dataset_description,
    capsule_status,
    create_capsule,
    framework_version,
    open_capsule,
    read_dataset_description,
    read_provenance,
)
from ._cli import PLUGIN_ENTRY_POINT_GROUP, PluginGroup, ReportedError, cli, main
from ._collect import (
    SUMMARY_COLUMNS,
    CapsuleLocation,
    Collection,
    IncompleteCollectionError,
    capsule_summary,
    collect,
    list_capsules,
    match_paths,
    write_table,
)
from ._compress import GzipResult, SizeLimitError, gzip_file
from ._container import Container, ContainerError, RegisteredContainer, call_format, ensure_container
from ._execute import (
    Claim,
    ExecuteResult,
    claim_run,
    complete_run,
    execute,
    mint_sources,
    open_claim,
    record_run,
    run_claimed,
    run_identity,
)
from ._formats import FORMATS, Format, Manifest, ManifestError, Unsupported, read_manifest
from ._git import checkout_branch, commit, ensure_annex, push, push_annex
from ._manifest import ManifestFile, ManifestNotFoundError, load_manifest
from ._memory import MemoryCapError, MemoryUsage, memory_cap, memory_limit_bytes
from ._mint import MintError, MintResult, mint
from ._process import CommandError, tool_environment
from ._records import (
    DIGEST_BACKENDS,
    Record,
    RecordError,
    check_records,
    parse_record,
    record_as_object,
    records_digest,
)
from ._run import (
    TIMEOUT_EXIT_CODE,
    RunResult,
    RunUsage,
    StepResult,
    format_command,
    run_operation,
    run_steps,
    run_usage,
)
from ._source import (
    Source,
    SourceError,
    SourcePlan,
    add_source,
    mint_source,
    needs_minting,
    plan_source,
    source_provenance,
    write_manifest,
)
from ._spec import STREAM_MODES, Operation, Spec, SpecError, Step, load_spec, parse_spec
from ._stream import APPTAINER_OPTIONS_VARIABLE, StreamError, stream
from ._toml import TomlError, format_toml
from ._versions import backend_environment, host_versions

__all__ = [
    "APPTAINER_OPTIONS_VARIABLE",
    "CAPSULE_STATUSES",
    "DIGEST_BACKENDS",
    "FORMATS",
    "PLUGIN_ENTRY_POINT_GROUP",
    "STREAM_MODES",
    "SUMMARY_COLUMNS",
    "TIMEOUT_EXIT_CODE",
    "Capsule",
    "CapsuleError",
    "CapsuleLocation",
    "CapsuleStatus",
    "Claim",
    "Collection",
    "CommandError",
    "Container",
    "ContainerError",
    "ExecuteResult",
    "Format",
    "GzipResult",
    "IncompleteCollectionError",
    "Manifest",
    "ManifestError",
    "ManifestFile",
    "ManifestNotFoundError",
    "MemoryCapError",
    "MemoryUsage",
    "MintError",
    "MintResult",
    "Operation",
    "PluginGroup",
    "Record",
    "RecordError",
    "RegisteredContainer",
    "ReportedError",
    "RunResult",
    "RunUsage",
    "SizeLimitError",
    "Source",
    "SourceError",
    "SourcePlan",
    "Spec",
    "SpecError",
    "Step",
    "StepResult",
    "StreamError",
    "TomlError",
    "Unsupported",
    "add_source",
    "backend_environment",
    "build_dataset_description",
    "call_format",
    "capsule_status",
    "capsule_summary",
    "check_records",
    "checkout_branch",
    "claim_run",
    "cli",
    "collect",
    "commit",
    "complete_run",
    "create_capsule",
    "ensure_annex",
    "ensure_container",
    "execute",
    "format_command",
    "format_toml",
    "framework_version",
    "gzip_file",
    "host_versions",
    "list_capsules",
    "load_manifest",
    "load_spec",
    "main",
    "match_paths",
    "memory_cap",
    "memory_limit_bytes",
    "mint",
    "mint_source",
    "mint_sources",
    "needs_minting",
    "open_capsule",
    "open_claim",
    "parse_record",
    "parse_spec",
    "plan_source",
    "push",
    "push_annex",
    "read_dataset_description",
    "read_manifest",
    "read_provenance",
    "record_as_object",
    "record_run",
    "records_digest",
    "run_claimed",
    "run_identity",
    "run_operation",
    "run_steps",
    "run_usage",
    "source_provenance",
    "stream",
    "tool_environment",
    "write_manifest",
    "write_table",
]
