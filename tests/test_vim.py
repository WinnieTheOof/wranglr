import unittest

from wranglr import vim
from wranglr.vim import VimAction, VimState, move_b, move_e, move_w


def _apply(lines: list[str], action: VimAction) -> tuple[list[str], tuple[int, int] | None]:
    """Apply a VimAction to a list of lines for pure-Python state tests."""
    buf = list(lines) if lines else [""]
    if action.kind in ("delete", "replace") and action.start is not None and action.end is not None:
        (sr, sc), (er, ec) = action.start, action.end
        replacement = action.text if action.kind == "replace" else ""
        head = buf[sr][:sc]
        tail = buf[er][ec:]
        mid = (head + replacement + tail).split("\n")
        buf[sr : er + 1] = mid
    return buf, action.cursor


class WordMotionTests(unittest.TestCase):
    def test_vim_module_has_no_textual_imports(self):
        self.assertFalse(any("textual" in str(val) for val in vars(vim).values()))

    def test_move_w_three_classes_and_multiline(self):
        lines = ["foo_bar.baz + qux", "  next", "", "last"]
        self.assertEqual((0, 7), move_w(lines, 0, 0))
        self.assertEqual((0, 8), move_w(lines, 0, 7))
        self.assertEqual((0, 12), move_w(lines, 0, 8))
        self.assertEqual((0, 14), move_w(lines, 0, 12))
        self.assertEqual((1, 2), move_w(lines, 0, 14))
        self.assertEqual((2, 0), move_w(lines, 1, 2))
        self.assertEqual((3, 0), move_w(lines, 2, 0))
        self.assertEqual((3, 3), move_w(lines, 3, 0))
        # Counted w across line boundary and clamping at end.
        self.assertEqual((0, 12), move_w(lines, 0, 0, 3))
        self.assertEqual((3, 3), move_w(lines, 0, 0, 50))

    def test_move_b_three_classes_and_multiline(self):
        lines = ["foo_bar.baz", "", "  qux + 42"]
        self.assertEqual((2, 8), move_b(lines, 2, 9))
        self.assertEqual((2, 6), move_b(lines, 2, 8))
        self.assertEqual((2, 2), move_b(lines, 2, 6))
        self.assertEqual((1, 0), move_b(lines, 2, 2))
        self.assertEqual((0, 8), move_b(lines, 1, 0))
        self.assertEqual((0, 7), move_b(lines, 0, 8))
        self.assertEqual((0, 0), move_b(lines, 0, 7))
        # Counted b and clamping at start.
        self.assertEqual((2, 2), move_b(lines, 2, 9, 3))
        self.assertEqual((0, 0), move_b(lines, 2, 9, 50))

    def test_move_e_three_classes_and_multiline(self):
        lines = ["foo_bar.baz", "", "  a + qux"]
        self.assertEqual((0, 6), move_e(lines, 0, 0))
        self.assertEqual((0, 7), move_e(lines, 0, 6))
        self.assertEqual((0, 10), move_e(lines, 0, 7))
        self.assertEqual((2, 2), move_e(lines, 0, 10))
        self.assertEqual((2, 4), move_e(lines, 2, 2))
        self.assertEqual((2, 8), move_e(lines, 2, 4))
        self.assertEqual((2, 8), move_e(lines, 2, 8))
        # Counted e.
        self.assertEqual((0, 10), move_e(lines, 0, 0, 3))
        self.assertEqual((2, 8), move_e(lines, 0, 0, 20))

    def test_empty_and_out_of_bounds_clamping(self):
        self.assertEqual((0, 0), move_w([""], 0, 0))
        self.assertEqual((0, 0), move_b([""], 0, 0))
        self.assertEqual((0, 0), move_e([""], 0, 0))
        self.assertEqual((0, 0), move_w([], 5, 10))
        self.assertEqual((0, 2), move_w(["abc"], 0, 99))


class VimStateTests(unittest.TestCase):
    def test_disabled_passes_everything_through(self):
        state = VimState(enabled=False)
        self.assertEqual("passthrough", state.handle_key("escape", ["abc"], 0, 2).kind)
        self.assertEqual("insert", state.mode)

    def test_insert_escape_and_status_badges(self):
        state = VimState(enabled=True)
        self.assertEqual("INSERT", state.status_label)
        self.assertEqual("passthrough", state.handle_key("a", ["hello"], 0, 5, character="a").kind)

        act = state.handle_key("escape", ["hello"], 0, 5)
        self.assertEqual("move", act.kind)
        self.assertEqual((0, 4), act.cursor)
        self.assertEqual("normal", state.mode)
        self.assertEqual("NORMAL", state.status_label)

        # Escape at col 0 stays at col 0.
        state.reset_to_insert()
        act0 = state.handle_key("escape", ["hello"], 0, 0)
        self.assertEqual((0, 0), act0.cursor)

        # Pending count + operator updates status label and escape clears it.
        self.assertEqual("noop", state.handle_key("2", ["hello"], 0, 0, character="2").kind)
        self.assertEqual("NORMAL 2", state.status_label)
        self.assertEqual("noop", state.handle_key("d", ["hello"], 0, 0, character="d").kind)
        self.assertEqual("NORMAL 2d", state.status_label)
        self.assertEqual("noop", state.handle_key("escape", ["hello"], 0, 0).kind)
        self.assertEqual("NORMAL", state.status_label)
        self.assertEqual("", state.count_buf)
        self.assertEqual("", state.operator)

    def test_normal_motions_counts_and_zero_behavior(self):
        state = VimState(enabled=True)
        state.mode = "normal"
        lines = ["  alpha beta gamma", "second line here", "third"]

        # Basic hjkl and arrows with counts.
        self.assertEqual((0, 5), state.handle_key("5", lines, 0, 0, character="5").cursor or (0, 5))
        act = state.handle_key("l", lines, 0, 0, character="l")
        self.assertEqual((0, 5), act.cursor)

        # `0` extends count when count already started (`10l`), otherwise line-start.
        state.handle_key("1", lines, 0, 0, character="1")
        state.handle_key("0", lines, 0, 0, character="0")
        self.assertEqual("NORMAL 10", state.status_label)
        self.assertEqual((0, 10), state.handle_key("right", lines, 0, 0).cursor)
        self.assertEqual((0, 0), state.handle_key("0", lines, 0, 10, character="0").cursor)

        # ^ and $ (including Textual key names dollar_sign / circumflex_accent).
        self.assertEqual(
            (0, 2), state.handle_key("circumflex_accent", lines, 0, 10, character="^").cursor
        )
        self.assertEqual(
            (0, len(lines[0]) - 1),
            state.handle_key("dollar_sign", lines, 0, 2, character="$").cursor,
        )

        # j/k clamping to shorter line.
        self.assertEqual((2, 4), state.handle_key("j", lines, 1, 12, character="j").cursor)
        self.assertEqual((0, 4), state.handle_key("k", lines, 1, 4, character="k").cursor)

        # G and gg (counted and uncounted).
        self.assertEqual((2, 0), state.handle_key("G", lines, 0, 5, character="G").cursor)
        state.handle_key("g", lines, 2, 0, character="g")
        self.assertEqual("NORMAL g", state.status_label)
        self.assertEqual((0, 2), state.handle_key("g", lines, 2, 0, character="g").cursor)

        state.handle_key("2", lines, 0, 0, character="2")
        self.assertEqual((1, 0), state.handle_key("G", lines, 0, 0, character="G").cursor)

    def test_insert_entries(self):
        lines = ["  hello", "world"]
        for key, start, expected_lines, expected_cursor in [
            ("i", (0, 3), lines, (0, 3)),
            ("I", (0, 5), lines, (0, 2)),
            ("a", (0, 3), lines, (0, 4)),
            ("a", (0, 6), lines, (0, 7)),
            ("A", (0, 2), lines, (0, 7)),
            ("o", (0, 3), ["  hello", "", "world"], (1, 0)),
            ("O", (1, 2), ["  hello", "", "world"], (1, 0)),
        ]:
            state = VimState(enabled=True)
            state.mode = "normal"
            act = state.handle_key(key, lines, start[0], start[1], character=key)
            new_lines, cursor = _apply(lines, act)
            self.assertEqual("insert", state.mode, key)
            self.assertEqual(expected_lines, new_lines, key)
            self.assertEqual(expected_cursor, cursor, key)

        # `a` on empty line stays at col 0.
        state = VimState(enabled=True)
        state.mode = "normal"
        act = state.handle_key("a", [""], 0, 0, character="a")
        self.assertEqual((0, 0), act.cursor)
        self.assertEqual("insert", state.mode)

    def test_delete_and_change_operators(self):
        # x and X
        state = VimState(enabled=True)
        state.mode = "normal"
        buf, cur = _apply(["hello"], state.handle_key("x", ["hello"], 0, 1, character="x"))
        self.assertEqual((["hllo"], (0, 1)), (buf, cur))
        buf, cur = _apply(["hello"], state.handle_key("X", ["hello"], 0, 2, character="X"))
        self.assertEqual((["hllo"], (0, 1)), (buf, cur))

        # 2dw and d2w
        for seq in [("2", "d", "w"), ("d", "2", "w")]:
            state.mode = "normal"
            state.clear_pending()
            act = None
            for k in seq:
                act = state.handle_key(k, ["one two three"], 0, 0, character=k)
            buf, cur = _apply(["one two three"], act)
            self.assertEqual((["three"], (0, 0)), (buf, cur))
            self.assertEqual("normal", state.mode)

        # dd, 2dd, dd on last line, dd on only line
        state.mode = "normal"
        state.handle_key("d", ["a", "b", "c"], 1, 0, character="d")
        buf, cur = _apply(["a", "b", "c"], state.handle_key("d", ["a", "b", "c"], 1, 0, character="d"))
        self.assertEqual((["a", "c"], (1, 0)), (buf, cur))

        state.handle_key("2", ["a", "b", "c"], 0, 0, character="2")
        state.handle_key("d", ["a", "b", "c"], 0, 0, character="d")
        buf, cur = _apply(["a", "b", "c"], state.handle_key("d", ["a", "b", "c"], 0, 0, character="d"))
        self.assertEqual((["c"], (0, 0)), (buf, cur))

        state.handle_key("d", ["a", "b"], 1, 0, character="d")
        buf, cur = _apply(["a", "b"], state.handle_key("d", ["a", "b"], 1, 0, character="d"))
        self.assertEqual((["a"], (0, 0)), (buf, cur))

        state.handle_key("d", ["only"], 0, 0, character="d")
        buf, cur = _apply(["only"], state.handle_key("d", ["only"], 0, 0, character="d"))
        self.assertEqual(([""], (0, 0)), (buf, cur))

        # db, de, d0, d^, d$, dh, dl, dj, dk, D
        cases = [
            (["foo bar"], (0, 4), ("d", "b"), ["bar"], (0, 0)),
            (["foo bar"], (0, 0), ("d", "e"), [" bar"], (0, 0)),
            (["  hello"], (0, 4), ("d", "0"), ["llo"], (0, 0)),
            (["  hello"], (0, 4), ("d", "^"), ["  llo"], (0, 2)),
            (["hello world"], (0, 5), ("d", "$"), ["hello"], (0, 4)),
            (["hello"], (0, 3), ("d", "h"), ["helo"], (0, 2)),
            (["hello"], (0, 1), ("d", "l"), ["hllo"], (0, 1)),
            (["a", "b", "c"], (0, 0), ("d", "j"), ["c"], (0, 0)),
            (["a", "b", "c"], (2, 0), ("d", "k"), ["a"], (0, 0)),
            (["hello world"], (0, 5), ("D",), ["hello"], (0, 4)),
        ]
        for lines, pos, seq, exp_lines, exp_cur in cases:
            state.mode = "normal"
            state.clear_pending()
            act = None
            for k in seq:
                act = state.handle_key(k, lines, pos[0], pos[1], character=k)
            buf, cur = _apply(lines, act)
            self.assertEqual((exp_lines, exp_cur), (buf, cur), seq)
            self.assertEqual("normal", state.mode, seq)

        # c motions + C
        c_cases = [
            (["foo bar"], (0, 0), ("c", "w"), [" bar"], (0, 0)),
            (["a b"], (0, 0), ("c", "w"), [" b"], (0, 0)),
            (["foo bar"], (0, 4), ("c", "b"), ["bar"], (0, 0)),
            (["foo bar"], (0, 0), ("c", "e"), [" bar"], (0, 0)),
            (["  hello"], (0, 4), ("c", "0"), ["llo"], (0, 0)),
            (["  hello"], (0, 4), ("c", "^"), ["  llo"], (0, 2)),
            (["hello world"], (0, 5), ("c", "$"), ["hello"], (0, 5)),
            (["hello"], (0, 3), ("c", "h"), ["helo"], (0, 2)),
            (["hello"], (0, 1), ("c", "l"), ["hllo"], (0, 1)),
            (["one", "two"], (0, 1), ("c", "c"), ["", "two"], (0, 0)),
            (["hello world"], (0, 5), ("C",), ["hello"], (0, 5)),
        ]
        for lines, pos, seq, exp_lines, exp_cur in c_cases:
            state.mode = "normal"
            state.clear_pending()
            act = None
            for k in seq:
                act = state.handle_key(k, lines, pos[0], pos[1], character=k)
            buf, cur = _apply(lines, act)
            self.assertEqual((exp_lines, exp_cur), (buf, cur), seq)
            self.assertEqual("insert", state.mode, seq)

    def test_undo_redo_special_and_passthrough_keys(self):
        state = VimState(enabled=True)
        # ctrl+r passes through in insert mode.
        self.assertEqual("passthrough", state.handle_key("ctrl+r", ["hi"], 0, 1).kind)

        state.mode = "normal"
        self.assertEqual("undo", state.handle_key("u", ["hi"], 0, 1, character="u").kind)
        self.assertEqual("redo", state.handle_key("ctrl+r", ["hi"], 0, 1).kind)
        self.assertEqual("submit", state.handle_key("enter", ["hi"], 0, 1).kind)
        for nl in ("ctrl+j", "shift+enter", "alt+enter"):
            self.assertEqual("newline", state.handle_key(nl, ["hi"], 0, 1).kind)

        # Unrecognized printable clears pending and is consumed.
        state.handle_key("2", ["hi"], 0, 0, character="2")
        act = state.handle_key("z", ["hi"], 0, 0, character="z")
        self.assertEqual("noop", act.kind)
        self.assertEqual("NORMAL", state.status_label)

        # Shortcuts pass through in normal mode.
        for key in ("ctrl+k", "ctrl+t", "ctrl+x", "ctrl+p", "f1", "f4", "f7", "tab", "shift+tab", "pageup", "pagedown"):
            self.assertEqual("passthrough", state.handle_key(key, ["hi"], 0, 0).kind, key)


if __name__ == "__main__":
    unittest.main()
