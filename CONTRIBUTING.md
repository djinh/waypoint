# Contributing

Issues and pull requests are welcome: bug reports, questions, ideas and fixes. A security problem
goes privately, not in an issue: see [SECURITY.md](SECURITY.md).

## How this repository works

All development happens here, in pull requests: ours and yours alike. CI runs the tests, `ruff`
and `bandit` on every pull request, and `main` takes changes only through reviewed pull requests
with green CI.

1. A maintainer reads your pull request and discusses it with you there. A new feature is the
   owner's call; we say so in the pull request when we ask.
2. If it goes in, it is merged here after the same review as our own changes. Small follow-ups
   (a fix, a lint finding) may come in a pull request of ours on top, and we say which.
3. It ships with the next release, whose notes credit you by your GitHub name.

The same goes for a patch in an issue. By contributing you agree that your change is published
under the project's [MIT licence](LICENSE).

## Before you open a pull request

- Run the tests: `uv run --with-editable . --with pytest --with pyyaml python -m pytest -q` (or
  `pip install -e '.[dev]'` and `python -m pytest -q`). Tests use `127.0.0.1` on a free port and
  temporary folders, never a real deployment.
- A change to `src/` bumps `__version__` in `src/waypoint/__init__.py`; then run
  `python scripts/sync_openapi.py`, which copies it into the API contract.
- A change to the API's shape updates `docs/api/openapi.yaml`, `docs/API.md`,
  `src/waypoint/openapi.json` (`python scripts/sync_openapi.py`) and the examples
  (`python examples/make_examples.py`) together.
- Examples in code and docs use invented names (`agent-a`, `alice`, `example.org`) and the
  documentation address ranges.

## Please leave out

Tokens, host names, addresses and other details of your own deployment, in issues, logs and pull
requests alike: this repository is public.
