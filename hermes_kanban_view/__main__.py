"""Allow ``python3 -m hermes_kanban_view`` execution."""

from .cli import main

if __name__ == "__main__":
    raise SystemExit(main())
