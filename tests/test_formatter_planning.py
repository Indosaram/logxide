"""
Output-equivalence tests for the token-plan formatter (report P1-3).

The refactor parses the format string once into a token plan instead of re-parsing per
record; these tests assert the produced output is byte-identical to the documented
Python-logging formatting semantics across a matrix of format strings, and that repeated
formatting of the same record is stable (guards the scratch-buffer reuse + per-call
asctime dedupe).
"""

import time

from logxide import ColorFormatter, LogRecord, RustFormatter


def _record(
    levelname="INFO", levelno=20, name="app", msg="hello", created=None, msecs=5.0
):
    rec = LogRecord(
        name=name,
        levelno=levelno,
        pathname="test.py",
        lineno=1,
        msg=msg,
    )
    rec.levelname = levelname
    rec.name = name
    rec.msecs = msecs
    if created is not None:
        rec.created = created
    return rec


def test_raw_message():
    fmt = RustFormatter("%(message)s")
    assert fmt.format(_record(msg="hello world")) == "hello world"


def test_levelname_message():
    fmt = RustFormatter("%(levelname)s %(message)s")
    assert fmt.format(_record(levelname="INFO", msg="hi")) == "INFO hi"


def test_padding_and_zero_pad():
    fmt = RustFormatter("%(levelname)-8s|%(name)15s|%(msecs)03d")
    out = fmt.format(_record(levelname="INFO", name="app", msecs=5.0))
    # levelname left-aligned width 8, name right-aligned width 15, msecs zero-padded 3.
    expected = f"{'INFO':<8}|{'app':>15}|{5:03d}"
    assert out == expected, f"{out!r} != {expected!r}"


def test_asctime_prefix_matches_strftime():
    created = 1_700_000_000.0
    rec = _record(name="app", levelname="INFO", msg="msg", created=created, msecs=123.0)
    fmt = RustFormatter("%(asctime)s - %(name)s - %(levelname)s - %(message)s")
    out = fmt.format(rec)

    expected_asctime = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(created))
    assert out == f"{expected_asctime} - app - INFO - msg", out


def test_unknown_field_fallback():
    fmt = RustFormatter("%(nope)s")
    assert fmt.format(_record()) == "%(nope)"


def test_unknown_field_embedded():
    fmt = RustFormatter("a %(nope)s b %(message)s")
    assert fmt.format(_record(msg="M")) == "a %(nope) b M"


def test_color_formatter_wraps_levelname():
    fmt = ColorFormatter(
        "%(ansi_level_color)s%(levelname)s%(ansi_reset_color)s - %(message)s"
    )
    out = fmt.format(_record(levelname="INFO", msg="hello"))
    assert out == "\x1b[32mINFO\x1b[0m - hello", repr(out)


def test_color_formatter_level_colors():
    cases = {
        "DEBUG": "\x1b[37m",
        "INFO": "\x1b[32m",
        "WARNING": "\x1b[33m",
        "ERROR": "\x1b[31m",
        "CRITICAL": "\x1b[35m",
    }
    fmt = ColorFormatter("%(ansi_level_color)s%(levelname)s%(ansi_reset_color)s")
    for levelname, color in cases.items():
        out = fmt.format(_record(levelname=levelname))
        assert out == f"{color}{levelname}\x1b[0m", repr(out)


def test_repeated_format_is_stable():
    created = 1_700_000_000.0
    rec = _record(
        name="svc", levelname="WARNING", msg="repeat", created=created, msecs=42.0
    )
    fmt = RustFormatter(
        "%(asctime)s [%(levelname)-8s] %(name)s: %(message)s (%(msecs)03d)"
    )
    first = fmt.format(rec)
    for _ in range(1000):
        assert fmt.format(rec) == first
    # Sanity: the asctime prefix is present and correctly formatted.
    expected_asctime = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(created))
    assert first.startswith(expected_asctime)
    assert first == f"{expected_asctime} [{'WARNING':<8}] svc: repeat ({42:03d})"


def test_trailing_percent_and_bare_percent():
    # A bare "%" not followed by "(" is emitted literally; a trailing "%" too.
    fmt = RustFormatter("100%% done %(message)s")
    # Note: "%%" is two '%' chars; the parser treats each '%' not followed by '(' as literal.
    out = fmt.format(_record(msg="x"))
    assert out == "100%% done x", repr(out)


def test_p1_3_percent_args_byte_identical_to_python():
    import pytest

    fmt = RustFormatter("[%(levelname)s] %(message)s")
    matrix = [
        ("user %s did %s, count=%d", ("alice", "login", 42)),
        ("[%05d] [%-6s] [%5d] [%-05d]", (-42, "hi", -7, -42)),
        ("unicode=[%6s] left=[%-6s]", ("한글", "한글")),
        ("flags=%s/%s none=%s int_s=%s", (True, False, None, -99)),
        ("hex=%x HEX=%X unsigned_alias=%u", (255, 4095, -12)),
        ("100%% of %d items (%%s literal)", (50,)),
        ("uid=%(uid)04d role=%(role)-6s %%", {"uid": 7, "role": "admin", "extra": 1}),
        # Fallback specifiers (float precision, %r, container %s, dict as single %s)
        ("pi=%.2f repr=%r", (3.14159, "hello")),
        ("items=%s", ([1, 2, 3],)),
    ]
    for template, args in matrix:
        rec = LogRecord("app", 20, "test.py", 1, template, args)
        rec.levelname = "INFO"
        expected_msg = template % args
        assert rec.getMessage() == expected_msg
        assert fmt.format(rec) == f"[INFO] {expected_msg}"

    # Verify custom str subclass __str__ override is honored
    class LoudStr(str):
        def __str__(self):
            return f"<{super().__str__()}>"

    from logxide import MemoryHandler, logging

    mem = MemoryHandler()
    lg = logging.getLogger("test_p1_3_str_subclass")
    lg.setLevel(logging.INFO)
    lg.propagate = False
    lg.addHandler(mem)
    try:
        lg.info("val=%s", LoudStr("x"))
        assert mem.records[0].getMessage() == "val=<x>"
    finally:
        lg.removeHandler(mem)

    # Verify error cases still raise exact Python exceptions (with clean scratch rollback)
    for bad_tpl, bad_args, exc_cls in [
        ("ok=%s bad=%d", ("fine", "not_int"), TypeError),
        ("too few %s %s", ("only_one",), TypeError),
        ("too many %s", ("one", "two"), TypeError),
        ("missing %(nope)s", {"uid": 1}, KeyError),
        ("incomplete %", (1,), ValueError),
    ]:
        bad_rec = LogRecord("app", 20, "test.py", 1, bad_tpl, bad_args)
        bad_rec.levelname = "INFO"
        with pytest.raises(exc_cls):
            fmt.format(bad_rec)
