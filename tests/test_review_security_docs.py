"""Execute the shipped masking recipe against real Python-handler sinks."""

import ast
import json
import os
import re
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

SECURITY = Path(__file__).resolve().parents[1] / "SECURITY.md"


def _recipe():
    blocks = re.findall(r"^```python\n(.*?)^```", SECURITY.read_text(), re.M | re.S)
    return next(
        block
        for block in blocks
        if any(
            isinstance(node, ast.ClassDef) and node.name == "SensitiveDataFilter"
            for node in ast.parse(block).body
        )
    )


def _execute(body, api="raw"):
    # A fresh interpreter must exercise normal import-time installation, not the
    # pytest-only bypass. The sink is the child's actual stderr pipe.
    setup = f"""
import logging as stdlib_logging
import sys
import logxide

assert sys.modules['logging'] is logxide.logging
namespace = {{}}
exec(compile({_recipe()!r}, {str(SECURITY)!r}, 'exec'), namespace)
logger = namespace['logger']
handler = namespace['handler']
if {api!r} == 'raw':
    logger = logxide.logxide.logging.getLogger(logger.name)
logger.setLevel(logxide.INFO)
logger.propagate = False
try:
{textwrap.indent(body, "    ")}
finally:
    handler.flush()
    logger.removeHandler(handler)
    handler.close()
    logxide.flush()
    logxide.uninstall()
"""
    env = os.environ.copy()
    env.pop("PYTEST_CURRENT_TEST", None)
    result = subprocess.run(
        [sys.executable, "-I", "-c", setup],
        capture_output=True,
        text=True,
        env=env,
        timeout=15,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    return result


@pytest.mark.parametrize("api", ["raw", "public"])
@pytest.mark.parametrize(
    ("message", "args", "expected"),
    [
        ("login password=literal-!@# user=alice", (), "login password=*** user=alice"),
        (
            "login password=%s user=%s",
            ("tuple-!@#", "alice"),
            "login password=*** user=alice",
        ),
        ("PASSWORD=%(secret)s", ({"secret": "mapping-/+="},), "PASSWORD=***"),
        ("password=one password=%s", ("two",), "password=*** password=***"),
        (
            "authentication successful for %s",
            ("alice",),
            "authentication successful for alice",
        ),
    ],
)
def test_shipped_masking_recipe_at_sink(api, message, args, expected):
    result = _execute(f"logger.info({message!r}, *{args!r})", api)
    assert result.stderr == expected + "\n"


def test_shipped_handler_renders_args_without_polluting_shared_record():
    result = _execute(
        """\
import json
record = stdlib_logging.LogRecord(
    'shared', logxide.INFO, __file__ if '__file__' in globals() else '',
    1, 'password=%s user=%s', ('shared-/+=', 'alice'), None,
)
before = record.__dict__.copy()
seen = []

class Observe:
    def filter(self, record):
        seen.append((record.msg, record.args, record.getMessage()))
        return True

handler.addFilter(Observe())
handler.handle(record)
assert record.__dict__ == before, (before, record.__dict__)
print(json.dumps(seen))
"""
    )
    assert result.stderr == "password=*** user=alice\n"
    assert json.loads(result.stdout) == [
        ["password=*** user=alice", [], "password=*** user=alice"]
    ]
