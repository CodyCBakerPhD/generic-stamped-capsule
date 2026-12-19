# Changelog

## Upcoming

### 🚀 Enhancement

- Added the framework: `generic-stamped-capsule execute` takes a `capsule.toml` through one recorded run. It mints each source from a manifest of URLs with `datalad addurls`, without downloading anything, and runs the operation in its Apptainer image over them with `datalad containers-run` and duct, reading their content on demand through a datalad-fuse mount. Each is its own `[DATALAD RUNCMD]` commit, and the second takes the first's output as its `--input` ([#1](https://github.com/CodyCBakerPhD/generic-stamped-capsule/pull/1))
