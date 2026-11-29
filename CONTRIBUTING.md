# Contributing

## Where to start

1. Read the [README](README.md) for the product story, diagrams, and install steps.
2. Read [docs/architecture.md](docs/architecture.md) for the folder map and request lifecycle.
3. The command is `zcrafter-bridge` (`python -m mainframe_workflow_mcp.cli` from source). `zcrafter-bridge --demo` runs it against a built-in practice system, so you can try a change with no mainframe.

## Dev setup

Python 3.11 or newer. The tests need no Zowe profile and no mainframe.

```bash
python -m venv .venv
# Windows: .venv\Scripts\pip install -r requirements-dev.txt
# macOS/Linux:
source .venv/bin/activate
pip install -e ".[dev]"
```

## Releasing

1. Set the same version in `pyproject.toml` and in both places in `server.json`.
2. Commit, then tag and push: `git tag v0.3.0 && git push origin v0.3.0`.
3. `.github/workflows/release.yml` runs the tests, publishes to PyPI and publishes `server.json` to the official MCP Registry.

PyPI trusts this repository's `release.yml` through a trusted publisher (owner `ZcrafterAI`, repository `Bridge`, environment `pypi`), so no token is stored anywhere. The registry step signs in with GitHub's identity for this repository.

## Tests

```bash
pytest -v
```

The tests do not need a live mainframe: the z/OSMF client is driven against fakes and against the demo system in `mainframe_workflow_mcp/demo.py`. A new tool needs an entry in `toolbox/contract.py`, a method on the client, and, if `--demo` should answer it, support in `demo.py`.

## Local-only paths (not in git)

On a maintainer checkout you may still see:

- `docs/superpowers/` — internal design notes and task reports
- `mainframe_mcp/` — a separate read-only assistant, not part of this public project

Those directories are gitignored. Do not add them in a pull request.
