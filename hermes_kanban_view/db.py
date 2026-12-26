"""Strict read-only SQLite access and board discovery for Hermes Kanban."""

from __future__ import annotations

import contextlib
import json
import os
import sqlite3
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Iterable, Optional

ARCHIVED_STATUS = "archived"


@dataclass(frozen=True)
class ColumnSpec:
    """Canonical Hermes Kanban column metadata."""

    key: str
    label: str
    icon: str
    ascii_icon: str


# Canonical Hermes column order (mirrors hermes_cli.kanban_workflow.DEFAULT_WORKFLOW).
# Single-cell BMP glyphs are used so every monospace terminal keeps exact column alignment.
WORKFLOW_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec("triage", "Triage", "◇", "<>"),
    ColumnSpec("todo", "Todo", "◻", "[]"),
    ColumnSpec("scheduled", "Scheduled", "◷", "@"),
    ColumnSpec("ready", "Ready", "▸", ">"),
    ColumnSpec("running", "Running", "●", "*"),
    ColumnSpec("blocked", "Blocked", "⊘", "!"),
    ColumnSpec("review", "Review", "◎", "?"),
    ColumnSpec("done", "Done", "✓", "+"),
)

ARCHIVED_COLUMN = ColumnSpec(ARCHIVED_STATUS, "Archived", "—", "-")

COLUMN_BY_KEY: dict[str, ColumnSpec] = {
    c.key: c for c in (*WORKFLOW_COLUMNS, ARCHIVED_COLUMN)
}

CORE_COLUMN_KEYS: tuple[str, ...] = ("todo", "ready", "running", "blocked", "done")
TERMINAL_STATUSES: frozenset[str] = frozenset({"done", ARCHIVED_STATUS})


def column_spec_for(key: str) -> ColumnSpec:
    """Return canonical ColumnSpec or synthesize one for a custom status key."""
    spec = COLUMN_BY_KEY.get(key)
    if spec is not None:
        return spec
    label = " ".join(part.capitalize() for part in key.replace("_", "-").split("-") if part) or key
    return ColumnSpec(key, label, "•", "-")


@dataclass(frozen=True)
class BoardMeta:
    """Metadata for a discovered Hermes Kanban board."""

    slug: str
    name: str
    description: str
    icon: str
    default_workdir: Optional[str]
    db_path: Path
    archived: bool = False
    is_current: bool = False
    has_db: bool = False


@dataclass(frozen=True)
class TaskCard:
    """Read-only projection of a row in ``tasks`` plus lightweight relation counts."""

    id: str
    title: str
    status: str
    priority: int = 0
    assignee: Optional[str] = None
    board_slug: str = ""
    created_at: Optional[int] = None
    started_at: Optional[int] = None
    completed_at: Optional[int] = None
    last_heartbeat_at: Optional[int] = None
    scheduled_until: Optional[int] = None
    worker_pid: Optional[int] = None
    consecutive_failures: int = 0
    block_kind: Optional[str] = None
    last_failure_error: Optional[str] = None
    model_override: Optional[str] = None
    goal_mode: int = 0
    current_run_id: Optional[int] = None
    tenant: Optional[str] = None
    branch_name: Optional[str] = None
    body: Optional[str] = None
    open_parents: int = 0
    total_parents: int = 0
    children_count: int = 0
    run_count: int = 0
    comment_count: int = 0

    def to_dict(self) -> dict:
        return {
            "id": self.id,
            "title": self.title,
            "status": self.status,
            "priority": self.priority,
            "assignee": self.assignee,
            "board": self.board_slug,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "last_heartbeat_at": self.last_heartbeat_at,
            "scheduled_until": self.scheduled_until,
            "worker_pid": self.worker_pid,
            "consecutive_failures": self.consecutive_failures,
            "block_kind": self.block_kind,
            "last_failure_error": self.last_failure_error,
            "model_override": self.model_override,
            "goal_mode": bool(self.goal_mode),
            "current_run_id": self.current_run_id,
            "tenant": self.tenant,
            "branch_name": self.branch_name,
            "open_parents": self.open_parents,
            "total_parents": self.total_parents,
            "children_count": self.children_count,
            "run_count": self.run_count,
            "comment_count": self.comment_count,
        }


@dataclass
class BoardSnapshot:
    """Point-in-time read-only snapshot of one board or an aggregated multi-board view."""

    slug: str
    title: str
    description: str = ""
    db_path: Optional[Path] = None
    board_slugs: list[str] = field(default_factory=list)
    tasks: list[TaskCard] = field(default_factory=list)
    fetched_at: float = field(default_factory=time.time)
    read_mode: str = "ro"  # ro | immutable | missing | busy | error
    error: Optional[str] = None
    is_multi_board: bool = False

    def status_counts(self) -> dict[str, int]:
        counts: dict[str, int] = {}
        for t in self.tasks:
            counts[t.status] = counts.get(t.status, 0) + 1
        return counts

    def to_dict(self) -> dict:
        return {
            "slug": self.slug,
            "title": self.title,
            "description": self.description,
            "db_path": str(self.db_path) if self.db_path else None,
            "boards": self.board_slugs,
            "read_mode": self.read_mode,
            "fetched_at": self.fetched_at,
            "error": self.error,
            "counts": self.status_counts(),
            "tasks": [t.to_dict() for t in self.tasks],
        }


def _lossy_utf8(raw: bytes) -> str:
    return raw.decode("utf-8", errors="replace")


def default_hermes_home() -> Path:
    env_home = os.environ.get("HERMES_HOME")
    if env_home:
        return Path(env_home).expanduser()
    return Path.home() / ".hermes"


def default_kanban_dir(boards_dir: Optional[Path] = None) -> Path:
    if boards_dir is not None:
        return boards_dir.parent
    env_dir = os.environ.get("HERMES_KANBAN_DIR")
    if env_dir:
        return Path(env_dir).expanduser()
    return default_hermes_home() / "kanban"


def default_boards_dir(boards_dir: Optional[Path] = None) -> Path:
    if boards_dir is not None:
        return boards_dir.expanduser()
    return default_kanban_dir() / "boards"


def read_current_board_slug(boards_dir: Optional[Path] = None) -> Optional[str]:
    """Read ``<kanban_dir>/current`` if present and non-empty."""
    current_file = default_kanban_dir(boards_dir) / "current"
    try:
        slug = current_file.read_text(encoding="utf-8").strip()
        return slug or None
    except OSError:
        return None


def _default_display_name(slug: str) -> str:
    return " ".join(p.capitalize() for p in slug.replace("_", "-").split("-") if p) or slug


def _read_board_meta_from_dir(
    board_dir: Path,
    *,
    slug_override: Optional[str] = None,
    current_slug: Optional[str] = None,
    force_archived: bool = False,
) -> BoardMeta:
    slug = slug_override or board_dir.name
    meta_file = board_dir / "board.json"
    db_path = board_dir / "kanban.db"
    raw: dict = {}
    if meta_file.is_file():
        try:
            loaded = json.loads(meta_file.read_text(encoding="utf-8-sig"))
            if isinstance(loaded, dict):
                raw = loaded
        except (OSError, ValueError):
            pass
    archived = force_archived or bool(raw.get("archived", False))
    return BoardMeta(
        slug=slug,
        name=str(raw.get("name") or _default_display_name(slug)),
        description=str(raw.get("description") or ""),
        icon=str(raw.get("icon") or ""),
        default_workdir=raw.get("default_workdir") or None,
        db_path=db_path,
        archived=archived,
        is_current=(not archived and current_slug == slug),
        has_db=db_path.is_file(),
    )


def discover_boards(
    boards_dir: Optional[Path] = None,
    *,
    include_archived: bool = False,
    include_without_db: bool = False,
    include_default_root_db: bool = False,
) -> list[BoardMeta]:
    """Discover Hermes Kanban boards under ``~/.hermes/kanban/boards/*/kanban.db``."""
    root = default_boards_dir(boards_dir)
    current_slug = read_current_board_slug(boards_dir)
    found: list[BoardMeta] = []

    if root.is_dir():
        for child in sorted(root.iterdir(), key=lambda p: p.name.lower()):
            if not child.is_dir() or child.name.startswith("."):
                continue
            if child.name == "_archived":
                continue
            if not ((child / "kanban.db").is_file() or (child / "board.json").is_file()):
                continue
            meta = _read_board_meta_from_dir(child, current_slug=current_slug)
            if meta.archived and not include_archived:
                continue
            if not meta.has_db and not include_without_db:
                continue
            found.append(meta)

        if include_archived:
            archived_dir = root / "_archived"
            if archived_dir.is_dir():
                for child in sorted(archived_dir.iterdir(), key=lambda p: p.name.lower()):
                    if not child.is_dir():
                        continue
                    if not ((child / "kanban.db").is_file() or (child / "board.json").is_file()):
                        continue
                    meta = _read_board_meta_from_dir(
                        child,
                        slug_override=f"_archived/{child.name}",
                        current_slug=None,
                        force_archived=True,
                    )
                    if not meta.has_db and not include_without_db:
                        continue
                    found.append(meta)

    if include_default_root_db:
        root_db = default_hermes_home() / "kanban.db"
        if root_db.is_file():
            found.append(
                BoardMeta(
                    slug="default",
                    name="Default (legacy root)",
                    description=str(root_db),
                    icon="",
                    default_workdir=None,
                    db_path=root_db,
                    archived=False,
                    is_current=(current_slug == "default"),
                    has_db=True,
                )
            )

    return found


def resolve_board(
    board: Optional[str] = None,
    *,
    db_path: Optional[Path] = None,
    boards_dir: Optional[Path] = None,
    include_archived: bool = False,
) -> BoardMeta:
    """Resolve the target board using CLI args, env vars, ``current``, or first active board."""
    if db_path is not None:
        resolved = db_path.expanduser()
        parent_meta = resolved.parent / "board.json"
        if parent_meta.is_file() and resolved.name == "kanban.db":
            meta = _read_board_meta_from_dir(resolved.parent)
            return BoardMeta(
                slug=meta.slug,
                name=meta.name,
                description=meta.description,
                icon=meta.icon,
                default_workdir=meta.default_workdir,
                db_path=resolved,
                archived=meta.archived,
                is_current=meta.is_current,
                has_db=resolved.is_file(),
            )
        slug = resolved.parent.name if resolved.name == "kanban.db" else resolved.stem
        return BoardMeta(
            slug=slug,
            name=_default_display_name(slug),
            description=str(resolved),
            icon="",
            default_workdir=None,
            db_path=resolved,
            archived=False,
            is_current=False,
            has_db=resolved.is_file(),
        )

    if board is None:
        env_db = os.environ.get("HERMES_KANBAN_DB")
        if env_db:
            return resolve_board(db_path=Path(env_db), boards_dir=boards_dir)
        board = os.environ.get("HERMES_KANBAN_BOARD") or read_current_board_slug(boards_dir)

    root = default_boards_dir(boards_dir)

    if board == "default":
        root_db = default_hermes_home() / "kanban.db"
        return BoardMeta(
            slug="default",
            name="Default (legacy root)",
            description=str(root_db),
            icon="",
            default_workdir=None,
            db_path=root_db,
            archived=False,
            is_current=(read_current_board_slug(boards_dir) == "default"),
            has_db=root_db.is_file(),
        )

    if board is not None:
        # Allow selecting `_archived/<name>` explicitly or normal `<slug>`.
        candidate = root / board
        if candidate.is_dir() and ((candidate / "kanban.db").is_file() or (candidate / "board.json").is_file()):
            return _read_board_meta_from_dir(
                candidate,
                slug_override=board,
                current_slug=read_current_board_slug(boards_dir),
                force_archived=board.startswith("_archived/"),
            )
        # Try matching discovered boards case-insensitively.
        discovered = discover_boards(boards_dir, include_archived=True, include_without_db=True)
        for item in discovered:
            if item.slug.lower() == board.lower():
                return item
        # Return synthesized missing BoardMeta so caller reports a clean message.
        return BoardMeta(
            slug=board,
            name=_default_display_name(board),
            description="",
            icon="",
            default_workdir=None,
            db_path=root / board / "kanban.db",
            archived=False,
            is_current=False,
            has_db=False,
        )

    discovered = discover_boards(boards_dir, include_archived=include_archived)
    if discovered:
        for item in discovered:
            if item.is_current:
                return item
        return discovered[0]

    # Fall back to legacy ~/.hermes/kanban.db if present.
    root_db = default_hermes_home() / "kanban.db"
    if root_db.is_file():
        return resolve_board("default", boards_dir=boards_dir)

    return BoardMeta(
        slug="none",
        name="No Kanban Boards Found",
        description=str(root),
        icon="",
        default_workdir=None,
        db_path=root / "kanban.db",
        archived=False,
        is_current=False,
        has_db=False,
    )


def _sqlite_ro_uri(db_path: Path, *, immutable: bool = False) -> str:
    uri = db_path.resolve().as_uri() + "?mode=ro"
    if immutable:
        uri += "&immutable=1"
    return uri


def open_readonly(
    db_path: Path,
    *,
    busy_timeout_ms: int = 500,
) -> tuple[sqlite3.Connection, str]:
    """Open ``db_path`` strictly read-only without ever creating files or blocking workers.

    Primary path uses ``?mode=ro`` + ``PRAGMA query_only=ON`` so live WAL frames committed
    by active Hermes workers are immediately visible without taking write locks. If the
    containing directory is non-writable and lacks a ``-shm`` sidecar, falls back to
    ``?mode=ro&immutable=1``.

    Callers MUST close the returned connection immediately after reading so passive WAL
    checkpoints are never held back by a long-lived reader snapshot.
    """
    if not db_path.is_file():
        raise FileNotFoundError(f"kanban database not found: {db_path}")

    def _connect(immutable: bool) -> sqlite3.Connection:
        conn = sqlite3.connect(
            _sqlite_ro_uri(db_path, immutable=immutable),
            uri=True,
            timeout=busy_timeout_ms / 1000.0,
            isolation_level=None,
        )
        try:
            conn.row_factory = sqlite3.Row
            conn.text_factory = _lossy_utf8
            conn.execute("PRAGMA query_only = ON")
            conn.execute(f"PRAGMA busy_timeout = {int(busy_timeout_ms)}")
            # Probe readability inside _connect so read-only dir fallback triggers cleanly.
            conn.execute("SELECT 1 FROM sqlite_master LIMIT 1").fetchone()
            return conn
        except BaseException:
            with contextlib.suppress(Exception):
                conn.close()
            raise

    try:
        return _connect(immutable=False), "ro"
    except sqlite3.OperationalError as exc:
        msg = str(exc).lower()
        if "readonly" in msg or "unable to open" in msg:
            return _connect(immutable=True), "immutable"
        raise


def _table_exists(conn: sqlite3.Connection, table_name: str) -> bool:
    row = conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=? LIMIT 1",
        (table_name,),
    ).fetchone()
    return row is not None


def _table_columns(conn: sqlite3.Connection, table_name: str) -> set[str]:
    rows = conn.execute(f'PRAGMA table_info("{table_name}")').fetchall()
    return {str(r["name"]) for r in rows}


_OPTIONAL_TASK_COLUMNS: tuple[str, ...] = (
    "priority",
    "assignee",
    "created_at",
    "started_at",
    "completed_at",
    "last_heartbeat_at",
    "scheduled_until",
    "worker_pid",
    "consecutive_failures",
    "block_kind",
    "last_failure_error",
    "model_override",
    "goal_mode",
    "current_run_id",
    "tenant",
    "branch_name",
    "body",
)


def _as_int(val: object, default: Optional[int] = None) -> Optional[int]:
    if val is None:
        return default
    try:
        return int(val)
    except (TypeError, ValueError):
        return default


def _as_text(val: object, default: str = "") -> str:
    if val is None:
        return default
    if isinstance(val, (bytes, bytearray, memoryview)):
        return bytes(val).decode("utf-8", errors="replace")
    return str(val)


def _as_opt_text(val: object) -> Optional[str]:
    if val is None:
        return None
    txt = _as_text(val)
    return txt or None


def load_board_snapshot(
    meta: BoardMeta,
    *,
    busy_timeout_ms: int = 500,
) -> BoardSnapshot:
    """Read a complete, consistent snapshot of a single board and close the DB immediately."""
    now = time.time()
    if not meta.db_path.is_file():
        return BoardSnapshot(
            slug=meta.slug,
            title=meta.name,
            description=meta.description,
            db_path=meta.db_path,
            board_slugs=[meta.slug],
            tasks=[],
            fetched_at=now,
            read_mode="missing",
            error=f"Database not found: {meta.db_path}",
        )

    try:
        conn, mode = open_readonly(meta.db_path, busy_timeout_ms=busy_timeout_ms)
    except sqlite3.OperationalError as exc:
        msg = str(exc)
        is_busy = "locked" in msg.lower() or "busy" in msg.lower()
        return BoardSnapshot(
            slug=meta.slug,
            title=meta.name,
            description=meta.description,
            db_path=meta.db_path,
            board_slugs=[meta.slug],
            tasks=[],
            fetched_at=now,
            read_mode="busy" if is_busy else "error",
            error=msg,
        )
    except (sqlite3.DatabaseError, OSError) as exc:
        return BoardSnapshot(
            slug=meta.slug,
            title=meta.name,
            description=meta.description,
            db_path=meta.db_path,
            board_slugs=[meta.slug],
            tasks=[],
            fetched_at=now,
            read_mode="error",
            error=str(exc),
        )

    try:
        with contextlib.closing(conn):
            # Take a single read-only WAL snapshot across tasks/links/runs/comments.
            # Because PRAGMA query_only=ON and ?mode=ro are active, BEGIN DEFERRED
            # never acquires a write lock and ROLLBACK releases the read mark cleanly.
            in_txn = False
            try:
                conn.execute("BEGIN DEFERRED")
                in_txn = True
            except sqlite3.OperationalError:
                in_txn = False
            try:
                if not _table_exists(conn, "tasks"):
                    return BoardSnapshot(
                        slug=meta.slug,
                        title=meta.name,
                        description=meta.description,
                        db_path=meta.db_path,
                        board_slugs=[meta.slug],
                        tasks=[],
                        fetched_at=now,
                        read_mode="error",
                        error="Missing 'tasks' table in database",
                    )

                cols = _table_columns(conn, "tasks")
                select_cols = ["id", "title", "status"] + [
                    c for c in _OPTIONAL_TASK_COLUMNS if c in cols
                ]
                col_sql = ", ".join(f'"{c}"' for c in select_cols)
                rows = conn.execute(f"SELECT {col_sql} FROM tasks").fetchall()

                status_by_id = {str(r["id"]): str(r["status"]) for r in rows}

                # Optional relation counts (never fail if table missing in older/minimal DBs).
                open_parents: dict[str, int] = {}
                total_parents: dict[str, int] = {}
                children_count: dict[str, int] = {}
                if _table_exists(conn, "task_links"):
                    for lr in conn.execute("SELECT parent_id, child_id FROM task_links").fetchall():
                        pid = str(lr["parent_id"])
                        cid = str(lr["child_id"])
                        total_parents[cid] = total_parents.get(cid, 0) + 1
                        children_count[pid] = children_count.get(pid, 0) + 1
                        pstatus = status_by_id.get(pid)
                        if pstatus is not None and pstatus not in TERMINAL_STATUSES:
                            open_parents[cid] = open_parents.get(cid, 0) + 1

                run_count: dict[str, int] = {}
                if _table_exists(conn, "task_runs"):
                    for rr in conn.execute(
                        "SELECT task_id, COUNT(*) AS n FROM task_runs GROUP BY task_id"
                    ).fetchall():
                        run_count[str(rr["task_id"])] = int(rr["n"])

                comment_count: dict[str, int] = {}
                if _table_exists(conn, "task_comments"):
                    for cr in conn.execute(
                        "SELECT task_id, COUNT(*) AS n FROM task_comments GROUP BY task_id"
                    ).fetchall():
                        comment_count[str(cr["task_id"])] = int(cr["n"])
            finally:
                if in_txn:
                    with contextlib.suppress(sqlite3.Error):
                        conn.execute("ROLLBACK")

            tasks: list[TaskCard] = []
            for r in rows:
                keys = r.keys()
                tid = _as_text(r["id"])
                tasks.append(
                    TaskCard(
                        id=tid,
                        title=_as_text(r["title"]),
                        status=_as_text(r["status"], "todo") or "todo",
                        priority=_as_int(r["priority"], 0) if "priority" in keys else 0,
                        assignee=_as_opt_text(r["assignee"]) if "assignee" in keys else None,
                        board_slug=meta.slug,
                        created_at=_as_int(r["created_at"]) if "created_at" in keys else None,
                        started_at=_as_int(r["started_at"]) if "started_at" in keys else None,
                        completed_at=_as_int(r["completed_at"]) if "completed_at" in keys else None,
                        last_heartbeat_at=_as_int(r["last_heartbeat_at"]) if "last_heartbeat_at" in keys else None,
                        scheduled_until=_as_int(r["scheduled_until"]) if "scheduled_until" in keys else None,
                        worker_pid=_as_int(r["worker_pid"]) if "worker_pid" in keys else None,
                        consecutive_failures=_as_int(r["consecutive_failures"], 0)
                        if "consecutive_failures" in keys
                        else 0,
                        block_kind=_as_opt_text(r["block_kind"]) if "block_kind" in keys else None,
                        last_failure_error=_as_opt_text(r["last_failure_error"])
                        if "last_failure_error" in keys
                        else None,
                        model_override=_as_opt_text(r["model_override"])
                        if "model_override" in keys
                        else None,
                        goal_mode=_as_int(r["goal_mode"], 0) if "goal_mode" in keys else 0,
                        current_run_id=_as_int(r["current_run_id"]) if "current_run_id" in keys else None,
                        tenant=_as_opt_text(r["tenant"]) if "tenant" in keys else None,
                        branch_name=_as_opt_text(r["branch_name"]) if "branch_name" in keys else None,
                        body=_as_opt_text(r["body"]) if "body" in keys else None,
                        open_parents=open_parents.get(tid, 0),
                        total_parents=total_parents.get(tid, 0),
                        children_count=children_count.get(tid, 0),
                        run_count=run_count.get(tid, 0),
                        comment_count=comment_count.get(tid, 0),
                    )
                )

            return BoardSnapshot(
                slug=meta.slug,
                title=meta.name,
                description=meta.description,
                db_path=meta.db_path,
                board_slugs=[meta.slug],
                tasks=tasks,
                fetched_at=now,
                read_mode=mode,
                error=None,
            )
    except sqlite3.OperationalError as exc:
        msg = str(exc)
        is_busy = "locked" in msg.lower() or "busy" in msg.lower()
        return BoardSnapshot(
            slug=meta.slug,
            title=meta.name,
            description=meta.description,
            db_path=meta.db_path,
            board_slugs=[meta.slug],
            tasks=[],
            fetched_at=now,
            read_mode="busy" if is_busy else "error",
            error=msg,
        )
    except sqlite3.DatabaseError as exc:
        return BoardSnapshot(
            slug=meta.slug,
            title=meta.name,
            description=meta.description,
            db_path=meta.db_path,
            board_slugs=[meta.slug],
            tasks=[],
            fetched_at=now,
            read_mode="error",
            error=str(exc),
        )


def load_all_boards_snapshot(
    boards: Iterable[BoardMeta],
    *,
    busy_timeout_ms: int = 500,
) -> BoardSnapshot:
    """Merge snapshots from multiple boards into a single read-only view."""
    now = time.time()
    all_tasks: list[TaskCard] = []
    slugs: list[str] = []
    errors: list[str] = []
    modes: set[str] = set()

    for meta in boards:
        if not meta.has_db:
            continue
        snap = load_board_snapshot(meta, busy_timeout_ms=busy_timeout_ms)
        slugs.append(meta.slug)
        modes.add(snap.read_mode)
        if snap.error:
            errors.append(f"{meta.slug}: {snap.error}")
        all_tasks.extend(snap.tasks)

    if not slugs:
        return BoardSnapshot(
            slug="all",
            title="All Boards",
            description="No active kanban databases found",
            board_slugs=[],
            tasks=[],
            fetched_at=now,
            read_mode="missing",
            error="No kanban.db files found",
            is_multi_board=True,
        )

    read_mode = "ro"
    if "busy" in modes:
        read_mode = "busy"
    elif "error" in modes and not all_tasks:
        read_mode = "error"
    elif modes == {"immutable"}:
        read_mode = "immutable"

    return BoardSnapshot(
        slug="all",
        title=f"All Boards ({len(slugs)})",
        description=", ".join(slugs),
        db_path=None,
        board_slugs=slugs,
        tasks=all_tasks,
        fetched_at=now,
        read_mode=read_mode,
        error="; ".join(errors) if errors else None,
        is_multi_board=True,
    )


def load_board_summary(meta: BoardMeta, *, busy_timeout_ms: int = 500) -> dict:
    """Return lightweight status counts for ``--list``."""
    entry = {
        "slug": meta.slug,
        "name": meta.name,
        "current": meta.is_current,
        "archived": meta.archived,
        "db_path": str(meta.db_path),
        "has_db": meta.has_db,
        "total": 0,
        "counts": {},
        "error": None,
    }
    if not meta.has_db:
        return entry
    try:
        conn, _ = open_readonly(meta.db_path, busy_timeout_ms=busy_timeout_ms)
        with contextlib.closing(conn):
            if not _table_exists(conn, "tasks"):
                entry["error"] = "no tasks table"
                return entry
            counts: dict[str, int] = {}
            total = 0
            for r in conn.execute(
                "SELECT status, COUNT(*) AS n FROM tasks GROUP BY status"
            ).fetchall():
                st = str(r["status"])
                n = int(r["n"])
                counts[st] = n
                total += n
            entry["counts"] = counts
            entry["total"] = total
    except (sqlite3.Error, OSError) as exc:
        entry["error"] = str(exc)
    return entry
