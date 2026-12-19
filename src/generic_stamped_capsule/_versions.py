"""Record the host's tools, which a run's results depend on but which no image pins."""

import importlib.metadata
import os
import pathlib
import platform
import subprocess

from ._process import tool_environment

__all__ = [
    "backend_environment",
    "host_versions",
]

_DISTRIBUTIONS = (
    "generic-stamped-capsule",
    "datalad",
    "datalad-container",
    "datalad-fuse",
    "remfile",
    "fsspec",
    "con-duct",
)
_COMMANDS = {
    "git": ["git", "--version"],
    "git-annex": ["git", "annex", "version", "--raw"],
    "apptainer": ["apptainer", "--version"],
}
# What says where a run happened, on the backends the capsules run on.
_BACKEND_VARIABLES = (
    "GITHUB_SERVER_URL",
    "GITHUB_REPOSITORY",
    "GITHUB_RUN_ID",
    "GITHUB_RUN_ATTEMPT",
    "GITHUB_WORKFLOW",
    "GITHUB_EVENT_NAME",
    "GITHUB_SHA",
    "RUNNER_NAME",
    "RUNNER_OS",
    "RUNNER_ARCH",
    "ImageOS",
    "ImageVersion",
    "SLURM_JOB_ID",
    "SLURM_ARRAY_JOB_ID",
    "SLURM_ARRAY_TASK_ID",
    "SLURM_CLUSTER_NAME",
    "CI_JOB_URL",
)


def _distribution_version(name: str, /) -> str | None:
    try:
        return importlib.metadata.version(name)
    except importlib.metadata.PackageNotFoundError:
        return None


def _command_version(command: list[str], /) -> str | None:
    try:
        output = subprocess.run(
            command,
            capture_output=True,
            text=True,
            check=True,
            env=tool_environment(),
            cwd=pathlib.Path.home(),
        ).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    return output.splitlines()[0].strip() if output.strip() else None


def host_versions() -> dict:
    """
    Read the versions of the host's tools.

    Returns
    -------
    dict
        The version of Python, of the platform, and of each tool, ``None`` for one that is missing.

    """
    return {
        "python": platform.python_version(),
        "platform": platform.platform(),
        **{name: _distribution_version(name) for name in _DISTRIBUTIONS},
        **{name: _command_version(command) for name, command in _COMMANDS.items()},
    }


def backend_environment() -> dict[str, str]:
    """
    Read what the environment says about the backend a run happens on.

    Returns
    -------
    dict[str, str]
        The variables that GitHub Actions, SLURM or GitLab CI set to identify a job, where set.

    """
    return {name: os.environ[name] for name in _BACKEND_VARIABLES if name in os.environ}
