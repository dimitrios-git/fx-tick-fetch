# AGENTS.md

Instructions for an AI agent working on `fx-tick-fetch`, a small Python CLI that fetches
Dukascopy's published tick and candle files from their requester-pays S3 bucket. See
[README.md](README.md) for what it does and [CONTRIBUTING.md](CONTRIBUTING.md) for the
human workflow, which applies to you too.

## Commands

```
uv sync                                          # install, with dev tools
uv run ruff check
uv run ruff format --check                       # `uv run ruff format` fixes
uv run mypy                                      # strict
uv run pytest --cov --cov-report=term-missing    # coverage gate is in pyproject.toml
```

The four checks must pass before you open a pull request.

## Layout

- `src/fx_tick_fetch/`: the package. `cli.py` is the entry point (`fx_tick_fetch.cli:main`).
  `instruments.json` and `py.typed` are package data and must stay in the wheel.
- `tests/`: pytest tests.
- `docs/data-format.md`: what is known about the bucket's file formats, each statement with
  its certainty. Keep it accurate if you learn something.
- `.github/`: CI and release workflows. Actions are pinned to full commit SHAs with a
  `# vX.Y.Z` comment; do not loosen that, and do not add secrets or long-lived tokens.

## Rules

- Work on a branch and open a pull request. Never push to `main`, never force-push, never
  merge: the maintainer, Dimitrios, reviews and squash-merges.
- Never commit Dukascopy data or credentials, or paste them into issues, pull requests or
  logs. Never write a credential anywhere from the tool's code.
- No network and no credentials in tests: use synthetic files and the fake bucket. The
  `live` marker is for tests that hit the real bucket; run them only when Dimitrios asks.
- Downloaded files are untrusted input: decoders must fail cleanly on bad data.
- The store format must stay backward compatible: `index.csv`, `requests.log` and the key
  paths under the store. If a change cannot, say so in the pull request and in the
  `CHANGELOG.md` entry, and ask first.
- Follow the existing style (ruff, strict mypy, 100-column lines); keep changes small
  and focused; add or update tests with the code.
- Update `CHANGELOG.md` under `Unreleased` for user-visible changes, and the docs when
  behaviour changes. Do not bump the version or tag: that is the maintainer's step.
- Commits carry a `Co-Authored-By` trailer for the assistant that wrote them.
