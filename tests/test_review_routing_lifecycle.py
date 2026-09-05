import os
import subprocess
import sys
import textwrap

import pytest


def test_auto_installed_file_handler_preserves_options():
    run_case(
        """
        import tempfile
        from pathlib import Path
        import logxide
        import logging
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / 'utf16.log'
            handler = logging.FileHandler(path, encoding='utf-16', delay=True)
            assert not path.exists()
            handler.setFormatter(logging.Formatter('%(message)s'))
            logger = logging.getLogger('review.file.options')
            logger.setLevel(10)
            logger.propagate = False
            logger.addHandler(handler)
            logger.info('OPTION-SENTINEL')
            logging.flush()
            handler.close()
            assert path.read_text(encoding='utf-16') == 'OPTION-SENTINEL\\n'
        """
    )


def test_fast_wrapper_preserves_stack_info_at_python_sink():
    run_case(
        """
        import io
        import logxide
        from logxide.fast_logger_wrapper import FastLoggerWrapper
        stream = io.StringIO()
        handler = logxide.StreamHandler(stream)
        handler.setFormatter(logxide.Formatter('%(message)s'))
        logger = FastLoggerWrapper(logxide.getLogger('review.python.stack'))
        logger.setLevel(10)
        logger.propagate = False
        logger.addHandler(handler)
        try:
            raise ValueError('DO-NOT-INCLUDE')
        except ValueError:
            logger.exception('STACK-ONLY', exc_info=False, stack_info=True)
        logxide.flush()
        handler.flush()
        output = stream.getvalue()
        assert 'STACK-ONLY' in output
        assert 'Stack (most recent call last):' in output
        assert 'ValueError: DO-NOT-INCLUDE' not in output
        """
    )


def test_explicit_stack_info_without_caller_metadata():
    run_case(
        """
        import logxide
        logxide.basicConfig(enable_caller_info=False)
        logger = logxide.getLogger('review.stack')
        logger.setLevel(10)
        logger.propagate = False
        memory = logxide.MemoryHandler()
        logger.addHandler(memory)
        try:
            raise ValueError('STACK-ERROR')
        except ValueError:
            logger.exception('STACK-MESSAGE', stack_info=True)
        logxide.flush()
        record = memory.records[0]
        assert 'ValueError: STACK-ERROR' in record.exc_text
        assert 'Stack (most recent call last):' in record.stack_info
        assert '<module>' in record.stack_info
        """
    )


@pytest.mark.parametrize("surface", ["raw", "patched"])
def test_negative_disable_threshold_is_inclusive(surface):
    run_case(
        """
        import logging as original
        import logxide, sys
        logger = (logxide.getLogger if sys.argv[1] == 'raw'
                  else original.getLogger)('review.negative.disable')
        logger.setLevel(-10)
        logger.propagate = False
        memory = logxide.MemoryHandler()
        memory.setLevel(-10)
        logger.addHandler(memory)
        logxide.disable(-5)
        assert not logger.isEnabledFor(-5)
        assert logger.isEnabledFor(-4)
        logger.log(-5, 'BLOCKED')
        logger.log(-4, 'ABOVE')
        logxide.flush()
        assert [r.getMessage() for r in memory.records] == ['ABOVE']
        logxide.disable(0)
        assert not logger.isEnabledFor(0)
        assert logger.isEnabledFor(1)
        """,
        surface,
    )


def run_case(source, *arguments):
    result = subprocess.run(
        [sys.executable, "-I", "-c", textwrap.dedent(source), *arguments],
        capture_output=True,
        text=True,
        timeout=20,
        env={
            key: value
            for key, value in os.environ.items()
            if key not in {"PYTEST_CURRENT_TEST", "SENTRY_DSN"}
        },
    )
    assert result.returncode == 0, (result.returncode, result.stdout, result.stderr)


@pytest.mark.parametrize("surface", ["raw", "patched"])
@pytest.mark.parametrize("level", [15, 25, 350, 2**40])
def test_r6_custom_level_preserves_threshold_and_record(surface, level):
    run_case(
        """
        import logging as original
        import logxide, sys
        surface, level = sys.argv[1], int(sys.argv[2])
        get_logger = (logxide.getLogger if surface == 'raw'
                      else original.getLogger)
        logger = get_logger('review.numeric')
        logger.propagate = False
        logger.setLevel(level)
        memory = logxide.MemoryHandler()
        memory.setLevel(level)
        logger.addHandler(memory)
        assert logger.isEnabledFor(level)
        assert not logger.isEnabledFor(level - 1)
        logger.log(level - 1, 'BELOW')
        logger.log(level, 'EXACT')
        logxide.flush()
        assert [(r.levelno, r.getMessage()) for r in memory.records] == [(level, 'EXACT')]
        """,
        surface,
        str(level),
    )


@pytest.mark.parametrize("surface", ["raw", "patched"])
@pytest.mark.parametrize("local_handler", ["yes", "no"])
def test_r7_propagate_false_stops_ancestor_with_or_without_local(
    surface, local_handler
):
    run_case(
        """
        import logging as original
        import logxide, sys
        get_logger = logxide.getLogger if sys.argv[1] == 'raw' else original.getLogger
        root = get_logger()
        root.setLevel(10)
        root_memory = logxide.MemoryHandler()
        root.addHandler(root_memory)
        child = get_logger('review.private')
        child.setLevel(10)
        child.propagate = False
        local = logxide.MemoryHandler()
        if sys.argv[2] == 'yes':
            child.addHandler(local)
        child.warning('PRIVATE')
        logxide.flush()
        assert not root_memory.records
        expected = ['PRIVATE'] if sys.argv[2] == 'yes' else []
        assert [r.getMessage() for r in local.records] == expected
        """,
        surface,
        local_handler,
    )


@pytest.mark.parametrize("surface", ["raw", "patched"])
def test_r8_disable_is_inclusive_and_reset_restores_delivery(surface):
    run_case(
        """
        import logging as original
        import logxide, sys
        get_logger = logxide.getLogger if sys.argv[1] == 'raw' else original.getLogger
        logger = get_logger('review.disable')
        logger.setLevel(10)
        memory = logxide.MemoryHandler()
        logger.addHandler(memory)
        logxide.disable(30)
        assert not logger.isEnabledFor(30)
        assert logger.isEnabledFor(40)
        logger.warning('BLOCKED')
        logger.error('ABOVE')
        logxide.disable(0)
        logger.warning('RESTORED')
        logxide.flush()
        assert [r.getMessage() for r in memory.records] == ['ABOVE', 'RESTORED']
        """,
        surface,
    )


def test_c1_remove_handler_removes_only_target_sink():
    run_case(
        """
        import logging as original
        import logxide
        logger = original.getLogger('review.remove')
        logger.setLevel(10)
        first, second = logxide.MemoryHandler(), logxide.MemoryHandler()
        logger.addHandler(first)
        logger.addHandler(second)
        logger.warning('BEFORE')
        logger.removeHandler(first)
        logger.warning('AFTER')
        logxide.flush()
        assert [r.getMessage() for r in first.records] == ['BEFORE']
        assert [r.getMessage() for r in second.records] == ['BEFORE', 'AFTER']
        """
    )


def test_c2_uninstall_restores_original_module_functions_and_early_state():
    run_case(
        """
        import io, logging as original, sys
        get_logger, basic_config = original.getLogger, original.basicConfig
        early = get_logger('review.early')
        stream = io.StringIO()
        sink = original.StreamHandler(stream)
        early.addHandler(sink)
        early.setLevel(40)
        early.propagate = False
        initial_class = early.__class__
        import logxide
        patched = original.getLogger('review.early')
        assert patched is early
        logxide.uninstall()
        logxide.uninstall()
        assert sys.modules['logging'] is original
        assert original.getLogger is get_logger
        assert original.basicConfig is basic_config
        assert early.__class__ is initial_class
        assert not hasattr(early, '_logxide_pylogger')
        assert early.handlers == [sink]
        assert early.level == 40 and early.propagate is False
        early.error('RESTORED')
        assert stream.getvalue() == 'RESTORED\\n'
        """
    )


def test_c3_preimport_interception_delivers_exactly_once():
    run_case(
        """
        import logging as original
        early = original.getLogger('review.preimport')
        bound_warning = early.warning
        import logxide
        memory = logxide.MemoryHandler()
        root = logxide.getLogger()
        root.setLevel(10)
        root.addHandler(memory)
        logxide.intercept_stdlib()
        logxide.intercept_stdlib()
        bound_warning('BOUND-EARLY')
        early.warning('EARLY')
        original.getLogger('review.late').warning('LATE')
        logxide.flush()
        assert [r.getMessage() for r in memory.records] == ['BOUND-EARLY', 'EARLY', 'LATE']
        """
    )


@pytest.mark.parametrize("surface", ["raw", "patched"])
def test_r6_hierarchy_inheritance_after_parent_and_root_setlevel(surface):
    run_case(
        """
        import logging as original
        import logxide, sys
        get_logger = logxide.getLogger if sys.argv[1] == 'raw' else original.getLogger
        root = get_logger()
        root.setLevel(30)
        child = get_logger('pkg.child')
        assert child.getEffectiveLevel() == 30

        root.setLevel(25)
        assert child.getEffectiveLevel() == 25
        assert child.isEnabledFor(25)
        assert not child.isEnabledFor(24)

        parent = get_logger('pkg')
        parent.setLevel(15)
        assert child.getEffectiveLevel() == 15
        assert child.isEnabledFor(15)
        assert not child.isEnabledFor(14)

        child_mem = logxide.MemoryHandler()
        child.addHandler(child_mem)
        child.log(14, 'BLOCKED')
        child.log(15, 'ALLOWED')
        logxide.flush()
        assert [r.getMessage() for r in child_mem.records] == ['ALLOWED']
        """,
        surface,
    )


@pytest.mark.parametrize("surface", ["raw", "patched"])
def test_r6_custom_registered_level_names(surface):
    run_case(
        """
        import logging as original
        import logxide, sys
        get_logger = logxide.getLogger if sys.argv[1] == 'raw' else original.getLogger
        logxide.addLevelName(25, 'NOTICE')
        logxide.addLevelName(350, 'EXTREME')

        logger = get_logger('review.registered')
        logger.propagate = False
        logger.setLevel('NOTICE')
        assert logger.isEnabledFor(25)
        assert not logger.isEnabledFor(24)

        memory = logxide.MemoryHandler()
        logger.addHandler(memory)

        logger.log(25, 'MSG_NOTICE')
        logger.log(350, 'MSG_EXTREME')

        logger.setLevel(10)
        logger.log(15, 'MSG_UNREGISTERED')
        logxide.flush()

        assert [(r.levelno, r.levelname, r.getMessage()) for r in memory.records] == [
            (25, 'NOTICE', 'MSG_NOTICE'),
            (350, 'EXTREME', 'MSG_EXTREME'),
            (15, 'Level 15', 'MSG_UNREGISTERED'),
        ]
        """,
        surface,
    )


@pytest.mark.parametrize("surface", ["raw", "patched"])
def test_r6_signed_numeric_levels(surface):
    run_case(
        """
        import logging as original
        import logxide, sys
        logxide.disable(-10)
        get_logger = logxide.getLogger if sys.argv[1] == 'raw' else original.getLogger
        logger = get_logger('review.signed')
        logger.propagate = False
        logger.setLevel(-5)
        memory = logxide.MemoryHandler()
        memory.setLevel(-5)
        logger.addHandler(memory)

        assert logger.isEnabledFor(-5)
        assert not logger.isEnabledFor(-6)

        logger.log(-6, 'BELOW_NEGATIVE')
        logger.log(-5, 'EXACT_NEGATIVE')
        logxide.flush()

        assert [(r.levelno, r.getMessage()) for r in memory.records] == [(-5, 'EXACT_NEGATIVE')]
        """,
        surface,
    )


@pytest.mark.parametrize("surface", ["raw", "patched"])
def test_r7_ancestor_route_propagation(surface):
    run_case(
        """
        import logging as original
        import logxide, sys
        get_logger = logxide.getLogger if sys.argv[1] == 'raw' else original.getLogger

        root = get_logger()
        root.setLevel(10)
        root_mem = logxide.MemoryHandler()
        root.addHandler(root_mem)

        mid = get_logger('tree.mid')
        mid.setLevel(10)
        mid_mem = logxide.MemoryHandler()
        mid.addHandler(mid_mem)

        leaf = get_logger('tree.mid.leaf')
        leaf.setLevel(10)
        leaf_mem = logxide.MemoryHandler()
        leaf.addHandler(leaf_mem)

        # 1. Full propagation: leaf -> mid -> root
        leaf.warning('TO_ALL')
        logxide.flush()
        assert [r.getMessage() for r in leaf_mem.records] == ['TO_ALL']
        assert [r.getMessage() for r in mid_mem.records] == ['TO_ALL']
        assert [r.getMessage() for r in root_mem.records] == ['TO_ALL']

        # 2. Mid stops propagation: leaf -> mid only, root gets nothing new
        mid.propagate = False
        leaf.warning('STOP_AT_MID')
        logxide.flush()
        assert [r.getMessage() for r in leaf_mem.records] == ['TO_ALL', 'STOP_AT_MID']
        assert [r.getMessage() for r in mid_mem.records] == ['TO_ALL', 'STOP_AT_MID']
        assert [r.getMessage() for r in root_mem.records] == ['TO_ALL']

        # 3. Leaf stops propagation: leaf only
        leaf.propagate = False
        leaf.warning('STOP_AT_LEAF')
        logxide.flush()
        assert [r.getMessage() for r in leaf_mem.records] == ['TO_ALL', 'STOP_AT_MID', 'STOP_AT_LEAF']
        assert [r.getMessage() for r in mid_mem.records] == ['TO_ALL', 'STOP_AT_MID']
        assert [r.getMessage() for r in root_mem.records] == ['TO_ALL']

        # 4. Logger with zero handlers and propagate=False does not fall back to ancestors
        zero = get_logger('tree.zero')
        zero.setLevel(10)
        zero.propagate = False
        zero.warning('NOWHERE')
        logxide.flush()
        assert [r.getMessage() for r in root_mem.records] == ['TO_ALL']
        """,
        surface,
    )


def test_c2_duplicate_installs_and_uninstalls():
    run_case(
        """
        import logging as original
        import sys
        get_logger = original.getLogger
        orig_cls = original.getLogger('test.dup').__class__

        import logxide
        assert sys.modules['logging'] is not original or hasattr(original, '_logxide_installed')

        # First uninstall restores original state
        logxide.uninstall()
        assert sys.modules['logging'] is original
        assert original.getLogger is get_logger

        # Duplicate uninstall is idempotent
        logxide.uninstall()
        assert sys.modules['logging'] is original

        # Reinstall works cleanly
        logxide._install()
        # Duplicate install is idempotent
        logxide._install()

        # Re-uninstall works cleanly again
        logxide.uninstall()
        assert sys.modules['logging'] is original
        assert original.getLogger is get_logger
        """
    )


def test_timed_handler_public_and_logging_handlers_exports():
    run_case("""
        import logxide
        import logging.handlers
        assert logging.handlers.TimedRotatingFileHandler is logxide.TimedRotatingFileHandler
    """)


def test_python_handler_threshold_on_ancestor_route():
    run_case("""
        import io, logging as original
        import logxide
        stream = io.StringIO()
        handler = original.StreamHandler(stream)
        handler.setLevel(25)
        parent = logxide.getLogger('foreign')
        parent.addHandler(handler)
        logger = logxide.getLogger('foreign.child')
        logger.setLevel(10)
        logger.log(24, 'BLOCKED')
        logger.log(25, 'EXACT')
        logxide.flush()
        assert stream.getvalue() == 'EXACT\\n'
    """)
