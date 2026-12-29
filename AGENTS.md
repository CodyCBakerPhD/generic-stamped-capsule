# Agent instructions

These follow [CodyCBakerPhD/historia](https://github.com/CodyCBakerPhD/historia/blob/main/AGENTS.md).

## What belongs here

This framework is everything about a job capsule except its operation.
It forms the capsule, mints its sources from URLs, runs its operation in an image over them, streamed through datalad-fuse, and records each run.
A consumer supplies a `capsule.toml` and, at most, the few files its operation runs.

Before adding to a consumer what looks like boilerplate (dispatch, claiming, annex handling, provenance, logs, retries), add it here instead, with a test.
Before adding to this framework what only one archive or one pipeline needs, keep it in that consumer, or make it a manifest format (`_formats.py`).

The two recorded commands, `generic-stamped-capsule mint` and `generic-stamped-capsule stream`, are written into the run records of every capsule.
`datalad rerun` runs them again as they were written, so their arguments are a public interface.
Add to them, but do not rename or remove what a record may already hold.

The command line is a click group, `cli`, which consumers attach groups of their own commands to, as entry points of `generic_stamped_capsule.commands`.
A consumer's capsules run those commands by name, so the group's name, the entry point group and how a consumer's errors are reported are a public interface too.

## Commits and PRs

- Always run `pre-commit` before committing and pushing changes
- Always link PRs to issues when possible
- PR titles should be human-readable and in the past tense. They should NOT use conventional commit style.
- Every commit must include a `Co-Authored-By` trailer identifying your tool name and version and your underlying model and version. Format (replace all `<…>` placeholders with actual values): `Co-Authored-By: <Tool> <tool-version> / <Model> <model-version> <noreply@vendor-domain>`

## Versioning and changelog

- Bump the version in `pyproject.toml` once per PR when any file under `src/` or `pyproject.toml` itself changes. That is the only place to edit it. Do NOT bump for changes that are purely CI/workflow, documentation, or configuration (e.g., GitHub Actions workflows, `AGENTS.md`, `README.md` badges).
- The changelog follows the version. If the PR does not bump `pyproject.toml`, it does not need a `CHANGELOG.md` entry either. A documentation-only change needs neither.
- Otherwise, add a short entry to the `## Upcoming` section of `CHANGELOG.md` under the appropriate subsection (`### 🚀 Enhancement`, `### 🐛 Bug Fix`, `### 📝 Documentation`, `### 🔩 Dependency Updates`, `### 🏠 Internal`). Include the PR link at the end of each entry in the format `([#N](https://github.com/CodyCBakerPhD/generic-stamped-capsule/pull/N))`. Create the `## Upcoming` section or subsection if it does not yet exist.

## Code style

- Require keyword-only arguments `(*, ...)` for multi-input functions. For any function with exactly one caller-supplied parameter (excluding `self` and `cls`), require positional-only usage with the `/` designator.
- Always add new imports at the top of the file. The only exception is when a local import is needed to avoid a circular dependency.
- For external dependencies, use the full module import style (e.g., `import xyz; xyz.abc`) rather than `from xyz import abc`.
- For internal imports, always use relative style (e.g., `from .foo import bar`).
- Prefer assigning return values to named locals before `return` when this improves readability and debugger breakpoint placement.
- Avoid excessive em-dashes, colons, and semicolons in written text such as documentation. Prefer breaking into separate, shorter sentences instead.
- Favor defining one-word names for CLI flags, then map those onto longer, more explicit keyword arguments at the API level.
- Keep inline comments sparse. Only explain non-obvious "why", not "what" the code does. Prefer self-documenting code and clear names over narration; do not annotate routine logic.
- In Markdown, give each sentence its own line rather than wrapping prose to a fixed width.

## Tests

- To the best of your ability, ensure tests are passing before pushing.
- Follow assertion style: actual on left, expected on right.
- Always mark AI-generated tests with the `ai_generated` pytest marker.
- Use `pytest.mark.parametrize` wherever appropriate to reduce duplication in test cases.
- Avoid importing private API (names with a leading underscore) in tests. Always import from what is publicly exposed through `__init__.py` files.
- When monkeypatching internal imports in tests, target the importing module's binding (e.g., `foo.baz`), not the original definition module (e.g., `foo._bar.baz`).
- The tests need no archive: `tests/conftest.py` serves files from a local web server that answers byte ranges, which sources are minted from and streamed from.
- Tests marked `datalad` need git-annex and DataLad, which `pip install` brings.
  Tests marked `container` also need FUSE and Apptainer (`scripts/setup_host.sh`), and an image, which `GENERIC_STAMPED_CAPSULE_TEST_IMAGE` names when it is not the default.
  Without those tools they are skipped, unless `GENERIC_STAMPED_CAPSULE_TEST_REQUIRE_CONTAINER` is set, as it is in CI.
- Never skip, disable or loosen a test to get a run green.

## Module and API conventions

- Never expose private names (those with a leading underscore) in any module's `__all__`.
- Never include code other than imports, `__all__`, simple import errors, or magic `__dir__` overrides in any `__init__.py` file. A module docstring is not code and is welcome there, since `help()` and `?` show it for the package.
- Do not add compatibility aliases when renaming functions. Update all call sites to the canonical name instead.
