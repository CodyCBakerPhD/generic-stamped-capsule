"""
Take a capsule through one run of its specification: form, claim, mint, run and record.

1. **Form.** The capsule's ``code/``, ``logs/`` and results are replaced with the next run's: the
   specification, the files it names, each source's manifest, and a ``dataset_description.json``
   with the run's provenance. A capsule whose latest run already succeeded on the same inputs is
   left alone.
2. **Claim.** That is committed, with a marker of who runs it, and pushed, so that a run that
   never reports back reads as stalled.
3. **Mint.** Each source whose manifest changed is minted from it (see ``_mint``).
4. **Run.** The operation's steps run in its image over the sources, each a recorded run of its
   own (see ``_run``).
5. **Record.** The run's logs are committed, whatever its outcome, and pushed.

``claim_run`` does the first two and ``complete_run`` the rest, so that a consumer can act on a
capsule's commits in between, such as pinning it in another branch. ``execute`` does both.

Every step that can fail after the claim is recorded as a failed run, with its reason in
``logs/error.txt``, rather than leaving the capsule stalled.
"""

import collections.abc
import dataclasses
import datetime
import hashlib
import json
import logging
import os
import pathlib
import shutil
import socket

from ._capsule import (
    DATASET_DESCRIPTION,
    ENVIRONMENTS,
    LOGS,
    SOURCEDATA,
    SUBMITTED_MARKER_PREFIX,
    Capsule,
    build_dataset_description,
    capsule_status,
    create_capsule,
    framework_version,
    read_provenance,
)
from ._container import ContainerError, RegisteredContainer, ensure_container
from ._git import checkout_branch, commit, ensure_annex, push, push_annex
from ._manifest import ManifestFile
from ._memory import memory_limit_bytes
from ._mint import MintError
from ._process import CommandError, remove_tree
from ._run import RunResult, run_steps
from ._source import SourcePlan, mint_source, needs_minting, plan_source, source_provenance, write_manifest
from ._spec import SPEC_FILE_NAME, Spec, SpecError
from ._versions import backend_environment, host_versions

__all__ = [
    "Claim",
    "ExecuteResult",
    "claim_run",
    "complete_run",
    "execute",
    "run_identity",
]

_log = logging.getLogger(__name__)

_RUN_RECORD = f"{LOGS}/run.json"
_ERROR_RECORD = f"{LOGS}/error.txt"


@dataclasses.dataclass(frozen=True)
class Claim:
    """
    Hold a run that was formed and claimed, and has yet to be completed.

    Attributes
    ----------
    capsule : Capsule
        The capsule, whose branch holds the claim as its latest commit.
    spec : Spec
        The specification.
    plans : tuple[SourcePlan, ...]
        The manifest of each of its sources, read and checked.
    provenance : dict
        The provenance of the run, as the capsule's ``dataset_description.json`` holds it.
    push_to : str or None
        The remote that the claim was pushed to, which the run is pushed to when it is recorded.
    memory_limit_bytes : int or None
        The most memory the run may hold, when it is capped.

    """

    capsule: Capsule
    spec: Spec
    plans: tuple[SourcePlan, ...]
    provenance: dict
    push_to: str | None = None
    memory_limit_bytes: int | None = None


@dataclasses.dataclass(frozen=True)
class ExecuteResult:
    """
    Report what a run of a specification did.

    Attributes
    ----------
    capsule : Capsule
        The capsule.
    outcome : str
        ``up-to-date`` when nothing was run, ``claimed`` when the capsule was only claimed, or the
        capsule's status after the run.
    exit_code : int
        0 unless the run failed.

    """

    capsule: Capsule
    outcome: str
    exit_code: int


def _code_files(spec: Spec, /) -> dict[str, pathlib.Path]:
    base = spec.directory if spec.directory is not None else pathlib.Path.cwd()
    files = {}
    for relative, destination in zip(spec.operation.code, spec.code_paths, strict=True):
        source = base / relative
        if not source.is_file():
            message = f"[run] code names {relative}, which is not a file in {base}."
            raise SpecError(message)
        files[destination] = source
    return files


def _steps(spec: Spec, /) -> list[dict]:
    return [
        {
            "name": step.name,
            "command": step.command,
            "inputs": list(step.inputs),
            "outputs": list(step.outputs),
            "exit_codes": list(step.exit_codes),
            "creates": list(step.creates),
        }
        for step in spec.operation.steps
    ]


def run_identity(*, spec: Spec, plans: list[SourcePlan]) -> str:
    """
    Digest the inputs that identify a run.

    A capsule whose latest run succeeded with this identity is not run again. It covers what each
    source's manifest says about its files, the image and how it is called, the command, and the
    content of the operation's code.

    Parameters
    ----------
    spec : Spec
        The specification.
    plans : list[SourcePlan]
        The manifest of each of its sources, read and checked.

    Returns
    -------
    str
        The SHA-256 of those inputs, as hexadecimal.

    """
    inputs = {
        "sources": {plan.source.name: plan.digest for plan in plans},
        "container": {"image": spec.container.image, "options": list(spec.container.options)},
        "steps": _steps(spec),
        "inputs": spec.inputs,
        "stream": spec.operation.stream,
        "fetch": list(spec.operation.fetch),
        "gzip": list(spec.operation.gzip),
        "size_limit_bytes": spec.operation.size_limit_bytes,
        "code": {
            destination: hashlib.sha256(source.read_bytes()).hexdigest()
            for destination, source in _code_files(spec).items()
        },
    }
    return hashlib.sha256(json.dumps(inputs, sort_keys=True).encode()).hexdigest()


def _claim_identifier() -> str:
    if os.environ.get("GITHUB_RUN_ID"):
        server = os.environ.get("GITHUB_SERVER_URL", "https://github.com")
        repository = os.environ.get("GITHUB_REPOSITORY", "")
        attempt = os.environ.get("GITHUB_RUN_ATTEMPT", "1")
        return f"{server}/{repository}/actions/runs/{os.environ['GITHUB_RUN_ID']}/attempts/{attempt}"
    if os.environ.get("SLURM_JOB_ID"):
        return f"slurm:{os.environ.get('SLURM_CLUSTER_NAME', socket.gethostname())}:{os.environ['SLURM_JOB_ID']}"
    return f"local:{socket.gethostname()}:{os.getpid()}"


def _write_json(*, path: pathlib.Path, content: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(content, indent=2) + "\n")


def _write_description(*, capsule: Capsule, spec: Spec, provenance: dict) -> None:
    description = build_dataset_description(provenance=provenance, extra=spec.dataset_description)
    _write_json(path=capsule.path / DATASET_DESCRIPTION, content=description)


def _form(*, capsule: Capsule, spec: Spec, plans: list[SourcePlan], identity: str, now: datetime.datetime) -> dict:
    # Only what a run writes is replaced. The capsule's history stays, and so do its sources and
    # the registration of its image.
    for path in (LOGS, *spec.operation.outputs):
        remove_tree(capsule.path / path)
    capsule.code_directory.mkdir(exist_ok=True)
    for child in capsule.code_directory.iterdir():
        if child.name != ENVIRONMENTS:
            remove_tree(child)

    for destination, source in _code_files(spec).items():
        shutil.copyfile(source, capsule.path / destination)
        shutil.copymode(source, capsule.path / destination)
    if spec.text is not None:
        (capsule.code_directory / SPEC_FILE_NAME).write_text(spec.text)
    for plan in plans:
        write_manifest(capsule=capsule, plan=plan)

    claim = _claim_identifier()
    marker = f"{SUBMITTED_MARKER_PREFIX}{now:%Y+%m+%d}_time-{now:%H+%M+%S}"
    (capsule.code_directory / marker).write_text(claim + "\n")
    provenance = {
        "name": spec.name,
        "description": spec.description,
        "identity": identity,
        "created_at": now.replace(microsecond=0).isoformat(),
        "claim": claim,
        "framework_version": framework_version(),
        "sources": [source_provenance(plan) for plan in plans],
        "container": {
            "name": spec.container.name,
            "image": spec.container.image,
            "options": list(spec.container.options),
            "path": Capsule.image_path(spec.container.name),
        },
        "run": {
            "steps": _steps(spec),
            "code": spec.code_paths,
            "inputs": spec.inputs,
            "stream": spec.operation.stream,
            "fetch": list(spec.operation.fetch),
            "gzip": list(spec.operation.gzip),
            "size_limit_bytes": spec.operation.size_limit_bytes,
            "time_limit_minutes": spec.operation.time_limit_minutes,
        },
    }
    _write_description(capsule=capsule, spec=spec, provenance=provenance)
    return provenance


def _publish(*, capsule: Capsule, remote: str | None) -> None:
    if remote is None:
        return
    push(root=capsule.path, remote=remote)
    push_annex(root=capsule.path, remote=remote)


def claim_run(
    *,
    spec: Spec,
    path: pathlib.Path,
    force: bool = False,
    push_to: str | None = None,
    branch: str | None = None,
    private: bool = True,
    memory_reserve_gib: float = 0,
    manifests: collections.abc.Mapping[str, ManifestFile] | None = None,
    now: datetime.datetime | None = None,
) -> Claim | None:
    """
    Form the next run of a specification in its capsule, and claim it.

    Parameters
    ----------
    spec : Spec
        The specification.
    path : pathlib.Path
        The capsule's directory, which becomes a capsule if it is not one yet.
    force : bool, default=False
        Whether to run even if the capsule's latest run succeeded on the same inputs.
    push_to : str or None, default=None
        The remote to push the capsule's branch and its git-annex branch to, when the run is
        claimed and when it is recorded.
    branch : str or None, default=None
        A branch of the repository that contains the path, to hold the capsule. It is checked out
        at the path as a worktree, fetched from ``push_to`` when only the remote has it, and
        started without history when it does not exist yet. Without it, a path that is not a
        repository becomes one of its own.
    private : bool, default=True
        Whether to keep this clone out of the git-annex branch, as an ephemeral job's clone is.
    memory_reserve_gib : float, default=0
        Cap the run's memory at the machine's less this many GiB (0 for no cap). A machine that
        cannot cap it raises ``MemoryCapError`` here, before anything is claimed.
    manifests : collections.abc.Mapping[str, ManifestFile] or None, default=None
        Manifests the caller already loaded, by the name of their source, so that a large one is
        not downloaded twice. Its URL, if it has one, is what git-annex records for it.
    now : datetime.datetime or None, default=None
        When the run is formed, if not now.

    Returns
    -------
    Claim or None
        The claim, to give ``complete_run``, or ``None`` when the capsule's latest run already
        succeeded on the same inputs.

    """
    limit_bytes = memory_limit_bytes(memory_reserve_gib)
    if branch is not None:
        checkout_branch(path=path, branch=branch, remote=push_to)
    if (path / ".git").exists():
        # git-annex learns what the remote records about content before it starts recording here.
        ensure_annex(root=path.resolve(), remote=push_to, private=private)
    capsule = create_capsule(path=path, private=private)
    loaded = manifests or {}
    plans = [
        plan_source(source=source, base=spec.directory, manifest_file=loaded.get(source.name))
        for source in spec.sources
    ]
    identity = run_identity(spec=spec, plans=plans)
    if (
        not force
        and capsule_status(capsule.path) == "successful"
        and read_provenance(capsule.path).get("identity") == identity
    ):
        _log.info("%s already ran on these inputs. Nothing to do (use --force to run again).", spec.name)
        return None

    now = now if now is not None else datetime.datetime.now(tz=datetime.UTC)
    provenance = _form(capsule=capsule, spec=spec, plans=plans, identity=identity, now=now)
    commit(root=capsule.path, paths=["."], message=f"Submit {spec.name}")
    _publish(capsule=capsule, remote=push_to)
    return Claim(
        capsule=capsule,
        spec=spec,
        plans=tuple(plans),
        provenance=provenance,
        push_to=push_to,
        memory_limit_bytes=limit_bytes,
    )


def _time(moment: datetime.datetime, /) -> str:
    return moment.replace(microsecond=0).isoformat()


def _run_record(result: RunResult, /) -> dict:
    record: dict = {
        "exit_code": result.exit_code,
        "stopped": result.stopped,
        "started_at": _time(result.started_at),
        "finished_at": _time(result.finished_at),
        "steps": [
            {
                "name": step.name,
                "exit_code": step.exit_code,
                "completed": step.completed,
                "stopped": step.stopped,
                "started_at": _time(step.started_at),
                "finished_at": _time(step.finished_at),
            }
            for step in result.steps
        ],
    }
    if result.memory is not None:
        record["memory"] = result.memory
    return record


def complete_run(claim: Claim, /) -> ExecuteResult:
    """
    Mint the sources of a claimed run, run its operation, and record it.

    Parameters
    ----------
    claim : Claim
        The claim (see ``claim_run``).

    Returns
    -------
    ExecuteResult
        The capsule's status after the run, and the exit code to end with.

    """
    capsule, spec = claim.capsule, claim.spec
    record: dict = {"host": host_versions(), "backend": backend_environment()}
    registered: RegisteredContainer | None = None
    exit_code = 1
    capsule.logs_directory.mkdir(exist_ok=True)
    try:
        for plan in claim.plans:
            if needs_minting(capsule=capsule, plan=plan):
                _log.info("Minting %s (%d files).", plan.path, len(plan.manifest.records))
                mint_source(
                    capsule=capsule,
                    plan=plan,
                    log_path=capsule.logs_directory / f"source-{plan.source.name}.log",
                )
        mounted = spec.operation.stream == "mount"
        registered = ensure_container(
            capsule=capsule,
            container=spec.container,
            stream_paths=[SOURCEDATA] if mounted else [],
            base=spec.directory,
            annex=not mounted,
            fetch=spec.operation.fetch,
        )
        result = run_steps(
            capsule=capsule,
            container_name=spec.container.name,
            steps=spec.operation.steps,
            inputs=spec.inputs,
            message=f"{spec.name}: {spec.description}" if spec.description else spec.name,
            time_limit_minutes=spec.operation.time_limit_minutes,
            memory_limit_bytes=claim.memory_limit_bytes,
            gzip=spec.operation.gzip,
            size_limit_bytes=spec.operation.size_limit_bytes,
        )
    except (MintError, ContainerError, CommandError) as error:
        (capsule.path / _ERROR_RECORD).write_text(f"{type(error).__name__}: {error}\n")
        _log.error("%s", error)
        record["exit_code"] = exit_code
    else:
        exit_code = result.exit_code
        record |= _run_record(result)
        if result.failure is not None:
            (capsule.path / _ERROR_RECORD).write_text(result.failure + "\n")
    if registered is not None:
        record["image"] = {"key": registered.key, "sha256": registered.sha256}
        provenance = {**claim.provenance}
        provenance["container"] = {**provenance["container"], "key": registered.key, "sha256": registered.sha256}
        _write_description(capsule=capsule, spec=spec, provenance=provenance)
    _write_json(path=capsule.path / _RUN_RECORD, content=record)

    status = capsule_status(capsule.path)
    # The outputs are committed too, since a failed run removes what its steps that completed wrote.
    commit(
        root=capsule.path,
        paths=[LOGS, DATASET_DESCRIPTION, *spec.operation.outputs],
        message=f"Record {spec.name} ({status})",
    )
    _publish(capsule=capsule, remote=claim.push_to)
    _log.info("%s: %s (exit code %d)", spec.name, status, exit_code)
    final_exit_code = 0 if status == "successful" else exit_code or 1
    return ExecuteResult(capsule=capsule, outcome=status, exit_code=final_exit_code)


def execute(
    *,
    spec: Spec,
    path: pathlib.Path,
    force: bool = False,
    push_to: str | None = None,
    branch: str | None = None,
    claim_only: bool = False,
    private: bool = True,
    memory_reserve_gib: float = 0,
    now: datetime.datetime | None = None,
) -> ExecuteResult:
    """
    Run a specification in its capsule, and record the run.

    Parameters
    ----------
    spec : Spec
        The specification.
    path : pathlib.Path
        The capsule's directory, which becomes a capsule if it is not one yet.
    force : bool, default=False
        Whether to run even if the capsule's latest run succeeded on the same inputs.
    push_to : str or None, default=None
        The remote to push the capsule's branch and its git-annex branch to, when the run is
        claimed and when it is recorded.
    branch : str or None, default=None
        A branch of the repository that contains the path, to hold the capsule (see ``claim_run``).
    claim_only : bool, default=False
        Whether to only form and claim the capsule, without running it.
    private : bool, default=True
        Whether to keep this clone out of the git-annex branch, as an ephemeral job's clone is.
    memory_reserve_gib : float, default=0
        Cap the run's memory at the machine's less this many GiB (0 for no cap). The cap needs
        cgroup v2 and ``sudo`` without a password, as a GitHub-hosted runner has.
    now : datetime.datetime or None, default=None
        When the run is formed, if not now.

    Returns
    -------
    ExecuteResult
        What was done, and the exit code to end with.

    """
    claim = claim_run(
        spec=spec,
        path=path,
        force=force,
        push_to=push_to,
        branch=branch,
        private=private,
        memory_reserve_gib=0 if claim_only else memory_reserve_gib,
        now=now,
    )
    if claim is None:
        return ExecuteResult(capsule=Capsule(path=path.resolve()), outcome="up-to-date", exit_code=0)
    if claim_only:
        _log.info("%s: claimed, not run.", spec.name)
        return ExecuteResult(capsule=claim.capsule, outcome="claimed", exit_code=0)
    return complete_run(claim)
