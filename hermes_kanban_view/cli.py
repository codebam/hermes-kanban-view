"""CLI entrypoint and flicker-free live refresh loop for Hermes Kanban Viewer."""

from __future__ import annotations

import argparse
import json
import os
import select
import shutil
import signal
import sys
import termios
import time
import tty
from pathlib import Path
from typing import Optional, Sequence

from . import __version__
from .db import (
    BoardMeta,
    BoardSnapshot,
    discover_boards,
    load_all_boards_snapshot,
    load_board_snapshot,
    load_board_summary,
    resolve_board,
)
from .render import (
    RenderOptions,
    compute_column_layout,
    render_board,
    render_board_list,
    select_columns,
)

_ALT_SCREEN_ENTER = "\x1b[?1049h\x1b[?25l"
_ALT_SCREEN_EXIT = "\x1b[?25h\x1b[?1049l"
_COLUMN_MODES = ("core", "all", "non-empty")


def _resolve_color(mode: str, *, is_tty: bool) -> bool:
    if mode == "always":
        return True
    if mode == "never":
        return False
    if os.environ.get("NO_COLOR") is not None:
        return False
    if os.environ.get("TERM") == "dumb":
        return False
    return is_tty


def _parse_columns_arg(raw: Optional[str]) -> Optional[tuple[str, ...]]:
    if not raw:
        return None
    parts = tuple(p.strip() for p in raw.split(",") if p.strip())
    return parts or None


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="hermes-kanban-view",
        description=(
            "Minimal, read-only terminal viewer for Hermes Kanban boards "
            "(~/.hermes/kanban/boards/*/kanban.db)."
        ),
    )
    p.add_argument(
        "board",
        nargs="?",
        default=None,
        help="Board slug to view (defaults to ~/.hermes/kanban/current or first active board).",
    )
    p.add_argument(
        "-b",
        "--board",
        dest="board_flag",
        default=None,
        help="Explicit board slug (overrides positional board argument).",
    )
    p.add_argument(
        "--db",
        type=Path,
        default=None,
        help="Direct path to a kanban.db file (opened strictly read-only).",
    )
    p.add_argument(
        "--boards-dir",
        type=Path,
        default=None,
        help="Override boards directory (default: ~/.hermes/kanban/boards).",
    )
    p.add_argument(
        "-l",
        "--list",
        action="store_true",
        help="List discovered boards with status counts and exit.",
    )
    p.add_argument(
        "--all-boards",
        action="store_true",
        help="Merge tasks from all active boards into one side-by-side view.",
    )
    mode_group = p.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--once",
        action="store_true",
        help="Render a single snapshot to stdout and exit.",
    )
    mode_group.add_argument(
        "--watch",
        action="store_true",
        help="Force live refresh mode (default when stdout is a TTY).",
    )
    p.add_argument(
        "-i",
        "--interval",
        type=float,
        default=2.0,
        help="Live refresh interval in seconds (default: 2.0, min: 0.2).",
    )
    col_group = p.add_mutually_exclusive_group()
    col_group.add_argument(
        "-c",
        "--columns",
        default=None,
        help="Comma-separated status columns to show (e.g. todo,ready,running,blocked,done).",
    )
    col_group.add_argument(
        "-A",
        "--all-columns",
        action="store_true",
        help="Show all 8 canonical Hermes workflow columns even if empty.",
    )
    col_group.add_argument(
        "-E",
        "--non-empty",
        action="store_true",
        help="Show only columns that currently contain at least one card.",
    )
    p.add_argument(
        "--archived",
        action="store_true",
        help="Include the archived status column.",
    )
    p.add_argument(
        "--include-archived-boards",
        action="store_true",
        help="Include archived boards (including boards/_archived/*) in discovery and --list.",
    )
    p.add_argument(
        "-n",
        "--limit",
        type=int,
        default=10,
        help="Max cards shown per terminal column (done/archived) in --once mode; 0=unlimited (default: 10).",
    )
    p.add_argument(
        "--max-cards",
        type=int,
        default=0,
        help="Max cards shown per any column in --once mode; 0=unlimited (default: 0).",
    )
    p.add_argument(
        "-w",
        "--width",
        type=int,
        default=None,
        help="Override terminal column width (default: auto-detected).",
    )
    color_group = p.add_mutually_exclusive_group()
    color_group.add_argument(
        "--color",
        choices=("auto", "always", "never"),
        default="auto",
        help="ANSI color mode (default: auto; respects NO_COLOR).",
    )
    color_group.add_argument(
        "--no-color",
        action="store_true",
        help="Disable ANSI colors (alias for --color=never).",
    )
    p.add_argument(
        "--ascii",
        action="store_true",
        help="Use ASCII-only borders and icons.",
    )
    p.add_argument(
        "--json",
        action="store_true",
        help="Emit read-only board data (or --list summary) as JSON and exit.",
    )
    p.add_argument(
        "-V",
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    return p


def _column_mode_from_args(args: argparse.Namespace) -> str:
    if args.all_columns:
        return "all"
    if args.non_empty:
        return "non-empty"
    return "core"


def _read_key(fd: int) -> str:
    """Read a single key or ANSI arrow/shift-tab escape sequence without blocking."""
    ch = os.read(fd, 1)
    if not ch:
        return ""
    if ch != b"\x1b":
        return ch.decode("utf-8", errors="ignore")
    # Check briefly if an escape sequence follows ESC.
    r, _, _ = select.select([fd], [], [], 0.02)
    if not r:
        return "\x1b"
    seq = ch + os.read(fd, 4)
    return seq.decode("utf-8", errors="ignore")


def _paint_frame(frame: str) -> None:
    """Write a complete frame atomically to the alternate screen without flicker."""
    # Clear to end-of-line on every row so leftover characters from wider frames disappear.
    lines = frame.split("\n")
    buf = "\x1b[H" + "\x1b[K\n".join(lines) + "\x1b[K\x1b[J"
    sys.stdout.write(buf)
    sys.stdout.flush()


def _load_target_snapshot(
    target: Optional[BoardMeta],
    all_boards_list: list[BoardMeta],
    *,
    previous: Optional[BoardSnapshot],
) -> BoardSnapshot:
    if target is None:
        snap = load_all_boards_snapshot(all_boards_list)
    else:
        snap = load_board_snapshot(target)

    # Preserve last good cards across transient busy errors so live mode never flashes blank.
    if snap.read_mode == "busy" and previous is not None and previous.slug == snap.slug and previous.tasks:
        return BoardSnapshot(
            slug=previous.slug,
            title=previous.title,
            description=previous.description,
            db_path=previous.db_path,
            board_slugs=previous.board_slugs,
            tasks=previous.tasks,
            fetched_at=snap.fetched_at,
            read_mode="busy",
            error="DB busy — showing last snapshot",
            is_multi_board=previous.is_multi_board,
        )
    return snap


def _run_live(
    args: argparse.Namespace,
    *,
    initial_target: Optional[BoardMeta],
    boards: list[BoardMeta],
    color: bool,
    explicit_columns: Optional[tuple[str, ...]],
) -> int:
    interval = max(0.2, float(args.interval))
    column_mode = _column_mode_from_args(args)
    include_archived = bool(args.archived)
    scroll_offset = 0
    col_offset = 0

    # Build cycle list for Tab / [ / ]: all discovered boards (+ None for All Boards if >1).
    targets: list[Optional[BoardMeta]] = []
    if args.db is not None and initial_target is not None:
        targets = [initial_target]
    else:
        targets = list(boards)
        if initial_target is not None and all(
            t is not None and t.slug != initial_target.slug for t in targets
        ):
            targets.insert(0, initial_target)
        if len(boards) > 1:
            targets.append(None)  # None represents merged All Boards view.
        if not targets:
            targets = [initial_target]

    if initial_target is None:
        target_idx = len(targets) - 1
    else:
        target_idx = 0
        for idx, t in enumerate(targets):
            if t is not None and t.slug == initial_target.slug:
                target_idx = idx
                break

    stop_requested = False
    resized = False

    def _on_stop(_signum: int, _frame: object) -> None:
        nonlocal stop_requested
        stop_requested = True

    def _on_winch(_signum: int, _frame: object) -> None:
        nonlocal resized
        resized = True

    prev_sigint = signal.signal(signal.SIGINT, _on_stop)
    prev_sigterm = signal.signal(signal.SIGTERM, _on_stop)
    prev_sigwinch = signal.signal(signal.SIGWINCH, _on_winch)

    stdin_fd = sys.stdin.fileno() if sys.stdin.isatty() else -1
    old_termios = None
    if stdin_fd >= 0:
        old_termios = termios.tcgetattr(stdin_fd)

    snapshot: Optional[BoardSnapshot] = None
    next_poll = 0.0
    dirty = True

    try:
        if stdin_fd >= 0:
            tty.setcbreak(stdin_fd)
        sys.stdout.write(_ALT_SCREEN_ENTER)
        sys.stdout.flush()

        while not stop_requested:
            now_mono = time.monotonic()
            if now_mono >= next_poll:
                # Re-discover boards lightly when switching or polling multi-board.
                current_target = targets[target_idx]
                if current_target is None and args.db is None:
                    boards = discover_boards(
                        args.boards_dir,
                        include_archived=args.include_archived_boards,
                    )
                snapshot = _load_target_snapshot(current_target, boards, previous=snapshot)
                next_poll = now_mono + interval
                dirty = True

            if resized:
                resized = False
                dirty = True

            if dirty and snapshot is not None:
                term_size = shutil.get_terminal_size((120, 40))
                width = args.width if args.width is not None else term_size.columns
                height = max(10, term_size.lines)

                # Clamp horizontal col_offset and vertical scroll_offset cleanly.
                cols = select_columns(
                    snapshot.tasks,
                    mode=column_mode,
                    explicit_columns=explicit_columns,
                    include_archived=include_archived,
                )
                vis_n, _ = compute_column_layout(
                    len(cols), width, min_col_width=18, max_col_width=44, gap=1
                )
                max_col_off = max(0, len(cols) - vis_n)
                col_offset = min(max(0, col_offset), max_col_off)

                max_cards_in_any = 0
                counts = snapshot.status_counts()
                for c in cols:
                    max_cards_in_any = max(max_cards_in_any, counts.get(c, 0))
                scroll_offset = min(max(0, scroll_offset), max(0, max_cards_in_any - 1))

                mode_label = "custom" if explicit_columns else column_mode
                arch_label = "on" if include_archived else "off"
                board_hint = " · Tab board" if len(targets) > 1 else ""
                footer = (
                    f"q quit · r refresh · j/k scroll · h/l cols{board_hint} · "
                    f"a arch:{arch_label} · e cols:{mode_label}"
                )
                opts = RenderOptions(
                    width=width,
                    height=height,
                    color=color,
                    ascii_only=args.ascii,
                    column_mode=column_mode,
                    explicit_columns=explicit_columns,
                    include_archived=include_archived,
                    scroll_offset=scroll_offset,
                    col_offset=col_offset,
                    live_footer=footer,
                    interval_label=f"{interval:g}s",
                )
                _paint_frame(render_board(snapshot, opts))
                dirty = False

            wait = max(0.02, min(0.25, next_poll - time.monotonic()))
            if stdin_fd >= 0:
                try:
                    ready, _, _ = select.select([stdin_fd], [], [], wait)
                except InterruptedError:
                    continue
                if ready:
                    key = _read_key(stdin_fd)
                    if key in ("q", "Q", "\x03"):
                        break
                    elif key in ("r", "R"):
                        next_poll = 0.0
                    elif key in ("j", "\x1b[B"):
                        scroll_offset += 1
                        dirty = True
                    elif key in ("k", "\x1b[A"):
                        scroll_offset = max(0, scroll_offset - 1)
                        dirty = True
                    elif key in ("g", "\x1b[H", "\x1bOH"):
                        scroll_offset = 0
                        dirty = True
                    elif key in ("l", "\x1b[C"):
                        col_offset += 1
                        dirty = True
                    elif key in ("h", "\x1b[D"):
                        col_offset = max(0, col_offset - 1)
                        dirty = True
                    elif key in ("\t", "]") and len(targets) > 1:
                        target_idx = (target_idx + 1) % len(targets)
                        scroll_offset = 0
                        col_offset = 0
                        snapshot = None
                        next_poll = 0.0
                    elif key in ("\x1b[Z", "[") and len(targets) > 1:
                        target_idx = (target_idx - 1) % len(targets)
                        scroll_offset = 0
                        col_offset = 0
                        snapshot = None
                        next_poll = 0.0
                    elif key == "a":
                        include_archived = not include_archived
                        dirty = True
                    elif key == "e" and not explicit_columns:
                        idx = (_COLUMN_MODES.index(column_mode) + 1) % len(_COLUMN_MODES)
                        column_mode = _COLUMN_MODES[idx]
                        col_offset = 0
                        dirty = True
            else:
                time.sleep(wait)
    finally:
        sys.stdout.write(_ALT_SCREEN_EXIT)
        sys.stdout.flush()
        if old_termios is not None and stdin_fd >= 0:
            termios.tcsetattr(stdin_fd, termios.TCSADRAIN, old_termios)
        signal.signal(signal.SIGINT, prev_sigint)
        signal.signal(signal.SIGTERM, prev_sigterm)
        signal.signal(signal.SIGWINCH, prev_sigwinch)

    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    is_tty = sys.stdout.isatty()
    color_mode = "never" if args.no_color else args.color
    color = _resolve_color(color_mode, is_tty=is_tty)

    if args.list:
        boards = discover_boards(
            args.boards_dir,
            include_archived=args.include_archived_boards,
            include_default_root_db=False,
        )
        summaries = [load_board_summary(b) for b in boards]
        if args.json:
            print(json.dumps(summaries, indent=2, ensure_ascii=args.ascii))
        else:
            print(render_board_list(summaries, color=color, ascii_only=args.ascii))
        return 0

    board_arg = args.board_flag if args.board_flag is not None else args.board
    explicit_columns = _parse_columns_arg(args.columns)
    boards = discover_boards(
        args.boards_dir,
        include_archived=args.include_archived_boards,
    )

    if args.all_boards:
        target: Optional[BoardMeta] = None
    else:
        target = resolve_board(
            board_arg,
            db_path=args.db,
            boards_dir=args.boards_dir,
            include_archived=args.include_archived_boards,
        )

    if args.json:
        snap = _load_target_snapshot(target, boards, previous=None)
        print(json.dumps(snap.to_dict(), indent=2, ensure_ascii=args.ascii))
        return 1 if snap.read_mode in ("missing", "error") else 0

    use_once = bool(args.once) or (not args.watch and not is_tty)
    if use_once:
        snap = _load_target_snapshot(target, boards, previous=None)
        term_w = args.width if args.width is not None else shutil.get_terminal_size((120, 40)).columns
        opts = RenderOptions(
            width=term_w,
            height=None,
            color=color,
            ascii_only=args.ascii,
            column_mode=_column_mode_from_args(args),
            explicit_columns=explicit_columns,
            include_archived=bool(args.archived),
            limit_terminal=max(0, int(args.limit)),
            max_cards=max(0, int(args.max_cards)),
        )
        print(render_board(snap, opts))
        return 1 if snap.read_mode in ("missing", "error") else 0

    return _run_live(
        args,
        initial_target=target,
        boards=boards,
        color=color,
        explicit_columns=explicit_columns,
    )


if __name__ == "__main__":
    raise SystemExit(main())
