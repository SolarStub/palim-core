# Palim Core (`palim-core`)

Engine-agnostic Python SDK (`palim_core/`) used by autonomous `Palim` engine modules.

## Layout

- `palim-core/` is the repository and Python distribution root (`pyproject.toml`, `README.md`, `tests/`).
- `palim_core/` inside it is the importable Python package (`import palim_core`, using an underscore because Python module names cannot contain `-`).

## Invariants

- **Zero engine coupling:** Contains zero engine, mod-loader, or language-runtime assumptions.
- **Stdlib only:** Requires Python 3.10+ with zero external third-party dependencies.

## Installation & Tests

```bash
pip install -e .
python -m unittest discover -s tests -v
```

See [palim_core/README.md](palim_core/README.md) for module-by-module primitives.
