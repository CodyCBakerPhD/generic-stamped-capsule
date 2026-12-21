# Changelog

## Upcoming

### 🚀 Enhancement

- Added the framework: `generic-stamped-capsule execute` takes a `capsule.toml` through one recorded run. It mints each source from a manifest of URLs with `datalad addurls`, without downloading anything, and runs the operation in its Apptainer image over them with `datalad containers-run` and duct. Each is its own `[DATALAD RUNCMD]` commit, and the second takes the first's output as its `--input`. The content is read on demand through a datalad-fuse mount, or by the command itself with datalad-fuse's adapter (`stream = "adapter"`) ([#1](https://github.com/CodyCBakerPhD/generic-stamped-capsule/pull/1))
- Added `generic-stamped-capsule collect`, which tabulates capsules from shallow clones of their branches, listed by superdatasets' submodules or named directly. It writes the table of every capsule it could read, then names each repository or capsule it could not read and exits 1. `collect` takes a consumer's own reader of a row, and `Collection.raise_if_incomplete` raises `IncompleteCollectionError` once the rows are written ([#1](https://github.com/CodyCBakerPhD/generic-stamped-capsule/pull/1))
