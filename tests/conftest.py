import collections.abc
import dataclasses
import functools
import hashlib
import http.server
import os
import pathlib
import shutil
import subprocess
import sys
import threading

import pytest

# What the tests that run an image run. A path of a SIF file is used as it is.
TEST_IMAGE_VARIABLE = "GENERIC_STAMPED_CAPSULE_TEST_IMAGE"
# Docker's official Alpine image, as Amazon's public registry mirrors it without a pull limit.
DEFAULT_TEST_IMAGE = "docker://public.ecr.aws/docker/library/alpine:3.20"
# Set where the tests that run an image must run, so that a missing tool or an image that cannot
# be pulled fails the run instead of skipping what it is there to test.
REQUIRE_CONTAINER_VARIABLE = "GENERIC_STAMPED_CAPSULE_TEST_REQUIRE_CONTAINER"
# What S3 names the version of an object with, which the file server imitates for one path.
VERSIONED_NAME = "versioned.jsonl"
VERSION = "3HL4kqtJlcpXroDTDmJ.rYvGJ1zEoEV7"


def tool_environment() -> dict[str, str]:
    """Build an environment in which git finds the git-annex that pip installed beside the interpreter."""
    scripts = str(pathlib.Path(sys.executable).parent)
    return {**os.environ, "PATH": os.pathsep.join([scripts, os.environ.get("PATH", "")])}


def git(path: pathlib.Path, /, *arguments: str) -> str:
    """Run git in a directory, and return what it printed."""
    result = subprocess.run(
        ["git", *arguments],
        cwd=path,
        capture_output=True,
        text=True,
        check=True,
        env=tool_environment(),
    )
    return result.stdout


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    has_datalad = all(shutil.which(tool) for tool in ("git", "git-annex", "datalad"))
    can_stream = has_datalad and pathlib.Path("/dev/fuse").exists() and bool(shutil.which("apptainer"))
    can_stream = can_stream and any(shutil.which(tool) for tool in ("fusermount3", "fusermount"))
    if os.environ.get(REQUIRE_CONTAINER_VARIABLE) and not can_stream:
        message = f"{REQUIRE_CONTAINER_VARIABLE} is set, but DataLad, FUSE or Apptainer is missing."
        raise pytest.UsageError(message)
    for item in items:
        item.add_marker(pytest.mark.ai_generated)
        if "datalad" in item.keywords and not has_datalad:
            item.add_marker(pytest.mark.skip(reason="needs git, git-annex and DataLad"))
        if "container" in item.keywords and not can_stream:
            item.add_marker(pytest.mark.skip(reason="needs DataLad, FUSE and Apptainer"))


@pytest.fixture(autouse=True)
def git_environment(tmp_path_factory: pytest.TempPathFactory, monkeypatch: pytest.MonkeyPatch) -> None:
    # The host's git configuration (signing programs, hooks, ...) stays out of the tests.
    config = tmp_path_factory.mktemp("git") / "config"
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", str(config))
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    for name, value in {
        "user.name": "Tests",
        "user.email": "tests@example.invalid",
        "init.defaultBranch": "main",
        # git-annex refuses to ask a local address for a file's size unless told it may.
        "annex.security.allowed-ip-addresses": "127.0.0.1",
    }.items():
        subprocess.run(["git", "config", "--global", name, value], check=True)
    monkeypatch.setenv("GENERIC_STAMPED_CAPSULE_IMAGE_CACHE", str(tmp_path_factory.mktemp("image-cache")))


class _RangeRequestHandler(http.server.SimpleHTTPRequestHandler):
    """Serve files with the byte ranges that streaming asks for, which the standard handler ignores."""

    def log_message(self, *_arguments: object) -> None:
        pass

    def _respond(self, *, with_body: bool) -> None:
        path = pathlib.Path(self.translate_path(self.path))
        if not path.is_file():
            self.send_error(404)
            return
        content = path.read_bytes()
        start, end = 0, len(content) - 1
        requested = self.headers.get("Range")
        if requested:
            first, _, last = requested.removeprefix("bytes=").partition("-")
            start = int(first) if first else len(content) - int(last)
            end = min(int(last), end) if first and last else end
        self.send_response(206 if requested else 200)
        self.send_header("Content-Type", "application/octet-stream")
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if requested:
            self.send_header("Content-Range", f"bytes {start}-{end}/{len(content)}")
        if path.name == VERSIONED_NAME:
            self.send_header("x-amz-version-id", VERSION)
        self.end_headers()
        if with_body:
            self.wfile.write(content[start : end + 1])

    def do_GET(self) -> None:
        self._respond(with_body=True)

    def do_HEAD(self) -> None:
        self._respond(with_body=False)


@dataclasses.dataclass(frozen=True)
class FileServer:
    """A local web server, and the files it serves."""

    url: str
    directory: pathlib.Path
    files: dict[str, bytes]

    def url_of(self, path: str, /) -> str:
        """Name the URL that serves a file."""
        return f"{self.url}/{path}"

    def record(self, path: str, /, *, digest: bool = True, size: bool = True) -> dict:
        """Write the URL record of a file, as a ``urls`` manifest holds it."""
        record: dict = {"path": path, "url": self.url_of(path)}
        if size:
            record["size"] = len(self.files[path])
        if digest:
            record["sha256"] = hashlib.sha256(self.files[path]).hexdigest()
        return record


@pytest.fixture
def file_server(tmp_path_factory: pytest.TempPathFactory) -> collections.abc.Iterator[FileServer]:
    directory = tmp_path_factory.mktemp("served")
    files = {
        "sub-01/sub-01_recording.dat": os.urandom(300_000),
        "sub-01/sub-01_notes.txt": b"first subject\n",
        "sub-02/sub-02_recording.dat": os.urandom(120_000),
        "participants.tsv": b"participant_id\nsub-01\nsub-02\n",
    }
    for path, content in files.items():
        (directory / path).parent.mkdir(parents=True, exist_ok=True)
        (directory / path).write_bytes(content)
    handler = functools.partial(_RangeRequestHandler, directory=str(directory))
    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield FileServer(url=f"http://127.0.0.1:{server.server_address[1]}", directory=directory, files=files)
    server.shutdown()
    server.server_close()


@pytest.fixture(scope="session")
def image(tmp_path_factory: pytest.TempPathFactory) -> pathlib.Path:
    reference = os.environ.get(TEST_IMAGE_VARIABLE, DEFAULT_TEST_IMAGE)
    if "://" not in reference:
        return pathlib.Path(reference).resolve()
    sif = tmp_path_factory.mktemp("image") / "image.sif"
    pulled = subprocess.run(["apptainer", "pull", str(sif), reference], capture_output=True, text=True, check=False)
    if pulled.returncode != 0:
        message = f"could not pull {reference}: {pulled.stderr[-300:]}"
        if os.environ.get(REQUIRE_CONTAINER_VARIABLE):
            pytest.fail(message)
        pytest.skip(message)
    return sif
