# Contributing

Thank you for helping. This is a small tool with one maintainer, Dimitrios Charalampidis;
contributions are welcome, and small, focused pull requests are easiest to review. By
taking part you agree to the [Code of Conduct](CODE_OF_CONDUCT.md). For a vulnerability,
follow [SECURITY.md](SECURITY.md) instead of opening an issue.

## Set up

You need [uv](https://docs.astral.sh/uv/) and Python 3.11 or newer.

```
git clone https://github.com/dimitrios-git/fx-tick-fetch
cd fx-tick-fetch
uv sync
```

## Check your change

CI runs exactly these; run them before you open a pull request:

```
uv run ruff check
uv run ruff format --check
uv run mypy
uv run pytest --cov --cov-report=term-missing
```

`uv run ruff format` fixes formatting. The coverage gate is set in `pyproject.toml`.
The CI also builds the package and installs the wheel into a clean environment, audits the
dependencies (`uv run pip-audit --skip-editable`) and lints the workflows.

## Pull requests

1. Branch from `main` and open a pull request against it.
2. Fill in the checklist in the template.
3. Dimitrios reviews and squash-merges. Conventional-Commit-style titles
   (`fix: ...`, `feat: ...`) are welcome but not enforced.

CI on your first pull request starts only after Dimitrios approves the run. If you change
dependencies, commit the `uv.lock` that uv rewrites; otherwise leave it alone. If the `audit`
check fails for a package your change does not touch, say so in the pull request: the fix is
a pull request of its own (`uv lock --upgrade-package NAME`).

## Where the code is

Everything is under `src/fx_tick_fetch`; `cli.py` is the entry point (`fx_tick_fetch.cli:main`).
`instruments.json` is the built-in table of price scales. The format of Dukascopy's files,
and how certain each statement about it is, is in [docs/data-format.md](docs/data-format.md).
Tests are in `tests/`.

## Hard rules

- Never commit Dukascopy data, AWS credentials or anything derived from either. Do not
  paste them into issues or pull requests.
- Tests use synthetic files and a fake bucket: no network, no credentials.
- Tests that need the real bucket are marked `live`. They cost money (the bucket is
  requester-pays), so they are run by hand only (`FX_TICK_FETCH_LIVE=1 uv run pytest -m live`),
  never in CI.
- The store (`index.csv`, `requests.log`, the key paths) is what users already hold. A
  change to its format needs a `CHANGELOG.md` entry and must keep existing stores readable.
- Add a `CHANGELOG.md` entry under `Unreleased` for anything a user can notice.

## Releases

Dimitrios bumps `__version__` in `src/fx_tick_fetch/__init__.py` and `CHANGELOG.md` in a
pull request, merges it, and tags the resulting commit on `main` `vX.Y.Z`. The tag starts the
release workflow, which checks that the tag, the version and the changelog agree, builds the
package, and waits for Dimitrios to approve the `pypi` environment before publishing to
PyPI by trusted publishing. A draft GitHub Release with checksums is then created for
Dimitrios to review and publish.

Dependabot proposes updates of the locked packages and of the actions the workflows use.
Three pins it does not see are bumped by hand: the uv version (`UV_VERSION` in both
workflows), and `actionlint-py` and `zizmor` in `ci.yml`.

## AI-assisted development

This project is developed with an AI coding assistant (Claude), the first release included:
the assistant wrote the code, the tests and the documentation of 0.1.0, directed by Dimitrios,
who took every decision about it. The repository's history starts with one commit, made by
Dimitrios, that holds the whole of 0.1.0. The development history before it was not published,
so that commit carries no `Co-Authored-By` trailer. From there on the assistant opens pull
requests, its commits carry the trailer, and every change is reviewed and merged by Dimitrios.
