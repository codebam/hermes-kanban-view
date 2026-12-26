# hermes-kanban-view

Minimal, zero-dependency, strictly read-only CLI viewer for Hermes Kanban boards (`~/.hermes/kanban/boards/*/kanban.db`).

## Read-Only Guarantee

- Opens SQLite via `file:<path>?mode=ro` + `PRAGMA query_only = ON` + `PRAGMA busy_timeout = 500`.
- Uses a short `BEGIN DEFERRED` / `ROLLBACK` read snapshot and **closes the connection immediately** after every refresh so active Hermes workers and passive WAL checkpoints are never blocked or starved.
- Never touches `.init.lock`, `.dispatch.lock`, or missing databases.
- Automatically falls back to `?mode=ro&immutable=1` on non-writable directories without `-shm`.

## Usage

```bash
# Live refresh on current board (~/.hermes/kanban/current)
./hermes-kanban-view

# One-shot snapshot (also auto-selected when stdout is piped)
./hermes-kanban-view --once
./hermes-kanban-view nixos --once

# List discovered boards with status counts
./hermes-kanban-view --list

# Merge all active boards into one side-by-side view
./hermes-kanban-view --all-boards --once

# Show all 8 canonical workflow columns, only non-empty, or custom subset
./hermes-kanban-view --all-columns --once
./hermes-kanban-view --non-empty --once
./hermes-kanban-view --columns todo,ready,running,blocked,done --once

# Include archived cards or point at any kanban.db directly
./hermes-kanban-view --archived --once
./hermes-kanban-view --db ~/.hermes/kanban/boards/viewport/kanban.db --once

# Optional install to PATH
ln -s "$(pwd)/hermes-kanban-view" ~/.local/bin/hermes-kanban-view
```

## Live Mode Keys

| Key | Action |
|---|---|
| `q` / `Ctrl-C` | Quit |
| `r` | Refresh immediately |
| `j` / `k` or `↓` / `↑` | Scroll cards vertically (`g` top) |
| `h` / `l` or `←` / `→` | Pan columns horizontally |
| `Tab` / `]` / `[` | Cycle boards (including All Boards) |
| `a` | Toggle `archived` column |
| `e` | Cycle column filter (`core` / `all` / `non-empty`) |
