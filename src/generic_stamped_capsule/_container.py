"""
Register an operation's image in a capsule, to be run through the streaming launcher.

The image is an Apptainer SIF, pulled once into a cache and annexed in the capsule under
``code/envs/{name}/image``. It is registered with datalad-container under a call format that runs
it through ``generic-stamped-capsule stream`` (see ``_stream``), so every run record names the
launcher, the paths it streams and the options it gives Apptainer.

The image needs nothing of this framework: no DataLad, no git-annex, no datalad-fuse. Whatever
reads files can run over a source.
"""

import dataclasses
import hashlib
import logging
import os
import pathlib
import re
import shlex
import shutil
import tempfile
import time

from ._capsule import NAME_RE, Capsule
from ._git import commit
from ._manifest import is_url
from ._process import CommandError, run

__all__ = [
    "IMAGE_CACHE_VARIABLE",
    "Container",
    "ContainerError",
    "RegisteredContainer",
    "call_format",
    "ensure_container",
]

_log = logging.getLogger(__name__)

IMAGE_CACHE_VARIABLE = "GENERIC_STAMPED_CAPSULE_IMAGE_CACHE"
_DEFAULT_IMAGE_CACHE = "~/.cache/generic-stamped-capsule/images"
_PULL_ATTEMPTS = 3
_SHA256_KEY_RE = re.compile(r"SHA256E?-s\d+--(?P<sha256>[0-9a-f]{64})(\..*)?")


class ContainerError(RuntimeError):
    """Signal an image that could not be obtained or registered."""


@dataclasses.dataclass(frozen=True)
class Container:
    """
    Describe the image an operation runs in.

    Attributes
    ----------
    name : str
        What the capsule registers the image as.
    image : str
        What Apptainer pulls (``oras://``, ``docker://``, ``library://``, ``https://``, ...), or the
        path of a SIF file. An ``oras://`` or ``https://`` SIF is the same file for every capsule.
        A ``docker://`` image is converted on each machine, into a file of its own.
    options : tuple[str, ...]
        The options given to ``apptainer exec``, which every run record names.

    """

    name: str
    image: str
    options: tuple[str, ...] = ("--cleanenv",)

    def __post_init__(self) -> None:
        """
        Check that the image can be registered under its name.

        Raises
        ------
        ContainerError
            If the name is not safe as a file name.

        """
        if not NAME_RE.fullmatch(self.name):
            message = f"A container's name must match {NAME_RE.pattern}, which {self.name!r} does not."
            raise ContainerError(message)


@dataclasses.dataclass(frozen=True)
class RegisteredContainer:
    """
    Report the image that a capsule holds.

    Attributes
    ----------
    name : str
        What the capsule registers the image as.
    image : str
        What it was obtained from.
    path : str
        Where the capsule holds it, relative to the capsule.
    key : str
        Its git-annex key.
    sha256 : str
        The SHA-256 of the SIF file.

    """

    name: str
    image: str
    path: str
    key: str
    sha256: str


def _in_format(text: str, /) -> str:
    # The call format is filled twice, by datalad-container and then by `datalad run`, so a brace
    # that is not a field of either is doubled twice.
    return shlex.quote(text).replace("{", "{{{{").replace("}", "}}}}")


def call_format(*, options: tuple[str, ...], stream_paths: list[str], annex: bool = False) -> str:
    """
    Write the call format that runs a command in an image through the streaming launcher.

    Parameters
    ----------
    options : tuple[str, ...]
        The options to give ``apptainer exec``.
    stream_paths : list[str]
        The paths of the capsule whose content the launcher streams, relative to the capsule.
    annex : bool, default=False
        Whether the command reads annexed files itself, for which the launcher gives it the
        capsule's git directory and a git configuration of its own.

    Returns
    -------
    str
        The format, in which datalad-container fills ``{img}`` and ``{cmd}``, and ``datalad run``
        then fills ``{outputs}``.

    """
    words = ["generic-stamped-capsule", "stream", "--image", "{img}"]
    words += ["--annex"] if annex else []
    words += [f"--path={_in_format(path)}" for path in stream_paths]
    words += [f"--option={_in_format(option)}" for option in options]
    # `datalad run` fills `{outputs}` with what each run declares, also when it reruns a record. The
    # launcher makes those directories, so a command finds them without the framework around it.
    words += ["--outputs", "{{outputs}}", "--", "{cmd}"]
    return " ".join(words)


def _sha256(path: pathlib.Path, /) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as file:
        for block in iter(lambda: file.read(1 << 20), b""):
            digest.update(block)
    return digest.hexdigest()


def _obtain(*, container: Container, base: pathlib.Path | None) -> pathlib.Path:
    if "://" not in container.image:
        path = pathlib.Path(container.image)
        if base is not None and not path.is_absolute():
            path = base / path
        if not path.is_file():
            message = f"There is no image at {path}."
            raise ContainerError(message)
        return path

    cache = pathlib.Path(os.environ.get(IMAGE_CACHE_VARIABLE) or _DEFAULT_IMAGE_CACHE).expanduser()
    cached = cache / f"{container.name}_{hashlib.sha256(container.image.encode()).hexdigest()[:16]}.sif"
    if cached.is_file() and cached.stat().st_size > 0:
        return cached
    cache.mkdir(parents=True, exist_ok=True)
    partial = cached.with_suffix(".partial")
    for attempt in range(1, _PULL_ATTEMPTS + 1):
        result = run(command=["apptainer", "pull", "--force", str(partial), container.image], cwd=cache, check=False)
        if result.returncode == 0:
            partial.replace(cached)
            return cached
        _log.warning("Pull attempt %d of %s failed:\n%s", attempt, container.image, result.stderr)
        if attempt < _PULL_ATTEMPTS:
            time.sleep(5 * attempt)
    message = f"Could not pull {container.image} after {_PULL_ATTEMPTS} attempts:\n{result.stderr}"
    raise ContainerError(message)


def _configured(*, capsule: Capsule, name: str, setting: str) -> str:
    result = run(
        command=["git", "config", "-f", ".datalad/config", "--get", f"datalad.containers.{name}.{setting}"],
        cwd=capsule.path,
        check=False,
    )
    return result.stdout.strip()


def _registered_sha256(*, capsule: Capsule, path: str) -> str | None:
    if not (capsule.path / path).is_symlink():
        return None
    key = run(command=["git", "annex", "lookupkey", "--", path], cwd=capsule.path, check=False).stdout.strip()
    match = _SHA256_KEY_RE.fullmatch(key)
    return match["sha256"] if match else None


def _set_extra_inputs(*, capsule: Capsule, name: str, paths: tuple[str, ...]) -> None:
    # `datalad containers-add --update` does not change them, so the configuration is edited as it does.
    setting = f"datalad.containers.{name}.extra-input"
    read = run(command=["git", "config", "-f", ".datalad/config", "--get-all", setting], cwd=capsule.path, check=False)
    # datalad-container fills the paths as it does the call format.
    wanted = [path.replace("{", "{{").replace("}", "}}") for path in paths]
    if read.stdout.splitlines() == wanted:
        return
    run(command=["git", "config", "-f", ".datalad/config", "--unset-all", setting], cwd=capsule.path, check=False)
    for path in wanted:
        run(command=["git", "config", "-f", ".datalad/config", "--add", setting, path], cwd=capsule.path)
    commit(
        root=capsule.path,
        paths=[".datalad/config"],
        message=f"[DATALAD] Configure what the containerized environment '{name}' fetches",
    )


def ensure_container(
    *,
    capsule: Capsule,
    container: Container,
    stream_paths: list[str],
    base: pathlib.Path | None = None,
    annex: bool = False,
    fetch: tuple[str, ...] = (),
) -> RegisteredContainer:
    """
    Make a capsule hold an operation's image, registered to run through the streaming launcher.

    A fresh clone lacks the content of the image it recorded. When the image is unchanged, that
    content is put back under its key, and no commit is made. When the image or how it is called
    changed, the container is registered again, which commits the change.

    Parameters
    ----------
    capsule : Capsule
        The capsule.
    container : Container
        The image and how to call it.
    stream_paths : list[str]
        The paths of the capsule whose content the launcher streams, relative to the capsule.
    base : pathlib.Path or None, default=None
        The directory a relative image path is taken from, if not the current one.
    annex : bool, default=False
        Whether the command reads annexed files itself (see ``call_format``).
    fetch : tuple[str, ...], default=()
        Files of the capsule whose whole content a command needs on disk, relative to the capsule.
        They are registered as the container's extra inputs, which DataLad downloads before a run
        even when the run's own inputs are left remote, and which the run record lists.

    Returns
    -------
    RegisteredContainer
        The image that the capsule holds.

    Raises
    ------
    ContainerError
        If the image cannot be obtained or registered.

    """
    sif = _obtain(container=container, base=base)
    sha256 = _sha256(sif)
    path = Capsule.image_path(container.name)
    wanted_format = call_format(options=container.options, stream_paths=stream_paths, annex=annex)
    is_registered = bool(_configured(capsule=capsule, name=container.name, setting="image"))

    try:
        if is_registered and _registered_sha256(capsule=capsule, path=path) == sha256:
            if not run(command=["git", "annex", "find", "--in=here", "--", path], cwd=capsule.path).stdout.strip():
                with tempfile.TemporaryDirectory(dir=sif.parent) as scratch:
                    # git-annex moves the file it is given into the annex.
                    copy = pathlib.Path(scratch) / "image"
                    shutil.copyfile(sif, copy)
                    run(command=["git", "annex", "reinject", str(copy), path], cwd=capsule.path)
            if _configured(capsule=capsule, name=container.name, setting="cmdexec") != wanted_format:
                run(
                    command=["datalad", "containers-add", container.name, "--update", "--call-fmt", wanted_format],
                    cwd=capsule.path,
                )
        else:
            update = ["--update"] if is_registered else []
            run(
                command=[
                    "datalad",
                    "containers-add",
                    container.name,
                    *update,
                    "--url",
                    str(sif),
                    "--image",
                    path,
                    "--call-fmt",
                    wanted_format,
                ],
                cwd=capsule.path,
            )
        _set_extra_inputs(capsule=capsule, name=container.name, paths=fetch)
        key = run(command=["git", "annex", "lookupkey", "--", path], cwd=capsule.path).stdout.strip()
        if is_url(container.image):
            # The file was downloaded from this URL, so git-annex can download it again.
            run(command=["git", "annex", "registerurl", key, container.image], cwd=capsule.path)
    except CommandError as error:
        message = f"Could not register {container.image} as {container.name}.\n{error}"
        raise ContainerError(message) from error
    return RegisteredContainer(name=container.name, image=container.image, path=path, key=key, sha256=sha256)
