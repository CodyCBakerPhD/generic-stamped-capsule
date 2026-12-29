# generic-stamped-capsule

Run any containerized operation over remote URLs, streamed through [datalad-fuse](https://github.com/datalad/datalad-fuse), and record it as a [STAMPED](https://stamped-principles.github.io/stamped-examples/) job capsule.

A job capsule is one [DataLad](https://www.datalad.org) dataset that holds one operation, its inputs, its runs and its results.
[DANDI Validations](https://github.com/dandi-validations/dandi-validations), [DANDI Compute](https://github.com/dandi-compute/dandi-compute-core), [DANDI Cache](https://github.com/dandi-cache/dandi-cache-utils) and [BIDS Dandisets](https://github.com/bids-dandisets/scripts) each form such capsules, and in each the operation itself is a few lines among hundreds of dispatch and provenance handling.
This framework is those hundreds of lines, written once.
What is left to a consumer is a `capsule.toml`.

This is a first attempt under a working name.

## A capsule is two recorded runs

The first run **mints a source**.
It reads a manifest of URLs and registers every file with `datalad addurls`, as an annexed file that knows its URL.
Nothing is downloaded.
Its `[DATALAD RUNCMD]` record has the manifest as its input and `sourcedata/{name}/` as its output.

The second run is **the operation**.
It runs a command in an Apptainer image with `datalad containers-run`, wrapped in [duct](https://github.com/con/duct).
Its record has `sourcedata/{name}` as its `--input` and `derivatives` as its `--output`.

```
manifest of URLs ──mint──▶ sourcedata/{name}/ ──run──▶ derivatives/
   (tracked)               (annexed, remote)            (in git)
```

Between the two, the content never lands in the capsule.
The image is called through a launcher that mounts the capsule with `datalad fusefs`, and binds that view of `sourcedata/` over `sourcedata/` itself, read-only, inside the container.
Each annexed file is then a regular file whose bytes are fetched from its URL as they are read.
So the command reads a source like any directory of files, at the same relative paths as on the host.

Two things follow from mounting on the host rather than streaming in the image.

- **The image needs nothing of this framework.**
  No DataLad, no git-annex, no datalad-fuse.
  A stock Alpine image can run over a Dandiset.
- **The command needs no streaming option.**
  The released `dandi validate`, which cannot stream, validates a Dandiset this way.

### Or the command streams by itself

A command that reads annexed files with datalad-fuse's adapter, as `dandi validate --missing-file-content=stream` does, needs no mount.
With `stream = "adapter"`, nothing is mounted.
The launcher instead gives the command what git-annex needs in the image: the capsule's git directory, also when the capsule is a worktree, and a git configuration of its own.
The image then needs git-annex and datalad-fuse.

A file that such a command must find on disk, such as the `dandiset.yaml` that marks a Dandiset's root, is named in `fetch`.
DataLad downloads it before each run, and leaves the rest remote.

The two were measured on Dandiset 000006, 53 NWB files, with dandi-cli 0.82.0+28.gbec91fa4 and 8 jobs.

| | `mount` | `adapter` |
| --- | --- | --- |
| The image needs | nothing | git-annex and datalad-fuse |
| The command needs | nothing | to read annexed files itself |
| Wall time | 270 s | 32 s |
| Results | those of the downloaded files | those of the tool's own streaming |

Every read through the mount is served by one Python process, which is where the time goes: 8 jobs were no faster than 1.
The last row is not a detail.
For the one file that was also downloaded and validated, the mount gave the same 12 results, and `dandi validate --missing-file-content=stream` gave 18, with other pynwb errors.

## Quick start

Besides Python, the host needs Apptainer and FUSE, which [`scripts/setup_host.sh`](scripts/setup_host.sh) installs on Ubuntu.
Everything else comes with the package: DataLad, datalad-container, datalad-fuse, duct and git-annex.

```bash
pip install git+https://github.com/CodyCBakerPhD/generic-stamped-capsule
```

An operation is a `capsule.toml`.
This one computes the SHA-256 of a few files of a Dandiset, in an image that has never heard of DANDI ([`examples/checksums`](examples/checksums)).

```toml
[capsule]
name = "checksums"
description = "SHA-256 of every file of a source, computed in a stock Alpine image"

[[sources]]
name = "files"
manifest = "files.urls.jsonl"

[container]
name = "alpine"
image = "docker://public.ecr.aws/docker/library/alpine:3.20"

[run]
command = "cd sourcedata/files && find . -type f | sort | xargs sha256sum > ../../derivatives/sha256sums.txt"
```

```bash
generic-stamped-capsule execute examples/checksums/capsule.toml --capsule /tmp/checksums
```

The capsule's history is then the whole story of the run.

```
Record checksums (successful)
[DATALAD RUNCMD] checksums: SHA-256 of every file of a source, computed in a stock Alpine image
[DATALAD] Configure containerized environment 'alpine'
[DATALAD RUNCMD] Mint sourcedata/files from sourcedata/files.urls.jsonl
Submit checksums
Start the capsule
```

Running it again does nothing, since the capsule already ran on the same inputs.
`--force` runs it anyway.

## The specification

| Key | What it is |
| --- | --- |
| `[capsule] name` | What the operation is called. |
| `[capsule] description` | What it does, in a line. Optional. |
| `[[sources]] name` | What a source is called, which names `sourcedata/{name}/`. A capsule can have several. |
| `[[sources]] manifest` | Where its manifest is kept: an http(s) URL, or a file beside the specification. |
| `[[sources]] format` | The manifest's format: `urls` (the default) or `dandi`. |
| `[[sources]] files` | More files to mint beside those of the manifest, as URL records. |
| `[[sources]] unsupported` | What to do about files that cannot be minted, such as a Zarr asset: `error` (the default) or `skip`. |
| `[[sources]] url`, `version` | A page that describes the source and its version, for the capsule's `SourceDatasets`. Optional. |
| `[container] name` | What the capsule registers the image as. |
| `[container] image` | What Apptainer pulls (`oras://`, `docker://`, `https://`, ...), or the path of a SIF file. |
| `[container] options` | The options for `apptainer exec`. `["--cleanenv"]` when not given. |
| `[run] command` | A shell script for the image's `sh` (a string), or a command and its arguments to run without a shell (a list). An operation of one step, named `run`. |
| `[run] code` | Files beside the specification to copy into the capsule's `code/`, each recorded as an input. |
| `[run] inputs` | What every step records as its inputs. Every source and every file of `code` when not given. |
| `[run] outputs` | What a step writes when it does not say. `["derivatives"]` when not given. |
| `[run] timeout` | Stop the run after this many minutes over all its steps. |
| `[run] stream` | Who streams the sources: `mount` (the default) or `adapter`. |
| `[run] fetch` | Files of the capsule that the command needs whole on disk, which DataLad downloads before a run. |
| `[run] gzip` | Files that the steps write, of which a gzipped copy is written beside each, the same for the same file. |
| `[run] size_limit` | The largest file a run may leave, in bytes, such as GitHub's 100 MiB. A larger file that is gzipped is kept gzipped only. Any other fails the run. |
| `[[steps]] name` | What a step is called, which names its logs, `logs/{name}/`. In place of `[run] command`, an operation's steps run in order. |
| `[[steps]] command` | What the step runs, as `[run] command` is. |
| `[[steps]] inputs` | What it reads besides what every step reads, such as what an earlier step wrote. |
| `[[steps]] outputs` | What it writes: directories, or files, whose names have a suffix. Its record commits them. |
| `[[steps]] exit_codes` | The exit codes that mean it completed. `[0]` when not given. |
| `[[steps]] creates` | Files that it must have written to count as completed, whatever its exit code. |
| `[dataset_description]` | What the consumer adds to the capsule's `dataset_description.json`, such as provenance under a key of its own. Its `GeneratedBy` and `SourceDatasets` are added to the framework's. |

The command runs in the capsule's directory, so it names what it reads and writes relative to it.

### An operation of several steps

An operation whose steps are unlike each other, such as a validation and a summary of its results, names each in a `[[steps]]` table.
Each is then a recorded run of its own, with its own duct records in `logs/{name}/`, and its code is a small script under `code/`, or no script at all.
What a shell script would otherwise do around them is the framework's:

- **Exit codes.** A tool that exits 1 when it reports an error, as `dandi validate` does, completed all the same. With `exit_codes = [0, 1]`, its step is committed from the run record that DataLad leaves for a command that exits with another code than 0. The record keeps the exit code, which `datalad rerun` then expects.
- **Completion.** `creates` names what a step must have written, such as the results that a tool writes only once it has gone through every file.
- **Failure.** The first step that does not complete fails the run. What the steps before it wrote is removed, but for their logs, and their records stay in the capsule's history.
- **Large results.** `gzip` writes a gzipped copy of each file it names, as a run of its own (`generic-stamped-capsule gzip`), once every step completed. With `size_limit`, a file over the limit is kept gzipped only, and one that is over it even gzipped fails the run, rather than the push.
- **The image's Python.** Apptainer binds the host's home directory, so the image's Python would also import what the host's user installed there. The launcher keeps it from doing so.

[`examples/dandi-validate`](examples/dandi-validate) is a validation, a summary of its results by a script of a dozen lines, and a gzipped copy of them, in three steps.

## Manifests

A source is made from **URL records**, and from nothing else about an archive.
The `urls` format is JSON Lines with one record per line.

```json
{"path": "sub-01/sub-01_ecephys.nwb", "url": "https://example.org/a.nwb", "size": 796920, "sha256": "8d1e8788..."}
{"path": "sub-01/sub-01_notes.txt", "url": "https://example.org/notes.txt"}
```

- `path` and `url` are all a record needs. `urls` gives several, the preferred one first.
- With `size` and one digest (`sha256`, `sha512`, `sha1` or `md5`), the file gets the git-annex key of that digest, without any request.
- Without a digest, the file gets a key made from its URL, and git-annex asks the server for its size.

Any other format is an adapter that turns an archive's own manifest into those records.
A capsule then keeps the manifest exactly as the archive served it, as the tracked input its source is minted from.
`dandi` is the first one: it reads the `assets.jsonld` of a Dandiset version, as the bucket of a DANDI archive serves it.
A new archive needs one function in [`_formats.py`](src/generic_stamped_capsule/_formats.py).

A manifest that was downloaded is annexed with the URL it downloads from.
For an object of a versioned S3 bucket, that is the URL of the version that was read, which stays downloadable after the object changes.
A manifest that was read from a file has no such URL, so it is kept in git.

## The capsule

```
{capsule}/
├── dataset_description.json  ← what the capsule is, and the provenance of its latest run
├── code/
│   ├── capsule.toml          ← the specification of its latest run
│   ├── ...                   ← the files that [run] code names
│   ├── submitted_date-...    ← the claim of its latest run
│   └── envs/{container}/image  ← the image, annexed
├── sourcedata/
│   ├── {source}.{suffix}     ← a source's manifest, the input it is minted from
│   ├── {source}.files.jsonl  ← more files of the source, which its manifest does not list
│   └── {source}/             ← the source: every file annexed with its URL, none downloaded
├── derivatives/              ← what the operation wrote (only for a completed run)
└── logs/                     ← run.json, run.log, fuse.log, {step}/duct_*, source-{source}.log
```

The layout is the one DANDI Compute and DANDI Validations already share: a BIDS study dataset, whose directories are all ones that BIDS names.

- **Status** is read from what a capsule holds: *pending* (code only), *stalled* (claimed, nothing logged), *failed* (logs, no results), *successful* (results under `derivatives/`).
  A failed or stopped run therefore leaves no partial output: its outputs are removed, and its logs are kept.
- **Provenance** is in `dataset_description.json`: `GeneratedBy` names the operation with its image and this framework with its version, `SourceDatasets` names the sources, and `StampedCapsule` holds the rest.
  That is each source's manifest with its URL and SHA-256, the image's git-annex key, the command, and a digest of all the inputs that identify the run.
- **Logs** hold duct's records of resource use, everything the run printed, what the mount logged, and `run.json`: the exit code, the times, the versions of the host's tools, and the GitHub Actions or SLURM job it ran in.
- **Only the image and the sources are annexed.** Everything else is in git, so it can be read where the capsule is hosted.

## The recorded commands

Each run record holds a command of this framework, which `datalad rerun` runs again as it was written.

```
generic-stamped-capsule mint --format dandi sourcedata/000628.assets.jsonld sourcedata/000628

generic-stamped-capsule stream --image code/envs/alpine/image --path=sourcedata --option=--cleanenv \
    --outputs {outputs} -- sh -c '...'
```

With `stream = "adapter"`, the second has `--annex` in place of `--path=sourcedata`.

An operation that gzips what it wrote has a third, which runs on the host:

```
generic-stamped-capsule gzip --limit 104857600 derivatives/validation.jsonl
```

`mint`, `stream` and `gzip` are what of the framework a clone needs to reproduce a run.
The rest (forming, claiming, recording, pushing) only happens the first time.

DataLad fetches a run's inputs before it runs a command, which for a source would download every file.
The operation is therefore run with `--assume-ready inputs`, and rerun the same way.

```bash
datalad rerun --assume-ready inputs "$(git log --format=%H --grep='DATALAD RUNCMD' -1)"
```

The image is fetched all the same, since DataLad treats it apart from the inputs.
It can be when it has a URL: one given as `https://` is recorded for git-annex as the capsule registers it.
Without `--assume-ready inputs` the rerun still works, having downloaded what it reads.

## On GitHub Actions

The setup action installs Apptainer, FUSE and this package on a runner.
`--branch` holds the capsule on a branch of the repository itself, fetched when it exists and started without history when it does not.
`--push` pushes it when the run is claimed and again when it is recorded, with the `git-annex` branch that holds every URL.
`--reserve 2` caps the run's memory at the runner's less 2 GiB, in a cgroup without swap.
A run that needs more is then stopped by the kernel and recorded as failed, rather than taking the runner down with it, which would leave the capsule stalled.

```yaml
jobs:
  Run:
    runs-on: ubuntu-latest
    permissions:
      contents: write
    steps:
      - uses: actions/checkout@v7

      - uses: CodyCBakerPhD/generic-stamped-capsule/.github/actions/setup@main

      - run: >-
          generic-stamped-capsule execute capsule.toml
          --capsule capsules/checksums --branch capsule-checksums --push origin
```

[`examples/workflow.yml`](examples/workflow.yml) is that workflow in full.
Nothing here is specific to GitHub: the same command runs under SLURM, where `run.json` and the claim name the SLURM job instead.

## Collecting capsules

`collect` reads many capsules where they are hosted, one row each, from a shallow clone of each capsule's branch.
It finds them in superdatasets, each a repository whose default branch lists capsules as submodules with their branches, and takes others by repository and branch.

```bash
generic-stamped-capsule collect --superdataset https://github.com/dandi-validations/000006 --beside \
    --include 'derivatives/capsules/*' --output capsules.tsv
```

`--beside` clones each capsule from the superdataset's own repository, where `--branch` and `--push` put it.
Each row holds what the framework records of any capsule: where it was read from, its status, its provenance and its latest run (`capsule_summary`).
`capsules.json` beside the table describes its columns.

What cannot be cloned or read never stops the others.
The table of everything that could be read is written first.
Then each repository or capsule that could not be read is named in one line, and the command exits 1, so that a partial read is never taken for a complete one.

From Python, `collect` takes the function that reads a row from a capsule, so that a consumer tabulates what is its own.
An exception that function raises names its capsule as a problem, as a capsule that cannot be cloned is.
`Collection.raise_if_incomplete` then raises `IncompleteCollectionError` once the rows are written.

```python
collection = generic_stamped_capsule.collect(read=my_row, superdatasets=urls, same_repository=True)
written = write_my_records(collection.rows)
collection.raise_if_incomplete(written=written)
```

## By hand, and from Python

The two operations are also commands of their own.

```bash
generic-stamped-capsule source --capsule capsule --name 000006 --format dandi \
    --manifest https://dandiarchive.s3.amazonaws.com/dandisets/000006/draft/assets.jsonld

generic-stamped-capsule run --capsule capsule --container alpine \
    --image docker://public.ecr.aws/docker/library/alpine:3.20 --input sourcedata/000006 \
    --script 'find sourcedata/000006 -type f | wc -l > derivatives/count.txt'
```

Every step is a function too: `create_capsule`, `add_source`, `ensure_container`, `run_operation`, `execute`.
`execute` is `claim_run` followed by `complete_run`, for a consumer that acts on the capsule's commits in between, as DANDI Validations pins each capsule in `main` once it is claimed and again once it is recorded.
`complete_run` is in turn `mint_sources`, `run_claimed` and `record_run`.
Each can run in a process of its own, on a claim that `open_claim` reads back from the capsule, so a consumer can hold a capsule's run as a script of its own commands, one for each recorded operation, and run that script.
DANDI Validations does: each of its capsules holds a `code/run.sh` of two lines, `dandi-validations setup ...` and `dandi-validations validate ...`, which its jobs run.
A consumer that forms a specification per run writes it with `format_toml`, so the capsule keeps it as `code/capsule.toml`, and hands `claim_run` any manifest it already downloaded, so that a large one is not downloaded twice.

Options of `apptainer exec` that belong to a machine rather than to an operation go in `GENERIC_STAMPED_CAPSULE_APPTAINER_OPTIONS`, which no run record holds (e.g. `--userns` where Apptainer cannot use its setuid starter).

## Commands of a consumer's own

`generic-stamped-capsule` is a [click](https://click.palletsprojects.com) group, which a consumer adds a group of its own commands to.
What its capsules run then reads as commands of the framework, whatever kind of capsule they are:

```bash
generic-stamped-capsule dandi-validations setup --dandiset-id 000006 --dandiset-folder sourcedata/000006
generic-stamped-capsule dandi-validations validate --dandiset-folder sourcedata/000006
```

Those two lines are the whole `code/run.sh` of a DANDI Validations capsule.
`dandi-validations` is a click group of that package, which it registers as an entry point:

```toml
[project.entry-points."generic_stamped_capsule.commands"]
dandi-validations = "dandi_validations:commands"
```

- The entry point's name is the name on the command line, and its value a click command or group.
  It is loaded only when it is named or listed, wherever the package is installed.
- A command of the framework keeps its name, whatever a package registers.
- Commands that cannot be loaded are listed as not available and say why when they are run, without taking the others with them.
- An error of the framework that such a command raises is said in one line, as the framework's own commands say theirs.
  For an error of its own, it raises `generic_stamped_capsule.ReportedError`.
- A program that imports the group attaches one itself, with `generic_stamped_capsule.cli.add_command(...)`.

Such commands are thin: they name what their capsules do in the consumer's own words, and call `open_claim`, `mint_sources` and `run_claimed` for the recorded runs.

## What each codebase would hand over

| Codebase | Today | With this framework |
| --- | --- | --- |
| **dandi-validations** | Renders `submit.sh`, `run.sh` and `run_steps.py` (about 630 lines) into every capsule. The run mints the Dandiset inside the image. One run record covers both the minting and the validation. | [`examples/dandi-validate`](examples/dandi-validate): a short specification, whose steps are `dandi validate` and a summary script of a dozen lines. Minting, validating, summarizing and gzipping are separate records. It keeps what is its own: one repository per Dandiset with a submodule per capsule, the version code of its image, and the dispatch of every Dandiset. |
| **dandi-cache-utils** | Records `datalad containers-run` with Docker, but reads archive bytes with remfile and s3fs inside the operation, so no run record names them. | A first-in-chain cache's archive listing becomes a manifest, which pins what was read. Its batch engine and record store stay its own. |
| **dandi-compute-core** | No DataLad. Reads a local mirror of the bucket through bind paths, on SLURM, and uploads capsules to a Dandiset. Two submission templates of 212 and 117 lines hold 8 and 6 lines of operation. | A content ID becomes a one-record manifest, and the mirror and its bind paths go away. Its SLURM array dispatch, its requeue handling and its upload to a Dandiset stay its own. |
| **bids-dandisets/scripts** | Plain git from a cron job, with no run records and no record of the inputs. | The conversion and the validation each become a specification over a `dandi` source. |

## Against the STAMPED properties

| Property | In a capsule |
| --- | --- |
| **S**elf-contained | One dataset holds the specification, the code, the image, the manifests, the sources by key and URL, the results and the logs. |
| **T**racked | Every file is in git or annexed by a content key. Each run is a commit with its command, inputs and outputs. |
| **A**ctionable | The specification runs as it is, and each run record reruns with `datalad rerun`. |
| **M**odular | Sources, image and operation are named apart, and change apart: a source is minted again only when its manifest changes. |
| **P**ortable | The operation runs in a pinned image. What the host needs is listed, and its versions are in `logs/run.json`. |
| **E**phemeral | A run needs only a fresh clone. The runner's own git-annex is private, so it leaves no trace. |
| **D**istributable | A `git push` publishes the capsule. Content is not pushed: the `git-annex` branch holds the URL of every file. |

The framework itself is the one thing a capsule names without holding: its run records call `generic-stamped-capsule`, whose version the capsule records.

## What is not here yet

- **Annexed results.** Results are kept in git. Large results need a place to push annexed content to, which the framework does not handle.
- **Zarr.** A Zarr asset is a directory of objects, not one file with one URL. The `dandi` format names such assets as unsupported.
- **Docker.** Only Apptainer runs the image, though it runs Docker images.
- **Dispatch over many inputs.** One capsule is one run. Which Dandisets or assets get a capsule, and when, stays with each consumer.
- **A capsule among others.** `--branch` holds a capsule on a branch, and `collect` reads capsules back through the submodules that list them. Pinning a capsule as a submodule of `main`, as DANDI Validations does, stays with the consumer.
- **A fast mount.** The mount is several times slower than a tool's own streaming (see the measurement above), which is datalad-fuse's to improve.

## Development

```bash
pip install -e ".[test]"
bash scripts/setup_host.sh   # Apptainer and FUSE, for the tests marked `container`
python -m pytest
pre-commit run --all-files
```

The tests need no archive: they mint and stream from a local web server.
See [`AGENTS.md`](AGENTS.md) for the conventions.
