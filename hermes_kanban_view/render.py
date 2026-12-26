"""Pure stdlib ANSI/ASCII side-by-side terminal renderer for Hermes Kanban boards."""

from __future__ import annotations

import re
import time
import unicodedata
from dataclasses import dataclass
from typing import Iterable, Optional

from .db import (
    ARCHIVED_STATUS,
    CORE_COLUMN_KEYS,
    TERMINAL_STATUSES,
    WORKFLOW_COLUMNS,
    BoardSnapshot,
    TaskCard,
    column_spec_for,
)

_ANSI_RE = re.compile(r"\x1b\[[0-9;?]*[A-Za-z]|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_CTRL_RE = re.compile(r"[\x00-\x1f\x7f-\x9f]+")

# ANSI SGR sequences (portable standard 16-color codes that work on dark and light terminals).
RESET = "\x1b[0m"
BOLD = "\x1b[1m"
DIM = "\x1b[2m"

FG_RED = "\x1b[31m"
FG_GREEN = "\x1b[32m"
FG_YELLOW = "\x1b[33m"
FG_BLUE = "\x1b[34m"
FG_MAGENTA = "\x1b[35m"
FG_CYAN = "\x1b[36m"
FG_WHITE = "\x1b[37m"
FG_BRIGHT_BLACK = "\x1b[90m"
FG_BRIGHT_RED = "\x1b[91m"
FG_BRIGHT_GREEN = "\x1b[92m"
FG_BRIGHT_YELLOW = "\x1b[93m"
FG_BRIGHT_BLUE = "\x1b[94m"
FG_BRIGHT_MAGENTA = "\x1b[95m"
FG_BRIGHT_CYAN = "\x1b[96m"
FG_BRIGHT_WHITE = "\x1b[97m"

STATUS_STYLES: dict[str, str] = {
    "triage": FG_MAGENTA,
    "todo": FG_CYAN,
    "scheduled": FG_BLUE,
    "ready": FG_BRIGHT_CYAN,
    "running": BOLD + FG_BRIGHT_GREEN,
    "blocked": BOLD + FG_BRIGHT_RED,
    "review": FG_YELLOW,
    "done": FG_GREEN,
    ARCHIVED_STATUS: FG_BRIGHT_BLACK,
}

STATUS_BORDER_STYLES: dict[str, str] = {
    "triage": FG_MAGENTA,
    "todo": FG_BRIGHT_BLACK,
    "scheduled": FG_BLUE,
    "ready": FG_CYAN,
    "running": FG_GREEN,
    "blocked": FG_RED,
    "review": FG_YELLOW,
    "done": FG_BRIGHT_BLACK,
    ARCHIVED_STATUS: FG_BRIGHT_BLACK,
}


@dataclass(frozen=True)
class BoxChars:
    tl: str
    tr: str
    bl: str
    br: str
    h: str
    v: str
    ml: str
    mr: str
    ellipsis: str
    dot: str
    heart: str
    chain: str
    fail: str
    goal: str
    retry: str
    clock: str
    up: str
    left: str
    right: str


UNICODE_BOX = BoxChars(
    tl="╭",
    tr="╮",
    bl="╰",
    br="╯",
    h="─",
    v="│",
    ml="├",
    mr="┤",
    ellipsis="…",
    dot="·",
    heart="♥",
    chain="⛓",
    fail="✗",
    goal="★",
    retry="↺",
    clock="◷",
    up="↑",
    left="◀",
    right="▶",
)

ASCII_BOX = BoxChars(
    tl="+",
    tr="+",
    bl="+",
    br="+",
    h="-",
    v="|",
    ml="+",
    mr="+",
    ellipsis="...",
    dot="|",
    heart="hb:",
    chain="dep:",
    fail="x",
    goal="*",
    retry="r",
    clock="@",
    up="^",
    left="<",
    right=">",
)


@dataclass(frozen=True)
class RenderOptions:
    """Formatting and layout knobs shared by ``--once`` and live mode."""

    width: int = 120
    height: Optional[int] = None  # None = natural height (--once); int = fixed viewport (live)
    color: bool = True
    ascii_only: bool = False
    column_mode: str = "core"  # core | all | non-empty
    explicit_columns: Optional[tuple[str, ...]] = None
    include_archived: bool = False
    limit_terminal: int = 10  # max cards in done/archived in --once mode (0 = unlimited)
    max_cards: int = 0  # max cards in any column in --once mode (0 = unlimited)
    scroll_offset: int = 0  # card offset in live mode
    col_offset: int = 0  # horizontal column pan offset in live mode
    max_col_width: int = 44
    min_col_width: int = 16
    now: Optional[float] = None
    live_footer: Optional[str] = None
    interval_label: Optional[str] = None


def sanitize_text(text: str) -> str:
    """Strip escape sequences and control characters so DB content cannot corrupt terminal UI."""
    if not text:
        return ""
    cleaned = _ANSI_RE.sub("", text)
    cleaned = _CTRL_RE.sub(" ", cleaned)
    return " ".join(cleaned.split())


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def char_width(ch: str) -> int:
    """Return monospace display cell width for a single Unicode code point."""
    if not ch:
        return 0
    cat = unicodedata.category(ch)
    if cat in ("Mn", "Me", "Cf", "Cc", "Cs"):
        return 0
    if unicodedata.east_asian_width(ch) in ("W", "F"):
        return 2
    return 1


def display_width(text: str) -> int:
    """Compute visible terminal cell width, ignoring ANSI SGR escape sequences."""
    plain = strip_ansi(text)
    return sum(char_width(ch) for ch in plain)


def truncate_display(text: str, max_width: int, ellipsis: str = "…") -> str:
    """Truncate plain text to at most ``max_width`` terminal cells."""
    if max_width <= 0:
        return ""
    if display_width(text) <= max_width:
        return text
    ell_w = display_width(ellipsis)
    if max_width <= ell_w:
        # Take as many characters as fit without ellipsis.
        out: list[str] = []
        w = 0
        for ch in text:
            cw = char_width(ch)
            if w + cw > max_width:
                break
            out.append(ch)
            w += cw
        return "".join(out)
    target = max_width - ell_w
    out = []
    w = 0
    for ch in text:
        cw = char_width(ch)
        if w + cw > target:
            break
        out.append(ch)
        w += cw
    return "".join(out).rstrip() + ellipsis


def pad_display(text: str, width: int, *, align: str = "left", ellipsis: str = "…") -> str:
    """Pad (or truncate if plain) text to exact visible ``width``."""
    vis = display_width(text)
    if vis > width:
        if "\x1b" not in text:
            text = truncate_display(text, width, ellipsis=ellipsis)
            vis = display_width(text)
        else:
            # Truncate ANSI-styled text safely by stripping style only on overflow.
            text = truncate_display(strip_ansi(text), width, ellipsis=ellipsis)
            vis = display_width(text)
    pad = max(0, width - vis)
    if align == "right":
        return (" " * pad) + text
    if align == "center":
        left = pad // 2
        return (" " * left) + text + (" " * (pad - left))
    return text + (" " * pad)


def wrap_display(text: str, width: int, max_lines: int = 2, ellipsis: str = "…") -> list[str]:
    """Word-wrap plain text cleanly into at most ``max_lines`` lines of cell width <= ``width``."""
    clean = sanitize_text(text)
    if not clean or width <= 0 or max_lines <= 0:
        return [""]

    words = clean.split(" ")
    lines: list[str] = []
    cur = ""
    cur_w = 0
    idx = 0

    while idx < len(words):
        word = words[idx]
        word_w = display_width(word)

        if not cur:
            if word_w <= width:
                cur = word
                cur_w = word_w
                idx += 1
            else:
                # Hard-split an overlong token across lines.
                if len(lines) + 1 >= max_lines:
                    cur = truncate_display(word, width, ellipsis=ellipsis)
                    cur_w = display_width(cur)
                    idx = len(words)
                    break
                piece: list[str] = []
                pw = 0
                split_at = 0
                for ci, ch in enumerate(word):
                    cw = char_width(ch)
                    if pw + cw > width and piece:
                        break
                    piece.append(ch)
                    pw += cw
                    split_at = ci + 1
                lines.append("".join(piece))
                words[idx] = word[split_at:]
                if not words[idx]:
                    idx += 1
        elif cur_w + 1 + word_w <= width:
            cur = f"{cur} {word}"
            cur_w += 1 + word_w
            idx += 1
        else:
            if len(lines) + 1 >= max_lines:
                remaining = " ".join(words[idx:])
                cur = truncate_display(f"{cur} {remaining}", width, ellipsis=ellipsis)
                idx = len(words)
                break
            lines.append(cur)
            cur = ""
            cur_w = 0

    if cur:
        lines.append(cur)
    return lines[:max_lines] if lines else [""]


def _style(text: str, code: str, enabled: bool) -> str:
    if not enabled or not code or not text:
        return text
    return f"{code}{text}{RESET}"


def format_duration(seconds: float) -> str:
    sec = max(0, int(seconds))
    if sec < 60:
        return f"{sec}s"
    mins, rem_s = divmod(sec, 60)
    if mins < 60:
        return f"{mins}m{rem_s:02d}s" if mins < 10 else f"{mins}m"
    hrs, rem_m = divmod(mins, 60)
    if hrs < 24:
        return f"{hrs}h{rem_m:02d}m" if hrs < 10 and rem_m else f"{hrs}h"
    days, rem_h = divmod(hrs, 24)
    return f"{days}d{rem_h}h" if days < 7 and rem_h else f"{days}d"


def format_age(ts: Optional[int], now: float) -> str:
    if not ts:
        return ""
    delta = now - ts
    if delta < 0:
        return "now"
    if delta < 60:
        return f"{int(delta)}s"
    mins = int(delta // 60)
    if mins < 60:
        return f"{mins}m"
    hrs = mins // 60
    if hrs < 24:
        return f"{hrs}h"
    days = hrs // 24
    if days < 14:
        return f"{days}d"
    return f"{days // 7}w"


def format_countdown(ts: Optional[int], now: float) -> str:
    if not ts:
        return "parked"
    delta = ts - now
    if delta <= 0:
        return "due"
    return f"in {format_duration(delta)}"


def select_columns(
    tasks: Iterable[TaskCard],
    *,
    mode: str = "core",
    explicit_columns: Optional[tuple[str, ...]] = None,
    include_archived: bool = False,
) -> list[str]:
    """Choose status columns to render in canonical Hermes workflow order."""
    counts: dict[str, int] = {}
    for t in tasks:
        counts[t.status] = counts.get(t.status, 0) + 1

    if explicit_columns:
        cols: list[str] = []
        for raw in explicit_columns:
            key = raw.strip()
            if key and key not in cols:
                cols.append(key)
        if include_archived and ARCHIVED_STATUS not in cols:
            cols.append(ARCHIVED_STATUS)
        return cols or list(CORE_COLUMN_KEYS)

    canonical = [c.key for c in WORKFLOW_COLUMNS]
    known = set(canonical) | {ARCHIVED_STATUS}
    custom = sorted(st for st in counts if st not in known and counts[st] > 0)
    ordered = canonical + custom + ([ARCHIVED_STATUS] if include_archived else [])

    if mode == "all":
        return ordered

    if mode == "non-empty":
        non_empty = [c for c in ordered if counts.get(c, 0) > 0]
        return non_empty if non_empty else list(CORE_COLUMN_KEYS)

    # Default "core": always keep core Kanban workflow lanes, plus any non-empty
    # auxiliary/custom lanes in their exact canonical workflow slot.
    core_set = set(CORE_COLUMN_KEYS)
    selected = [
        c
        for c in ordered
        if c in core_set
        or counts.get(c, 0) > 0
        or (include_archived and c == ARCHIVED_STATUS)
    ]
    return selected if selected else list(CORE_COLUMN_KEYS)


def sort_column_tasks(status: str, tasks: list[TaskCard]) -> list[TaskCard]:
    """Order cards sensibly for their column role."""
    if status in TERMINAL_STATUSES:
        return sorted(
            tasks,
            key=lambda t: (-(t.completed_at or t.created_at or 0), -t.priority, t.id),
        )
    if status == "running":
        return sorted(
            tasks,
            key=lambda t: (-(t.started_at or 0), -t.priority, t.id),
        )
    if status == "scheduled":
        return sorted(
            tasks,
            key=lambda t: (t.scheduled_until or 10**12, -t.priority, t.created_at or 0, t.id),
        )
    return sorted(
        tasks,
        key=lambda t: (-t.priority, t.created_at or 0, t.id),
    )


def _priority_badge(priority: int, color: bool) -> str:
    if priority <= 0:
        return ""
    label = f"P{priority}"
    if priority >= 90:
        return _style(label, BOLD + FG_BRIGHT_RED, color)
    if priority >= 70:
        return _style(label, FG_YELLOW, color)
    return _style(label, FG_CYAN, color)


def _render_card_lines(
    card: TaskCard,
    inner_w: int,
    *,
    box: BoxChars,
    color: bool,
    now: float,
    show_board: bool,
) -> list[str]:
    """Render a single card as a compact 2..4 line slice of exact visible width ``inner_w``."""
    lines: list[str] = []
    is_terminal = card.status in TERMINAL_STATUSES

    # Line 1: ID (+ optional [board]) on left, priority badge on right.
    prio_str = _priority_badge(card.priority, color)
    prio_w = display_width(prio_str)
    left_budget = inner_w - (prio_w + 1 if prio_w else 0)

    id_plain = sanitize_text(card.id)
    if show_board and card.board_slug:
        btag = f"[{sanitize_text(card.board_slug)}]"
        combined = f"{id_plain} {btag}"
        if display_width(combined) <= left_budget:
            left_styled = _style(id_plain, DIM + FG_CYAN if not is_terminal else DIM, color) + " " + _style(btag, FG_BLUE, color)
        else:
            short = truncate_display(combined, max(1, left_budget), ellipsis=box.ellipsis)
            left_styled = _style(short, DIM + FG_CYAN if not is_terminal else DIM, color)
    else:
        short_id = truncate_display(id_plain, max(1, left_budget), ellipsis=box.ellipsis)
        left_styled = _style(short_id, DIM + FG_CYAN if not is_terminal else DIM, color)

    if prio_w:
        gap = max(1, inner_w - display_width(left_styled) - prio_w)
        line1 = left_styled + (" " * gap) + prio_str
    else:
        line1 = pad_display(left_styled, inner_w, ellipsis=box.ellipsis)
    lines.append(pad_display(line1, inner_w, ellipsis=box.ellipsis))

    # Lines 2..3: wrapped title.
    max_title_lines = 2 if inner_w >= 20 else 3
    title_lines = wrap_display(card.title or "(untitled)", inner_w, max_lines=max_title_lines, ellipsis=box.ellipsis)
    title_style = DIM if is_terminal else (BOLD + FG_BRIGHT_WHITE if card.status in ("running", "blocked") else FG_WHITE)
    for tl in title_lines:
        lines.append(pad_display(_style(tl, title_style, color), inner_w, ellipsis=box.ellipsis))

    # Line 4: compact metadata tokens fitted cleanly into inner_w.
    tokens: list[tuple[str, str]] = []  # (plain, ansi_code)

    if card.status == "running":
        if card.started_at:
            tokens.append((format_duration(now - card.started_at), FG_BRIGHT_GREEN))
        if card.last_heartbeat_at:
            hb_age = max(0.0, now - card.last_heartbeat_at)
            hb_style = FG_RED if hb_age > 300 else (FG_YELLOW if hb_age > 90 else FG_GREEN)
            tokens.append((f"{box.heart}{format_duration(hb_age)}", hb_style))
        if card.assignee:
            tokens.append((f"@{sanitize_text(card.assignee)}", FG_CYAN))
        if card.worker_pid:
            tokens.append((f"pid:{card.worker_pid}", DIM))
    elif card.status == "blocked":
        if card.block_kind:
            tokens.append((f"[{sanitize_text(card.block_kind)}]", FG_BRIGHT_RED))
        if card.consecutive_failures > 0:
            tokens.append((f"{box.fail}{card.consecutive_failures}", FG_RED))
        if card.assignee:
            tokens.append((f"@{sanitize_text(card.assignee)}", FG_CYAN))
    elif card.status == "scheduled":
        tokens.append((f"{box.clock}{format_countdown(card.scheduled_until, now)}", FG_BLUE))
        if card.assignee:
            tokens.append((f"@{sanitize_text(card.assignee)}", FG_CYAN))
    elif card.status == "done":
        if card.assignee:
            tokens.append((f"@{sanitize_text(card.assignee)}", DIM))
        if card.started_at and card.completed_at and card.completed_at >= card.started_at:
            tokens.append((format_duration(card.completed_at - card.started_at), DIM))
        if card.completed_at:
            tokens.append((f"{format_age(card.completed_at, now)} ago", DIM))
        elif card.created_at:
            tokens.append((f"{format_age(card.created_at, now)} ago", DIM))
    elif card.status == ARCHIVED_STATUS:
        if card.assignee:
            tokens.append((f"@{sanitize_text(card.assignee)}", DIM))
        if card.created_at:
            tokens.append((f"{format_age(card.created_at, now)} ago", DIM))
    else:
        if card.assignee:
            tokens.append((f"@{sanitize_text(card.assignee)}", FG_CYAN))
        if card.created_at:
            tokens.append((format_age(card.created_at, now), DIM))

    if card.open_parents > 0 and not is_terminal:
        tokens.append((f"{box.chain}{card.open_parents}", FG_YELLOW))
    if card.consecutive_failures > 0 and card.status not in ("blocked", "done", ARCHIVED_STATUS):
        tokens.append((f"{box.fail}{card.consecutive_failures}", FG_RED))
    if card.goal_mode and not is_terminal:
        tokens.append((f"{box.goal}goal", FG_MAGENTA))
    if card.run_count > 1 and not is_terminal:
        tokens.append((f"{box.retry}{card.run_count}", DIM))
    if card.model_override:
        short_model = sanitize_text(card.model_override)
        if "/" in short_model:
            short_model = short_model.rsplit("/", 1)[-1]
        tokens.append((short_model, DIM))

    if tokens:
        sep_plain = f" {box.dot} "
        sep_styled = _style(sep_plain, DIM, color)
        sep_w = display_width(sep_plain)
        parts: list[str] = []
        used_w = 0
        for idx, (tok_plain, tok_code) in enumerate(tokens):
            tw = display_width(tok_plain)
            needed = tw if idx == 0 else sep_w + tw
            if idx == 0 and tw > inner_w:
                clipped = truncate_display(tok_plain, inner_w, ellipsis=box.ellipsis)
                parts.append(_style(clipped, tok_code, color))
                used_w = display_width(clipped)
                break
            if used_w + needed > inner_w:
                break
            if idx > 0:
                parts.append(sep_styled)
                used_w += sep_w
            parts.append(_style(tok_plain, tok_code, color))
            used_w += tw
        if parts:
            lines.append(pad_display("".join(parts), inner_w, ellipsis=box.ellipsis))

    # Optional failure excerpt on blocked / retrying active cards.
    if card.last_failure_error and card.status in ("blocked", "triage", "todo", "ready", "running"):
        err_line = truncate_display(
            f"! {sanitize_text(card.last_failure_error)}",
            inner_w,
            ellipsis=box.ellipsis,
        )
        lines.append(pad_display(_style(err_line, FG_RED, color), inner_w, ellipsis=box.ellipsis))

    return lines


def _render_column(
    status: str,
    cards: list[TaskCard],
    col_w: int,
    *,
    box: BoxChars,
    color: bool,
    now: float,
    show_board: bool,
    scroll_offset: int,
    max_cards: int,
    fixed_height: Optional[int],
) -> list[str]:
    """Render one status column as a list of lines, each of exact visible width ``col_w``."""
    spec = column_spec_for(status)
    inner_w = max(4, col_w - 4)  # "│ " + inner + " │"
    bar_w = max(2, col_w - 2)  # between corners
    border_style = STATUS_BORDER_STYLES.get(status, FG_BRIGHT_BLACK)
    header_style = STATUS_STYLES.get(status, BOLD + FG_WHITE)

    icon = spec.ascii_icon if box is ASCII_BOX else spec.icon
    title_plain = f" {icon} {spec.label} ({len(cards)}) "
    max_hdr_w = max(1, bar_w - 2)
    if display_width(title_plain) > max_hdr_w:
        title_plain = truncate_display(f" {icon} {spec.label} ({len(cards)})", max_hdr_w, ellipsis=box.ellipsis) + " "
    title_w = display_width(title_plain)
    right_fill = max(0, bar_w - 1 - title_w)

    top = (
        _style(box.tl + box.h, border_style, color)
        + _style(title_plain, header_style, color)
        + _style((box.h * right_fill) + box.tr, border_style, color)
    )
    divider = _style(box.ml + (box.h * bar_w) + box.mr, border_style, color)
    bottom = _style(box.bl + (box.h * bar_w) + box.br, border_style, color)

    def frame(content: str) -> str:
        padded = pad_display(content, inner_w, ellipsis=box.ellipsis)
        return (
            _style(box.v, border_style, color)
            + " "
            + padded
            + " "
            + _style(box.v, border_style, color)
        )

    out: list[str] = [top]

    if not cards:
        out.append(frame(_style("(empty)", DIM, color)))
        if fixed_height is not None:
            while len(out) + 1 < fixed_height:
                out.append(frame(""))
        out.append(bottom)
        return out

    start_idx = min(max(0, scroll_offset), max(0, len(cards) - 1)) if fixed_height is not None else 0
    slice_cards = cards[start_idx:]
    if fixed_height is None and max_cards > 0:
        slice_cards = slice_cards[:max_cards]

    # Fixed viewport height mode (live TUI): fit as many full cards as possible, reserving
    # lines for top/bottom scroll indicators when cards are hidden.
    if fixed_height is not None:
        body_budget = max(1, fixed_height - 2)  # minus top & bottom border
        body_lines: list[str] = []

        if start_idx > 0 and body_budget >= 2:
            above_msg = f"{box.up} +{start_idx} above"
            body_lines.append(frame(_style(above_msg, DIM, color)))

        rendered_count = 0
        for idx, card in enumerate(slice_cards):
            clines = _render_card_lines(
                card, inner_w, box=box, color=color, now=now, show_board=show_board
            )
            remaining_after = len(cards) - (start_idx + idx + 1)
            need_more_row = 1 if remaining_after > 0 else 0
            need_div = 1 if rendered_count > 0 else 0
            needed = need_div + len(clines) + need_more_row

            if len(body_lines) + needed > body_budget:
                # If this is the very first card and viewport is tiny, fit clipped lines.
                if rendered_count == 0 and body_budget > len(body_lines):
                    avail = max(1, body_budget - len(body_lines) - (1 if len(cards) > start_idx + 1 else 0))
                    for cl in clines[:avail]:
                        body_lines.append(frame(cl))
                    rendered_count += 1
                break

            if need_div:
                body_lines.append(divider)
            for cl in clines:
                body_lines.append(frame(cl))
            rendered_count += 1

        hidden_below = len(cards) - (start_idx + rendered_count)
        if hidden_below > 0 and len(body_lines) < body_budget:
            more_msg = f"{box.ellipsis} +{hidden_below} more"
            body_lines.append(frame(_style(more_msg, DIM, color)))

        while len(body_lines) < body_budget:
            body_lines.append(frame(""))

        out.extend(body_lines[:body_budget])
        out.append(bottom)
        return out

    # Natural height mode (--once snapshot).
    for idx, card in enumerate(slice_cards):
        if idx > 0:
            out.append(divider)
        for cl in _render_card_lines(
            card, inner_w, box=box, color=color, now=now, show_board=show_board
        ):
            out.append(frame(cl))

    hidden = len(cards) - len(slice_cards)
    if hidden > 0:
        out.append(divider)
        more_msg = f"{box.ellipsis} +{hidden} more"
        out.append(frame(_style(more_msg, DIM, color)))

    out.append(bottom)
    return out


def _render_header(
    snapshot: BoardSnapshot,
    *,
    width: int,
    box: BoxChars,
    color: bool,
    now: float,
    interval_label: Optional[str],
    pan_hint: Optional[str],
) -> list[str]:
    """Render compact 1-2 line board header."""
    lines: list[str] = []

    ro_tag = {
        "ro": ("[RO]", FG_GREEN),
        "immutable": ("[RO:IMM]", FG_YELLOW),
        "busy": ("[BUSY]", BOLD + FG_YELLOW),
        "missing": ("[MISSING]", BOLD + FG_RED),
        "error": ("[ERR]", BOLD + FG_RED),
    }.get(snapshot.read_mode, ("[RO]", FG_GREEN))

    title_str = sanitize_text(snapshot.title or snapshot.slug)
    slug_part = (
        f" ({sanitize_text(snapshot.slug)})"
        if not snapshot.is_multi_board and snapshot.slug and snapshot.slug != title_str
        else ""
    )

    left_plain = f"Hermes Kanban {box.dot} {title_str}{slug_part} {ro_tag[0]}"
    left_styled = (
        _style("Hermes Kanban", BOLD + FG_CYAN, color)
        + _style(f" {box.dot} ", DIM, color)
        + _style(title_str, BOLD + FG_BRIGHT_WHITE, color)
        + _style(slug_part, DIM, color)
        + " "
        + _style(ro_tag[0], ro_tag[1], color)
    )

    ts_str = time.strftime("%H:%M:%S", time.localtime(snapshot.fetched_at or now))
    right_bits: list[str] = []
    if pan_hint:
        right_bits.append(pan_hint)
    right_bits.append(f"{len(snapshot.tasks)} tasks")
    if interval_label:
        right_bits.append(interval_label)
    right_bits.append(ts_str)
    right_plain = f" {box.dot} ".join(right_bits)
    right_styled = _style(right_plain, DIM, color)

    lw = display_width(left_plain)
    rw = display_width(right_plain)
    if lw + 2 + rw <= width:
        line1 = left_styled + (" " * (width - lw - rw)) + right_styled
    elif lw <= width:
        line1 = pad_display(left_styled, width, ellipsis=box.ellipsis)
    else:
        line1 = _style(truncate_display(left_plain, width, ellipsis=box.ellipsis), BOLD, color)
    lines.append(line1)

    # Line 2: status summary strip (+ error notice if present).
    counts = snapshot.status_counts()
    summary_parts: list[str] = []
    ordered_keys = [c.key for c in WORKFLOW_COLUMNS] + sorted(
        k for k in counts if k not in {c.key for c in WORKFLOW_COLUMNS} and k != ARCHIVED_STATUS
    )
    if counts.get(ARCHIVED_STATUS, 0) > 0:
        ordered_keys.append(ARCHIVED_STATUS)

    for key in ordered_keys:
        n = counts.get(key, 0)
        if n <= 0:
            continue
        spec = column_spec_for(key)
        icon = spec.ascii_icon if box is ASCII_BOX else spec.icon
        st = STATUS_STYLES.get(key, FG_WHITE)
        summary_parts.append(_style(f"{icon} {n} {key}", st, color))

    sep = _style(f"  {box.dot}  ", DIM, color)
    if summary_parts:
        summary_line = sep.join(summary_parts)
    else:
        summary_line = _style("No tasks on this board.", DIM, color)

    if snapshot.error:
        err_text = _style(f"  [{sanitize_text(snapshot.error)}]", FG_RED, color)
        summary_line = summary_line + err_text

    lines.append(pad_display(summary_line, width, ellipsis=box.ellipsis))
    return lines


def _join_columns_horizontal(col_blocks: list[list[str]], col_widths: list[int], gap: int = 1) -> list[str]:
    """Join rendered column blocks side-by-side."""
    if not col_blocks:
        return []
    max_h = max(len(b) for b in col_blocks)
    spacer = " " * gap
    rows: list[str] = []
    for row_idx in range(max_h):
        parts: list[str] = []
        for col_idx, block in enumerate(col_blocks):
            if row_idx < len(block):
                parts.append(block[row_idx])
            else:
                parts.append(" " * col_widths[col_idx])
        rows.append(spacer.join(parts))
    return rows


def compute_column_layout(
    num_cols: int,
    width: int,
    *,
    min_col_width: int,
    max_col_width: int,
    gap: int = 1,
) -> tuple[int, int]:
    """Return ``(visible_cols, col_width)`` fitting inside ``width``."""
    if num_cols <= 0:
        return 0, 0
    usable_w = max(20, width)
    max_fit = max(1, (usable_w + gap) // (min_col_width + gap))
    visible = min(num_cols, max_fit)
    raw_w = (usable_w - gap * (visible - 1)) // visible
    col_w = max(12, min(max_col_width, raw_w))
    return visible, col_w


def render_board(snapshot: BoardSnapshot, options: Optional[RenderOptions] = None) -> str:
    """Render a BoardSnapshot into side-by-side status columns."""
    opts = options or RenderOptions()
    box = ASCII_BOX if opts.ascii_only else UNICODE_BOX
    now = opts.now if opts.now is not None else time.time()
    width = max(40, opts.width)
    gap = 1

    columns = select_columns(
        snapshot.tasks,
        mode=opts.column_mode,
        explicit_columns=opts.explicit_columns,
        include_archived=opts.include_archived,
    )

    by_status: dict[str, list[TaskCard]] = {c: [] for c in columns}
    for t in snapshot.tasks:
        if t.status in by_status:
            by_status[t.status].append(t)
    for st in columns:
        by_status[st] = sort_column_tasks(st, by_status[st])

    # Determine visible column window (live mode pans horizontally; --once stacks strips if ultra-narrow).
    if opts.height is not None:
        visible_n, col_w = compute_column_layout(
            len(columns),
            width,
            min_col_width=max(opts.min_col_width, 18),
            max_col_width=opts.max_col_width,
            gap=gap,
        )
        max_offset = max(0, len(columns) - visible_n)
        col_offset = min(max(0, opts.col_offset), max_offset)
        visible_cols = columns[col_offset : col_offset + visible_n]
        hidden_left = col_offset
        hidden_right = len(columns) - (col_offset + len(visible_cols))
        pan_bits: list[str] = []
        if hidden_left > 0:
            pan_bits.append(f"{box.left}{hidden_left}")
        if hidden_right > 0:
            pan_bits.append(f"{hidden_right}{box.right}")
        pan_hint = " ".join(pan_bits) if pan_bits else None

        header = _render_header(
            snapshot,
            width=width,
            box=box,
            color=opts.color,
            now=now,
            interval_label=opts.interval_label,
            pan_hint=pan_hint,
        )
        footer_lines = (
            [pad_display(_style(opts.live_footer, DIM, opts.color), width, ellipsis=box.ellipsis)]
            if opts.live_footer
            else []
        )
        # Reserve 1 blank separator line below header.
        col_height = max(4, opts.height - len(header) - 1 - len(footer_lines))
        blocks = [
            _render_column(
                st,
                by_status[st],
                col_w,
                box=box,
                color=opts.color,
                now=now,
                show_board=snapshot.is_multi_board,
                scroll_offset=opts.scroll_offset,
                max_cards=0,
                fixed_height=col_height,
            )
            for st in visible_cols
        ]
        grid = _join_columns_horizontal(blocks, [col_w] * len(blocks), gap=gap)
        all_lines = header + [""] + grid + footer_lines
        return "\n".join(all_lines[: opts.height])

    # Snapshot mode (--once): render all columns cleanly without losing any; wrap into
    # stacked side-by-side strips only if terminal is too narrow for all columns at once.
    header = _render_header(
        snapshot,
        width=width,
        box=box,
        color=opts.color,
        now=now,
        interval_label=opts.interval_label,
        pan_hint=None,
    )
    visible_n, col_w = compute_column_layout(
        len(columns),
        width,
        min_col_width=opts.min_col_width,
        max_col_width=opts.max_col_width,
        gap=gap,
    )

    out_lines: list[str] = list(header)
    for start in range(0, len(columns), max(1, visible_n)):
        chunk = columns[start : start + max(1, visible_n)]
        # Recompute width for this strip so partial last rows still stay balanced with main width.
        strip_col_w = col_w
        blocks: list[list[str]] = []
        for st in chunk:
            col_limit = opts.max_cards
            if col_limit <= 0 and st in TERMINAL_STATUSES:
                col_limit = opts.limit_terminal
            blocks.append(
                _render_column(
                    st,
                    by_status[st],
                    strip_col_w,
                    box=box,
                    color=opts.color,
                    now=now,
                    show_board=snapshot.is_multi_board,
                    scroll_offset=0,
                    max_cards=col_limit,
                    fixed_height=None,
                )
            )
        out_lines.append("")
        out_lines.extend(_join_columns_horizontal(blocks, [strip_col_w] * len(blocks), gap=gap))

    return "\n".join(out_lines)


def render_board_list(
    summaries: list[dict],
    *,
    color: bool = True,
    ascii_only: bool = False,
) -> str:
    """Render a compact read-only table of discovered Hermes Kanban boards."""
    box = ASCII_BOX if ascii_only else UNICODE_BOX
    if not summaries:
        return "No Hermes Kanban boards found."

    status_cols = [c.key for c in WORKFLOW_COLUMNS]
    # Keep header tight: always show running/blocked/ready/todo/done, plus others if non-zero anywhere.
    always_show = {"todo", "ready", "running", "blocked", "done"}
    shown_statuses = [
        st
        for st in status_cols
        if st in always_show or any(s["counts"].get(st, 0) > 0 for s in summaries)
    ]
    if any(s["counts"].get(ARCHIVED_STATUS, 0) > 0 for s in summaries):
        shown_statuses.append(ARCHIVED_STATUS)

    slug_w = max(5, max(display_width(s["slug"]) for s in summaries) + 2)
    name_w = min(28, max(4, max(display_width(sanitize_text(s["name"])) for s in summaries)))

    hdr_cells = [
        pad_display("BOARD", slug_w),
        pad_display("NAME", name_w),
        pad_display("TOTAL", 5, align="right"),
    ] + [pad_display(st.upper()[:9], 8, align="right") for st in shown_statuses]

    lines = [
        _style("  ".join(hdr_cells), BOLD + FG_CYAN, color),
        _style(box.h * display_width("  ".join(hdr_cells)), DIM, color),
    ]

    for s in summaries:
        marker = "*" if s["current"] else " "
        slug_text = f"{marker} {s['slug']}"
        slug_styled = _style(
            pad_display(slug_text, slug_w, ellipsis=box.ellipsis),
            BOLD + FG_BRIGHT_WHITE if s["current"] else (DIM if s["archived"] else FG_WHITE),
            color,
        )
        name_styled = _style(
            pad_display(sanitize_text(s["name"]), name_w, ellipsis=box.ellipsis),
            DIM if s["archived"] else FG_WHITE,
            color,
        )
        if s["error"]:
            row = f"{slug_styled}  {name_styled}  {_style('ERR: ' + sanitize_text(s['error']), FG_RED, color)}"
            lines.append(row)
            continue

        total_styled = _style(pad_display(str(s["total"]), 5, align="right"), BOLD if s["total"] else DIM, color)
        cells = [slug_styled, name_styled, total_styled]
        for st in shown_statuses:
            val = s["counts"].get(st, 0)
            txt = pad_display(str(val) if val else box.dot, 8, align="right")
            st_style = STATUS_STYLES.get(st, FG_WHITE) if val else DIM
            cells.append(_style(txt, st_style, color))
        lines.append("  ".join(cells))

    return "\n".join(lines)
