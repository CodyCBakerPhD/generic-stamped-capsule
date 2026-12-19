# Changelog

## Upcoming

### 🚀 Enhancement

- Added the framework: `generic-stamped-capsule execute` takes a `capsule.toml` through one recorded run. It mints each source from a manifest of URLs with `datalad addurls`, without downloading anything, and runs the operation in its Apptainer image over them with `datalad containers-run` and duct. Each is its own `[DATALAD RUNCMD]` commit, and the second takes the first's output as its `--input`. The content is read on demand through a datalad-fuse mount, or by the command itself with datalad-fuse's adapter (`stream = "adapter"`) ([#1](https://github.com/CodyCBakerPhD/generic-stamped-capsule/pull/1))
