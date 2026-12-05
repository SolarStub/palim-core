# Palim Core (`palim_core/`)

Engine-agnostic Python SDK used by autonomous `Palim` engine modules. Contains zero engine, mod-loader, or runtime assumptions.

## Components

- `fs.py`: Read-only-safe `rmtree_safe` and zip-slip-safe `safe_extract_zip`.
- `processes.py`: Running process enumeration, directory lock detection, and graceful/forced termination.
- `profile.py`: Pure stdlib YAML parser and `palim.profile.yaml` / `.palim.local.yaml` / `PALIM_ROOT` / `PALIM_GAME_DIR` cascade.
- `manifest.py`: `palim-module.json` loader and contract v1.0 validator.
- `sandbox.py`: Policy-driven hardlink/copy sandbox estimator, creator, Steam AppID detector, port allocator, and safe remover.
- `saves.py`: Save backup, fork, clean-slate, and restore engine operating on module-supplied candidates.
- `exporter.py`: Clean GitHub-ready project promotion and `.zip` archive packaging helpers.
- `mcp_client.py`: Pure TCP JSON-RPC 2.0 client with canonical DevMCP helpers and optional session token auth.

## Dependencies

- Python 3.10+ (stdlib only).
