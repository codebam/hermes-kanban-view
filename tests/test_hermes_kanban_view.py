"""Automated tests for hermes-kanban-view (read-only SQLite, rendering, CLI, PTY live mode)."""

from __future__ import annotations

import json
import os
import pty
import select
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from hermes_kanban_view.db import (
    BoardMeta,
    TaskCard,
    discover_boards,
    load_all_boards_snapshot,
    load_board_snapshot,
    load_board_summary,
    open_readonly,
    resolve_board,
)
from hermes_kanban_view.render import (
    RenderOptions,
    display_width,
    render_board,
    render_board_list,
    sanitize_text,
    select_columns,
    strip_ansi,
)

FULL_SCHEMA_SQL = """
PRAGMA journal_mode = WAL;
CREATE TABLE tasks (
    id TEXT PRIMARY KEY,
    title TEXT NOT NULL,
    body TEXT,
    assignee TEXT,
    status TEXT NOT NULL,
    priority INTEGER DEFAULT 0,
    created_by TEXT,
    created_at INTEGER NOT NULL,
    started_at INTEGER,
    completed_at INTEGER,
    consecutive_failures INTEGER NOT NULL DEFAULT 0,
    worker_pid INTEGER,
    last_failure_error TEXT,
    last_heartbeat_at INTEGER,
    current_run_id INTEGER,
    model_override TEXT,
    goal_mode INTEGER NOT NULL DEFAULT 0,
    tenant TEXT,
    branch_name TEXT,
    block_kind TEXT,
    scheduled_until INTEGER
);
CREATE TABLE task_links (
    parent_id TEXT NOT NULL,
    child_id TEXT NOT NULL,
    PRIMARY KEY (parent_id, child_id)
);
CREATE TABLE task_runs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    status TEXT NOT NULL,
    started_at INTEGER NOT NULL
);
CREATE TABLE task_comments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    task_id TEXT NOT NULL,
    author TEXT NOT NULL,
    body TEXT NOT NULL,
    created_at INTEGER NOT NULL
);
"""


def _make_board(
    boards_dir: Path,
    slug: str,
    *,
    name: str | None = None,
    archived: bool = False,
    tasks: list[dict] | None = None,
    links: list[tuple[str, str]] | None = None,
    create_db: bool = True,
) -> Path:
    bdir = boards_dir / slug
    bdir.mkdir(parents=True, exist_ok=True)
    (bdir / "board.json").write_text(
        json.dumps(
            {
                "slug": slug,
                "name": name or slug.title(),
                "description": f"Board {slug}",
                "archived": archived,
            }
        ),
        encoding="utf-8",
    )
    db_path = bdir / "kanban.db"
    if create_db:
        con = sqlite3.connect(db_path)
        con.executescript(FULL_SCHEMA_SQL)
        now = int(time.time())
        for t in tasks or []:
            con.execute(
                """
                INSERT INTO tasks (
                    id, title, body, assignee, status, priority, created_at,
                    started_at, completed_at, consecutive_failures, worker_pid,
                    last_failure_error, last_heartbeat_at, model_override,
                    goal_mode, block_kind, scheduled_until
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    t["id"],
                    t["title"],
                    t.get("body"),
                    t.get("assignee"),
                    t["status"],
                    t.get("priority", 0),
                    t.get("created_at", now - 600),
                    t.get("started_at"),
                    t.get("completed_at"),
                    t.get("consecutive_failures", 0),
                    t.get("worker_pid"),
                    t.get("last_failure_error"),
                    t.get("last_heartbeat_at"),
                    t.get("model_override"),
                    t.get("goal_mode", 0),
                    t.get("block_kind"),
                    t.get("scheduled_until"),
                ),
            )
        for p, c in links or []:
            con.execute("INSERT INTO task_links (parent_id, child_id) VALUES (?, ?)", (p, c))
        con.commit()
        con.close()
    return db_path


class ReadOnlyDbTests(unittest.TestCase):
    def test_wal_never_blocks_active_writer_and_sees_live_commits(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            boards_dir = Path(td) / "boards"
            now = int(time.time())
            db_path = _make_board(
                boards_dir,
                "alpha",
                tasks=[
                    {"id": "t_1", "title": "Initial running task", "status": "running", "priority": 90, "started_at": now - 30}
                ],
            )
            meta = resolve_board("alpha", boards_dir=boards_dir)

            # Writer starts an uncommitted write transaction.
            writer = sqlite3.connect(db_path, isolation_level=None)
            try:
                writer.execute("BEGIN IMMEDIATE")
                writer.execute(
                    "INSERT INTO tasks (id, title, status, created_at) VALUES ('t_2', 'Uncommitted', 'todo', ?)",
                    (now,),
                )
                # Reader must NOT block or see uncommitted row.
                snap1 = load_board_snapshot(meta, busy_timeout_ms=200)
                self.assertEqual(snap1.read_mode, "ro")
                self.assertEqual([t.id for t in snap1.tasks], ["t_1"])

                # Writer commits t_2 and immediately starts another write transaction.
                writer.execute("COMMIT")
                writer.execute("BEGIN IMMEDIATE")
                writer.execute("UPDATE tasks SET status='done' WHERE id='t_1'")

                # Reader sees committed t_2 immediately without blocking writer!
                snap2 = load_board_snapshot(meta, busy_timeout_ms=200)
                self.assertEqual(snap2.read_mode, "ro")
                self.assertEqual(sorted(t.id for t in snap2.tasks), ["t_1", "t_2"])

                writer.execute("COMMIT")

                # Because reader closed its connection immediately, TRUNCATE checkpoint succeeds with busy=0!
                busy, _log, _ckpt = writer.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()
                self.assertEqual(busy, 0)
            finally:
                writer.close()

    def test_open_readonly_refuses_writes_and_missing_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            boards_dir = Path(td) / "boards"
            missing = boards_dir / "ghost" / "kanban.db"
            with self.assertRaises(FileNotFoundError):
                open_readonly(missing)
            self.assertFalse(missing.exists())

            db_path = _make_board(boards_dir, "rocheck", tasks=[])
            conn, mode = open_readonly(db_path)
            self.assertEqual(mode, "ro")
            try:
                with self.assertRaises(sqlite3.OperationalError):
                    conn.execute(
                        "INSERT INTO tasks (id, title, status, created_at) VALUES ('t_bad', 'nope', 'todo', 1)"
                    )
            finally:
                conn.close()

    def test_readonly_directory_falls_back_to_immutable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            boards_dir = Path(td) / "boards"
            db_path = _make_board(
                boards_dir,
                "frozen",
                tasks=[{"id": "t_ice", "title": "Frozen card", "status": "done"}],
            )
            bdir = db_path.parent
            # Remove sidecars if any and make dir read-only so -shm cannot be created.
            for suffix in ("-wal", "-shm"):
                side = db_path.with_name(db_path.name + suffix)
                if side.exists():
                    side.unlink()
            os.chmod(bdir, 0o555)
            try:
                meta = resolve_board("frozen", boards_dir=boards_dir)
                snap = load_board_snapshot(meta)
                self.assertEqual(snap.read_mode, "immutable")
                self.assertEqual(len(snap.tasks), 1)
                self.assertEqual(snap.tasks[0].id, "t_ice")
            finally:
                os.chmod(bdir, 0o755)

    def test_minimal_legacy_schema_and_bad_utf8(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / "kanban.db"
            con = sqlite3.connect(db_path)
            con.execute("CREATE TABLE tasks (id TEXT PRIMARY KEY, title TEXT NOT NULL, status TEXT NOT NULL)")
            con.execute("INSERT INTO tasks VALUES ('t_blob', ?, 'todo')", (b"Bad utf8 \xff\xfe blob",))
            con.execute("INSERT INTO tasks VALUES ('t_text', CAST(X'42616420fffe2074657874' AS TEXT), 'todo')")
            con.commit()
            con.close()

            meta = resolve_board(db_path=db_path)
            snap = load_board_snapshot(meta)
            self.assertEqual(snap.read_mode, "ro")
            self.assertEqual(len(snap.tasks), 2)
            by_id = {t.id: t for t in snap.tasks}
            self.assertIn("\ufffd", by_id["t_blob"].title)
            self.assertIn("\ufffd", by_id["t_text"].title)

    def test_board_discovery_current_and_parent_links(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            kanban_dir = Path(td)
            boards_dir = kanban_dir / "boards"
            (kanban_dir / "current").write_text("beta\n", encoding="utf-8")

            _make_board(
                boards_dir,
                "alpha",
                tasks=[
                    {"id": "t_p1", "title": "Parent open", "status": "running"},
                    {"id": "t_p2", "title": "Parent done", "status": "done"},
                    {"id": "t_child", "title": "Child waiting", "status": "todo"},
                ],
                links=[("t_p1", "t_child"), ("t_p2", "t_child")],
            )
            _make_board(boards_dir, "beta", tasks=[{"id": "t_b1", "title": "Beta card", "status": "ready"}])
            _make_board(boards_dir, "old", archived=True, create_db=False)
            _make_board(boards_dir / "_archived", "old-123", archived=True, tasks=[{"id": "t_old", "title": "Old", "status": "done"}])

            active = discover_boards(boards_dir)
            self.assertEqual([b.slug for b in active], ["alpha", "beta"])
            self.assertTrue(active[1].is_current)

            resolved = resolve_board(boards_dir=boards_dir)
            self.assertEqual(resolved.slug, "beta")

            snap_alpha = load_board_snapshot(active[0])
            child = next(t for t in snap_alpha.tasks if t.id == "t_child")
            self.assertEqual(child.open_parents, 1)
            self.assertEqual(child.total_parents, 2)

            merged = load_all_boards_snapshot(active)
            self.assertTrue(merged.is_multi_board)
            self.assertEqual(len(merged.tasks), 4)

            with_arch = discover_boards(boards_dir, include_archived=True)
            self.assertIn("_archived/old-123", [b.slug for b in with_arch])


class RendererTests(unittest.TestCase):
    def _sample_snapshot(self):
        now = 1_800_000_000
        tasks = [
            TaskCard(id="t_tri", title="Triage item", status="triage", priority=50, assignee="scout", created_at=now - 500),
            TaskCard(id="t_todo1", title="Implement \x1b[31mANSI\x1b[0m safe title & very_long_unbroken_identifier_name.rs", status="todo", priority=85, assignee="fixer", created_at=now - 400, open_parents=2, goal_mode=1),
            TaskCard(id="t_sched", title="Nightly maintenance", status="scheduled", priority=60, assignee="watcher", scheduled_until=now + 900, created_at=now - 300),
            TaskCard(id="t_ready", title="日本語と🌐 wide chars test", status="ready", priority=75, assignee="fixer", created_at=now - 200),
            TaskCard(id="t_run1", title="Active worker task — building kernel", status="running", priority=100, assignee="fixer", started_at=now - 185, last_heartbeat_at=now - 12, worker_pid=42424, model_override="deepseek-v4.1-flash", run_count=2),
            TaskCard(id="t_blk1", title="Blocked merge conflict", status="blocked", priority=95, assignee="steward", block_kind="needs_input", consecutive_failures=2, last_failure_error="rebase conflict in Cargo.toml\nnext line"),
            TaskCard(id="t_rev1", title="Review PR #42", status="review", priority=80, assignee="steward", created_at=now - 100),
            TaskCard(id="t_done1", title="Completed render", status="done", priority=90, assignee="fixer", started_at=now - 1200, completed_at=now - 600),
            TaskCard(id="t_done2", title="Older completed", status="done", priority=10, assignee="scout", completed_at=now - 7200),
            TaskCard(id="t_arch1", title="Archived item", status="archived", priority=0, created_at=now - 86400),
        ]
        from hermes_kanban_view.db import BoardSnapshot

        return BoardSnapshot(
            slug="viewport",
            title="Viewport",
            tasks=tasks,
            fetched_at=now,
            read_mode="ro",
        ), now

    def test_sanitize_strips_ansi_and_controls(self) -> None:
        raw = "\x1b[31mRed\x1b[0m\r\n\tNext\x07"
        self.assertEqual(sanitize_text(raw), "Red Next")

    def test_width_and_alignment_invariants_across_terminal_sizes(self) -> None:
        snap, now = self._sample_snapshot()
        for width in (60, 80, 100, 120, 160, 220):
            for ascii_only in (False, True):
                for color in (False, True):
                    out = render_board(
                        snap,
                        RenderOptions(
                            width=width,
                            height=None,
                            color=color,
                            ascii_only=ascii_only,
                            column_mode="all",
                            include_archived=True,
                            now=now,
                        ),
                    )
                    for line in out.splitlines():
                        self.assertLessEqual(
                            display_width(line),
                            width,
                            f"Overflow at width={width}, ascii={ascii_only}, color={color}: {strip_ansi(line)!r}",
                        )
                    # Untrusted ANSI from card title must be sanitized away.
                    self.assertNotIn("\x1b[31mANSI\x1b[0m", out)

    def test_live_fixed_height_viewport_and_panning(self) -> None:
        snap, now = self._sample_snapshot()
        out = render_board(
            snap,
            RenderOptions(
                width=90,
                height=18,
                color=True,
                column_mode="all",
                col_offset=2,
                scroll_offset=0,
                now=now,
                live_footer="q quit · r refresh",
                interval_label="2s",
            ),
        )
        lines = out.splitlines()
        self.assertEqual(len(lines), 18)
        for line in lines:
            self.assertLessEqual(display_width(line), 90)
        plain_hdr = strip_ansi(lines[0])
        self.assertIn("◀2", plain_hdr)

    def test_column_selection_modes(self) -> None:
        cards = [
            TaskCard(id="1", title="a", status="done"),
            TaskCard(id="2", title="b", status="review"),
            TaskCard(id="3", title="c", status="custom_qa"),
            TaskCard(id="4", title="d", status="archived"),
        ]
        self.assertEqual(
            select_columns(cards, mode="core"),
            ["todo", "ready", "running", "blocked", "review", "done", "custom_qa"],
        )
        self.assertEqual(
            select_columns(cards, mode="non-empty"),
            ["review", "done", "custom_qa"],
        )
        self.assertEqual(
            select_columns(cards, mode="non-empty", include_archived=True),
            ["review", "done", "custom_qa", "archived"],
        )
        self.assertEqual(
            select_columns(cards, explicit_columns=("running", "done")),
            ["running", "done"],
        )

    def test_render_board_list_table(self) -> None:
        table = render_board_list(
            [
                {
                    "slug": "viewport",
                    "name": "Viewport",
                    "current": True,
                    "archived": False,
                    "total": 5,
                    "counts": {"running": 1, "done": 4},
                    "error": None,
                }
            ],
            color=False,
        )
        self.assertIn("* viewport", table)
        self.assertIn("RUNNING", table)


class CliEndToEndTests(unittest.TestCase):
    def test_cli_once_list_json_and_missing(self) -> None:
        exe = str(ROOT / "hermes-kanban-view")
        with tempfile.TemporaryDirectory() as td:
            kanban_dir = Path(td)
            boards_dir = kanban_dir / "boards"
            (kanban_dir / "current").write_text("demo\n", encoding="utf-8")
            _make_board(
                boards_dir,
                "demo",
                name="Demo Board",
                tasks=[
                    {"id": "t_1", "title": "Ship CLI", "status": "running", "priority": 95, "assignee": "fixer"},
                    {"id": "t_2", "title": "Write tests", "status": "done", "priority": 80, "assignee": "scout"},
                ],
            )

            # --once
            r1 = subprocess.run(
                [exe, "--boards-dir", str(boards_dir), "--once", "--width", "120", "--no-color"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(r1.returncode, 0, r1.stderr)
            self.assertIn("Demo Board", r1.stdout)
            self.assertIn("Running (1)", r1.stdout)
            self.assertIn("Ship CLI", r1.stdout)

            # --list
            r2 = subprocess.run(
                [exe, "--boards-dir", str(boards_dir), "--list", "--no-color"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(r2.returncode, 0, r2.stderr)
            self.assertIn("* demo", r2.stdout)

            # --json
            r3 = subprocess.run(
                [exe, "--boards-dir", str(boards_dir), "--json"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(r3.returncode, 0, r3.stderr)
            payload = json.loads(r3.stdout)
            self.assertEqual(payload["slug"], "demo")
            self.assertEqual(payload["read_mode"], "ro")
            self.assertEqual(len(payload["tasks"]), 2)

            # Missing board exits 1 gracefully
            r4 = subprocess.run(
                [exe, "nonexistent", "--boards-dir", str(boards_dir), "--once", "--no-color"],
                capture_output=True,
                text=True,
                check=False,
            )
            self.assertEqual(r4.returncode, 1)
            self.assertIn("[MISSING]", r4.stdout)

    def test_live_mode_pty_navigation_and_clean_exit(self) -> None:
        exe = str(ROOT / "hermes-kanban-view")
        with tempfile.TemporaryDirectory() as td:
            boards_dir = Path(td) / "boards"
            _make_board(
                boards_dir,
                "one",
                tasks=[{"id": "t_1", "title": "Board One Task", "status": "running", "priority": 90}],
            )
            _make_board(
                boards_dir,
                "two",
                tasks=[{"id": "t_2", "title": "Board Two Task", "status": "blocked", "block_kind": "needs_input"}],
            )

            master_fd, slave_fd = pty.openpty()
            proc = subprocess.Popen(
                [exe, "one", "--boards-dir", str(boards_dir), "--watch", "-i", "0.2", "--width", "120"],
                stdin=slave_fd,
                stdout=slave_fd,
                stderr=slave_fd,
                close_fds=True,
            )
            os.close(slave_fd)
            chunks: list[bytes] = []
            try:
                def drain(timeout: float) -> None:
                    deadline = time.monotonic() + timeout
                    while time.monotonic() < deadline:
                        r, _, _ = select.select([master_fd], [], [], max(0.01, deadline - time.monotonic()))
                        if not r:
                            break
                        try:
                            data = os.read(master_fd, 4096)
                            if not data:
                                break
                            chunks.append(data)
                        except OSError:
                            break

                drain(0.5)
                # Toggle archived, cycle columns, switch board with Tab, then quit.
                for key in (b"a", b"e", b"\t", b"r", b"q"):
                    os.write(master_fd, key)
                    drain(0.15)
                proc.wait(timeout=5.0)
                drain(0.2)
            finally:
                os.close(master_fd)
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=2.0)

            output = b"".join(chunks).decode("utf-8", errors="replace")
            self.assertEqual(proc.returncode, 0)
            self.assertIn("\x1b[?1049h", output)  # entered alt screen
            self.assertIn("\x1b[?1049l", output)  # exited alt screen cleanly
            self.assertIn("Board One Task", output)
            self.assertIn("Board Two Task", output)


if __name__ == "__main__":
    unittest.main()
