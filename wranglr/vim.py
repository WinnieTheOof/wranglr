"""Pure-Python Vim motion and state engine for the chat composer."""

from __future__ import annotations

from dataclasses import dataclass

__all__ = [
    "VimAction",
    "VimState",
    "move_b",
    "move_e",
    "move_w",
]

_PASSTHROUGH_KEYS = frozenset({"tab", "shift+tab", "pageup", "pagedown"})
_SPECIAL_PRINTABLE = {
    "space": " ",
    "dollar_sign": "$",
    "circumflex_accent": "^",
}


def _char_class(ch: str) -> int:
    """Classify a character into Vim's 3 word-motion classes: space, word, punct."""
    if ch.isspace():
        return 0
    if ch.isalnum() or ch == "_":
        return 1
    return 2


def _normalize_lines(lines: list[str]) -> list[str]:
    return lines if lines else [""]


def _clamp_normal(lines: list[str], row: int, col: int) -> tuple[int, int]:
    lines = _normalize_lines(lines)
    row = max(0, min(row, len(lines) - 1))
    col = max(0, min(col, max(0, len(lines[row]) - 1)))
    return row, col


def _first_non_blank(line: str) -> int:
    if not line:
        return 0
    for idx, ch in enumerate(line):
        if not ch.isspace():
            return idx
    return len(line) - 1


def _is_function_key(key: str) -> bool:
    return len(key) >= 2 and key[0] == "f" and key[1:].isdigit()


def _is_passthrough_key(key: str) -> bool:
    if key in _PASSTHROUGH_KEYS or _is_function_key(key):
        return True
    if key.startswith(("ctrl+", "alt+", "meta+", "super+")):
        return True
    return False


def _printable_char(key: str, character: str | None, is_printable: bool | None) -> str | None:
    if character is not None and len(character) == 1 and character.isprintable():
        return character
    if key in _SPECIAL_PRINTABLE:
        return _SPECIAL_PRINTABLE[key]
    if is_printable is False:
        return None
    if len(key) == 1 and key.isprintable():
        return key
    return None


def move_w(lines: list[str], row: int, col: int, count: int = 1) -> tuple[int, int]:
    """Move forward `count` words (Vim `w`) across a multiline buffer."""
    lines = _normalize_lines(lines)
    row, col = _clamp_normal(lines, row, col)
    steps = max(1, count)

    for _ in range(steps):
        line = lines[row]
        n = len(line)
        if n > 0:
            c = col
            cls = _char_class(line[c])
            if cls != 0:
                while c < n and _char_class(line[c]) == cls:
                    c += 1
            while c < n and _char_class(line[c]) == 0:
                c += 1
            if c < n:
                col = c
                continue

        r = row + 1
        found = False
        while r < len(lines):
            next_line = lines[r]
            if next_line == "":
                row, col = r, 0
                found = True
                break
            c = 0
            while c < len(next_line) and _char_class(next_line[c]) == 0:
                c += 1
            if c < len(next_line):
                row, col = r, c
                found = True
                break
            r += 1

        if not found:
            row = len(lines) - 1
            col = max(0, len(lines[row]) - 1)
            break

    return _clamp_normal(lines, row, col)


def move_b(lines: list[str], row: int, col: int, count: int = 1) -> tuple[int, int]:
    """Move backward `count` words (Vim `b`) across a multiline buffer."""
    lines = _normalize_lines(lines)
    row, col = _clamp_normal(lines, row, col)
    steps = max(1, count)

    for _ in range(steps):
        if col > 0:
            r, c = row, col - 1
        elif row > 0:
            r = row - 1
            if lines[r] == "":
                row, col = r, 0
                continue
            c = len(lines[r]) - 1
        else:
            row, col = 0, 0
            break

        while True:
            line = lines[r]
            if line == "":
                row, col = r, 0
                break
            while c >= 0 and _char_class(line[c]) == 0:
                c -= 1
            if c >= 0:
                cls = _char_class(line[c])
                while c > 0 and _char_class(line[c - 1]) == cls:
                    c -= 1
                row, col = r, c
                break
            if r == 0:
                row, col = 0, 0
                break
            r -= 1
            if lines[r] == "":
                row, col = r, 0
                break
            c = len(lines[r]) - 1

    return _clamp_normal(lines, row, col)


def move_e(lines: list[str], row: int, col: int, count: int = 1) -> tuple[int, int]:
    """Move forward to the end of `count` words (Vim `e`) across a multiline buffer."""
    lines = _normalize_lines(lines)
    row, col = _clamp_normal(lines, row, col)
    steps = max(1, count)

    for _ in range(steps):
        line = lines[row]
        if len(line) > 0 and col + 1 < len(line):
            r, c = row, col + 1
        else:
            r, c = row + 1, 0

        found = False
        while r < len(lines):
            cur = lines[r]
            while c < len(cur) and _char_class(cur[c]) == 0:
                c += 1
            if c < len(cur):
                cls = _char_class(cur[c])
                while c + 1 < len(cur) and _char_class(cur[c + 1]) == cls:
                    c += 1
                row, col = r, c
                found = True
                break
            r += 1
            c = 0

        if not found:
            row = len(lines) - 1
            col = max(0, len(lines[row]) - 1)
            break

    return _clamp_normal(lines, row, col)


def _advance_next_line_word(lines: list[str], row: int) -> tuple[int, int] | None:
    """Find the start of the next word or empty line after `row`."""
    r = row + 1
    while r < len(lines):
        nxt = lines[r]
        if nxt == "":
            return r, 0
        c = 0
        while c < len(nxt) and _char_class(nxt[c]) == 0:
            c += 1
        if c < len(nxt):
            return r, c
        r += 1
    return None


def _dw_end(lines: list[str], row: int, col: int, count: int) -> tuple[int, int]:
    """Compute exclusive end position for `dw` (does not cross newline on final word)."""
    r, c = row, col
    steps = max(1, count)
    for i in range(steps):
        line = lines[r]
        n = len(line)
        if c < n:
            cls = _char_class(line[c])
            if cls != 0:
                while c < n and _char_class(line[c]) == cls:
                    c += 1
            while c < n and _char_class(line[c]) == 0:
                c += 1
            if c < n:
                continue
        if i == steps - 1:
            return r, n
        nxt = _advance_next_line_word(lines, r)
        if nxt is None:
            return len(lines) - 1, len(lines[-1])
        r, c = nxt
    return r, c


def _cw_end(lines: list[str], row: int, col: int, count: int) -> tuple[int, int]:
    """Compute exclusive end position for `cw` (keeps trailing whitespace on final word)."""
    r, c = row, col
    steps = max(1, count)
    for i in range(steps):
        line = lines[r]
        n = len(line)
        if c < n:
            cls = _char_class(line[c])
            if cls != 0:
                while c < n and _char_class(line[c]) == cls:
                    c += 1
                if i == steps - 1:
                    return r, c
                while c < n and _char_class(line[c]) == 0:
                    c += 1
                if c < n:
                    continue
            else:
                while c < n and _char_class(line[c]) == 0:
                    c += 1
                if i == steps - 1 or c < n:
                    if i == steps - 1:
                        return r, c
                    continue
        if i == steps - 1:
            return r, n
        nxt = _advance_next_line_word(lines, r)
        if nxt is None:
            return len(lines) - 1, len(lines[-1])
        r, c = nxt
    return r, c


@dataclass(frozen=True)
class VimAction:
    """Structured editor action produced by `VimState.handle_key`."""

    kind: str
    cursor: tuple[int, int] | None = None
    start: tuple[int, int] | None = None
    end: tuple[int, int] | None = None
    text: str = ""


class VimState:
    """Modal Vim state machine for a multiline text editor."""

    def __init__(self, enabled: bool = False):
        self.enabled: bool = bool(enabled)
        self.mode: str = "insert"
        self.count_buf: str = ""
        self.operator: str = ""
        self.motion_count_buf: str = ""
        self.pending_g: bool = False

    @property
    def status_label(self) -> str:
        if self.mode == "insert":
            return "INSERT"
        pending = (
            f"{self.count_buf}{self.operator}{self.motion_count_buf}"
            f"{'g' if self.pending_g else ''}"
        )
        return f"NORMAL {pending}" if pending else "NORMAL"

    def clear_pending(self) -> None:
        self.count_buf = ""
        self.operator = ""
        self.motion_count_buf = ""
        self.pending_g = False

    def reset_to_insert(self) -> None:
        self.mode = "insert"
        self.clear_pending()

    def set_enabled(self, enabled: bool) -> None:
        self.enabled = bool(enabled)
        self.reset_to_insert()

    def _effective_count(self) -> tuple[int, bool]:
        has_count = bool(self.count_buf or self.motion_count_buf)
        c1 = int(self.count_buf) if self.count_buf else 1
        c2 = int(self.motion_count_buf) if self.motion_count_buf else 1
        return max(1, c1 * c2), has_count

    def _linewise_action(
        self, lines: list[str], start_row: int, end_row: int, op: str
    ) -> VimAction:
        start_row = max(0, min(start_row, len(lines) - 1))
        end_row = max(start_row, min(end_row, len(lines) - 1))
        if op == "c":
            self.mode = "insert"
            start = (start_row, 0)
            end = (end_row, len(lines[end_row]))
            if start == end:
                return VimAction("move", cursor=start)
            return VimAction("delete", start=start, end=end, cursor=start)

        if start_row == 0 and end_row == len(lines) - 1:
            start = (0, 0)
            end = (end_row, len(lines[end_row]))
            if start == end:
                return VimAction("noop")
            return VimAction("delete", start=start, end=end, cursor=(0, 0))

        if end_row < len(lines) - 1:
            start = (start_row, 0)
            end = (end_row + 1, 0)
            next_col = _first_non_blank(lines[end_row + 1])
            return VimAction("delete", start=start, end=end, cursor=(start_row, next_col))

        prev_row = start_row - 1
        start = (prev_row, len(lines[prev_row]))
        end = (end_row, len(lines[end_row]))
        prev_col = _first_non_blank(lines[prev_row])
        return VimAction("delete", start=start, end=end, cursor=(prev_row, prev_col))

    def _charwise_action(
        self,
        lines: list[str],
        start: tuple[int, int],
        end: tuple[int, int],
        op: str,
        *,
        insert_if_empty: bool = False,
    ) -> VimAction:
        if end < start:
            start, end = end, start
        sr, sc = start
        er, ec = end
        if start == end:
            if op == "c" and insert_if_empty:
                self.mode = "insert"
                return VimAction("move", cursor=start)
            return VimAction("noop")
        if op == "c":
            self.mode = "insert"
            return VimAction("delete", start=start, end=end, cursor=start)
        new_line = lines[sr][:sc] + lines[er][ec:]
        cursor_col = min(sc, max(0, len(new_line) - 1))
        return VimAction("delete", start=start, end=end, cursor=(sr, cursor_col))

    def _apply_operator_motion(
        self,
        op: str,
        motion: str,
        lines: list[str],
        row: int,
        col: int,
        count: int,
        has_count: bool,
    ) -> VimAction:
        line = lines[row]

        if motion == op:  # dd / cc
            end_row = min(len(lines) - 1, row + count - 1)
            return self._linewise_action(lines, row, end_row, op)

        if motion in ("j", "down"):
            if row >= len(lines) - 1:
                return VimAction("noop")
            end_row = min(len(lines) - 1, row + count)
            return self._linewise_action(lines, row, end_row, op)

        if motion in ("k", "up"):
            if row <= 0:
                return VimAction("noop")
            start_row = max(0, row - count)
            return self._linewise_action(lines, start_row, row, op)

        if motion == "gg":
            target_row = min(len(lines) - 1, max(0, count - 1)) if has_count else 0
            return self._linewise_action(lines, min(row, target_row), max(row, target_row), op)

        if motion == "G":
            target_row = (
                min(len(lines) - 1, max(0, count - 1)) if has_count else len(lines) - 1
            )
            return self._linewise_action(lines, min(row, target_row), max(row, target_row), op)

        if motion == "w":
            if line == "" and op == "d" and count == 1:
                return VimAction("noop")
            end = _cw_end(lines, row, col, count) if op == "c" else _dw_end(lines, row, col, count)
            return self._charwise_action(lines, (row, col), end, op, insert_if_empty=True)

        if motion == "b":
            target = move_b(lines, row, col, count)
            return self._charwise_action(lines, target, (row, col), op, insert_if_empty=False)

        if motion == "e":
            if line == "" and row == len(lines) - 1:
                return self._charwise_action(
                    lines, (row, col), (row, col), op, insert_if_empty=True
                )
            er, ec = move_e(lines, row, col, count)
            end = (er, min(len(lines[er]), ec + 1)) if lines[er] else (er, 0)
            return self._charwise_action(lines, (row, col), end, op, insert_if_empty=True)

        if motion == "0":
            return self._charwise_action(
                lines, (row, 0), (row, col), op, insert_if_empty=False
            )

        if motion == "^":
            target_col = _first_non_blank(line)
            return self._charwise_action(
                lines, (row, target_col), (row, col), op, insert_if_empty=False
            )

        if motion == "$":
            end_row = min(len(lines) - 1, row + count - 1)
            end = (end_row, len(lines[end_row]))
            return self._charwise_action(lines, (row, col), end, op, insert_if_empty=True)

        if motion in ("h", "left"):
            start_col = max(0, col - count)
            return self._charwise_action(
                lines, (row, start_col), (row, col), op, insert_if_empty=False
            )

        if motion in ("l", "right"):
            end_col = min(len(line), col + count)
            return self._charwise_action(
                lines, (row, col), (row, end_col), op, insert_if_empty=True
            )

        return VimAction("noop")

    def handle_key(
        self,
        key: str,
        lines: list[str],
        row: int,
        col: int,
        *,
        character: str | None = None,
        is_printable: bool | None = None,
    ) -> VimAction:
        """Process one key event and return the structured action for the editor."""
        if not self.enabled:
            return VimAction("passthrough")

        lines = _normalize_lines(lines)

        if self.mode == "insert":
            if key == "escape":
                self.mode = "normal"
                self.clear_pending()
                r = max(0, min(row, len(lines) - 1))
                line_len = len(lines[r])
                new_col = max(0, min(col - 1, line_len - 1)) if col > 0 else 0
                return VimAction("move", cursor=(r, new_col))
            return VimAction("passthrough")

        # Normal mode
        row, col = _clamp_normal(lines, row, col)

        if key == "escape":
            self.clear_pending()
            return VimAction("noop")

        if key == "enter":
            self.clear_pending()
            return VimAction("submit")

        if key in ("ctrl+j", "shift+enter", "alt+enter"):
            self.clear_pending()
            return VimAction("newline")

        if key == "ctrl+r":
            self.clear_pending()
            return VimAction("redo")

        if _is_passthrough_key(key):
            self.clear_pending()
            return VimAction("passthrough")

        ch = _printable_char(key, character, is_printable)

        # Complete pending `g` sequence (`gg`).
        if self.pending_g:
            op = self.operator
            count, has_count = self._effective_count()
            self.clear_pending()
            if ch == "g":
                if op:
                    return self._apply_operator_motion(op, "gg", lines, row, col, count, has_count)
                target_row = min(len(lines) - 1, max(0, count - 1)) if has_count else 0
                return VimAction("move", cursor=(target_row, _first_non_blank(lines[target_row])))
            return VimAction("noop")

        # Numeric count prefix (`0` extends an active count, else acts as line-start).
        if ch is not None and ch.isdigit():
            active_buf = self.motion_count_buf if self.operator else self.count_buf
            if ch != "0" or active_buf:
                if len(active_buf) < 5:
                    if self.operator:
                        self.motion_count_buf += ch
                    else:
                        self.count_buf += ch
                return VimAction("noop")

        # Pending operator (`d` or `c`).
        if self.operator:
            if ch == "g":
                self.pending_g = True
                return VimAction("noop")
            op = self.operator
            count, has_count = self._effective_count()
            self.clear_pending()
            motion = key if key in ("left", "right", "up", "down") else (ch or "")
            if motion:
                return self._apply_operator_motion(op, motion, lines, row, col, count, has_count)
            return VimAction("noop")

        # Start operator or `g` prefix.
        if ch in ("d", "c"):
            self.operator = ch
            return VimAction("noop")

        if ch == "g":
            self.pending_g = True
            return VimAction("noop")

        count, has_count = self._effective_count()
        self.clear_pending()

        # Arrow and hjkl motions.
        if key == "left" or ch == "h":
            return VimAction("move", cursor=(row, max(0, col - count)))
        if key == "right" or ch == "l":
            return VimAction("move", cursor=(row, min(max(0, len(lines[row]) - 1), col + count)))
        if key == "down" or ch == "j":
            new_row = min(len(lines) - 1, row + count)
            new_col = min(col, max(0, len(lines[new_row]) - 1))
            return VimAction("move", cursor=(new_row, new_col))
        if key == "up" or ch == "k":
            new_row = max(0, row - count)
            new_col = min(col, max(0, len(lines[new_row]) - 1))
            return VimAction("move", cursor=(new_row, new_col))

        # Word and line motions.
        if ch == "w":
            return VimAction("move", cursor=move_w(lines, row, col, count))
        if ch == "b":
            return VimAction("move", cursor=move_b(lines, row, col, count))
        if ch == "e":
            return VimAction("move", cursor=move_e(lines, row, col, count))
        if ch == "0":
            return VimAction("move", cursor=(row, 0))
        if ch == "^":
            return VimAction("move", cursor=(row, _first_non_blank(lines[row])))
        if ch == "$":
            target_row = min(len(lines) - 1, row + count - 1)
            return VimAction("move", cursor=(target_row, max(0, len(lines[target_row]) - 1)))
        if ch == "G":
            target_row = (
                min(len(lines) - 1, max(0, count - 1)) if has_count else len(lines) - 1
            )
            return VimAction("move", cursor=(target_row, _first_non_blank(lines[target_row])))

        # Insert entries.
        if ch == "i":
            self.mode = "insert"
            return VimAction("move", cursor=(row, col))
        if ch == "I":
            self.mode = "insert"
            return VimAction("move", cursor=(row, _first_non_blank(lines[row])))
        if ch == "a":
            self.mode = "insert"
            return VimAction("move", cursor=(row, min(len(lines[row]), col + 1)))
        if ch == "A":
            self.mode = "insert"
            return VimAction("move", cursor=(row, len(lines[row])))
        if ch == "o":
            self.mode = "insert"
            end_pos = (row, len(lines[row]))
            return VimAction("replace", start=end_pos, end=end_pos, text="\n", cursor=(row + 1, 0))
        if ch == "O":
            self.mode = "insert"
            start_pos = (row, 0)
            return VimAction("replace", start=start_pos, end=start_pos, text="\n", cursor=(row, 0))

        # Single-key normal edits.
        if ch == "x":
            return self._apply_operator_motion("d", "l", lines, row, col, count, has_count)
        if ch == "X":
            return self._apply_operator_motion("d", "h", lines, row, col, count, has_count)
        if ch == "D":
            return self._apply_operator_motion("d", "$", lines, row, col, count, has_count)
        if ch == "C":
            return self._apply_operator_motion("c", "$", lines, row, col, count, has_count)
        if ch == "u":
            return VimAction("undo")

        # Consume unrecognized printable keys and non-shortcut editing keys (e.g. backspace/delete).
        return VimAction("noop")
