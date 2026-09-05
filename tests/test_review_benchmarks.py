"""Lane 1C seam tests: benchmark correctness accounting (Q5-Q8).

RED-first seam tests for the benchmark-correctness review findings:

- Q5: a mismatched synchronous sink count must invalidate the result
      (invalid ``ok`` status with a reason), while matched counts stay valid.
- Q6: failed async accounting identity, an undrained queue, or unexpected
      delivery failures must invalidate the result; intentional queue drops
      under the drop_newest policy remain valid when accounted.
- Q7: a worker that exits nonzero must be rejected even when it emitted a
      RESULT_JSON line; runtime failures must be classified as failures, not
      as missing-optional-dependency skips.
- Q8: benchmark orchestrators must exit nonzero when any correctness check
      fails, and must stay at zero when everything verified or was skipped.

Real-subprocess CLI controls run the actual entry points with tiny
deterministic inputs. Orchestrator failure controls seed a single-line defect
into a temporary copy of the real scripts so the genuine
orchestrator -> worker -> RESULT_JSON -> classification pipeline is exercised
end to end without writing artifacts into the repository.
"""

from __future__ import annotations

import argparse
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

BENCH_DIR = Path(__file__).resolve().parent.parent / "benchmark"
sys.path.insert(0, str(BENCH_DIR))

import _bench_common  # noqa: E402
import basic_handlers_benchmark as bhb  # noqa: E402
import compare_loggers as cmp_bench  # noqa: E402
import gil_benchmark as gil_bench  # noqa: E402
import perf_micro as pm_bench  # noqa: E402
import perf_vs_stdlib as pvs_bench  # noqa: E402
import real_handlers_comparison as rh_bench  # noqa: E402

ORCH_TIMEOUT_MARK = 240
SUBPROC_TIMEOUT = 200


# --------------------------------------------------------------------------- #
# Q5 - synchronous sink mismatch must invalidate the result
# --------------------------------------------------------------------------- #
def test_q5_sync_mismatch_invalidates_result():
    r = bhb.ScenarioResult(library="logxide", scenario="file", total_elapsed_s=1.0)
    bhb._finish_sync(r, expected=10, confirmed=7)
    assert r.ok is False
    assert r.skipped is False
    assert r.sink_confirmed == 7
    assert r.sink_expected == 10
    assert "mismatch" in (r.error or "").lower()


def test_q5_sync_match_still_valid():
    r = bhb.ScenarioResult(library="python", scenario="file", total_elapsed_s=1.0)
    bhb._finish_sync(r, expected=10, confirmed=10)
    assert r.ok is True
    assert r.error == ""


def test_q5_perf_micro_mismatch_invalidates_result(monkeypatch):
    # The bounded durability wait would busy-poll 15s for an unreachable count;
    # replace it with the instant observation. The measured calls, counter and
    # validity policy stay real.
    monkeypatch.setattr(
        pm_bench, "wait_until_count", lambda fn, expected, timeout=15.0: fn()
    )
    seen: list[int] = []
    r = pm_bench.ScenarioResult(library="logxide", scenario="file_info")
    pm_bench._timed_gcoff(
        r,
        lambda i: seen.append(i),
        n=3,
        warmup=0,
        flush=lambda: None,
        counter=lambda: min(len(seen), 2),
        expected=3,
    )
    assert r.ok is False
    assert "mismatch" in (r.error or "").lower()
    assert r.sink_confirmed == 2
    assert r.sink_expected == 3


def test_q5_perf_micro_match_still_valid():
    seen: list[int] = []
    r = pm_bench.ScenarioResult(library="logxide", scenario="file_info")
    pm_bench._timed_gcoff(
        r,
        lambda i: seen.append(i),
        n=3,
        warmup=0,
        flush=lambda: None,
        counter=lambda: len(seen),
        expected=3,
    )
    assert r.ok is True
    assert r.sink_confirmed == 3


# --------------------------------------------------------------------------- #
# Q6 - async accounting / drain / delivery policy
# --------------------------------------------------------------------------- #
def _async_metrics(emitted=10, ack=10, dropped=0, failed=0, in_flight=0):
    return {
        "emitted": emitted,
        "sink_acknowledged": ack,
        "queue_dropped": dropped,
        "delivery_failed": failed,
        "in_flight": in_flight,
    }


def test_q6_async_identity_violation_invalid():
    reason = bhb._async_accounting_failure(
        _async_metrics(emitted=10, ack=4, dropped=0, failed=0, in_flight=6), "block"
    )
    assert reason
    assert "identity" in reason


def test_q6_async_undrained_queue_invalid():
    reason = bhb._async_accounting_failure(
        _async_metrics(emitted=10, ack=10, in_flight=2), "block"
    )
    assert reason
    assert "in_flight" in reason


def test_q6_async_delivery_failure_invalid():
    reason = bhb._async_accounting_failure(
        _async_metrics(emitted=10, ack=9, failed=1), "drop_newest"
    )
    assert reason
    assert "delivery_failed" in reason


def test_q6_async_drop_under_block_policy_invalid():
    reason = bhb._async_accounting_failure(
        _async_metrics(emitted=10, ack=8, dropped=2), "block"
    )
    assert reason


def test_q6_async_accounted_drop_newest_valid():
    assert (
        bhb._async_accounting_failure(_async_metrics(ack=8, dropped=2), "drop_newest")
        == ""
    )
    assert bhb._async_accounting_failure(_async_metrics(ack=10), "block") == ""
    assert (
        bhb._async_accounting_failure(_async_metrics(ack=0, dropped=10), "drop_newest")
        == ""
    )


# --------------------------------------------------------------------------- #
# Q7 - worker exits and skip classification
# --------------------------------------------------------------------------- #
def _fake_worker(tmp_path: Path, result: dict, exit_code: int, stderr: str = "") -> str:
    body = (
        "import json, sys\n"
        f"print('RESULT_JSON:' + json.dumps({result!r}))\n"
        f"sys.stderr.write({stderr!r} + '\\n')\n"
        f"sys.exit({exit_code})\n"
    )
    fake = tmp_path / "fake_worker.py"
    fake.write_text(body)
    return str(fake)


def test_q7_run_worker_rejects_nonzero_exit_with_json(tmp_path):
    fake = _fake_worker(
        tmp_path,
        {
            "library": "fake",
            "scenario": "s",
            "ok": True,
            "skipped": False,
            "sink_confirmed": 5,
            "sink_expected": 5,
        },
        exit_code=3,
        stderr="died after reporting",
    )
    r = _bench_common.run_worker(fake, "fake", "s", 1, 0, timeout=60)
    assert r.ok is False
    assert r.skipped is False
    assert "exit" in (r.error or "").lower()
    # diagnostics from the payload are preserved
    assert r.sink_confirmed == 5


def test_q7_run_worker_nonzero_without_json_is_failure(tmp_path):
    fake = tmp_path / "fake_worker.py"
    fake.write_text("import sys\nsys.stderr.write('boom mid-run\\n')\nsys.exit(2)\n")
    r = _bench_common.run_worker(str(fake), "fake", "s", 1, 0, timeout=60)
    assert r.ok is False
    assert r.skipped is False
    assert "boom mid-run" in (r.error or "")


def test_q7_run_worker_zero_exit_ok_json_still_valid(tmp_path):
    fake = _fake_worker(
        tmp_path,
        {"library": "fake", "scenario": "s", "ok": True, "skipped": False},
        exit_code=0,
    )
    r = _bench_common.run_worker(fake, "fake", "s", 1, 0, timeout=60)
    assert r.ok is True
    assert r.skipped is False


def test_q7_run_worker_zero_exit_skip_json_still_skip(tmp_path):
    fake = _fake_worker(
        tmp_path,
        {"library": "fake", "scenario": "s", "ok": False, "skipped": True},
        exit_code=0,
    )
    r = _bench_common.run_worker(fake, "fake", "s", 1, 0, timeout=60)
    assert r.skipped is True


def test_q7_compare_run_worker_crash_is_failure_not_skip(tmp_path, monkeypatch):
    fake = tmp_path / "fake_worker.py"
    fake.write_text("import sys\nsys.stderr.write('seeded crash\\n')\nsys.exit(1)\n")
    monkeypatch.setattr(cmp_bench, "THIS", str(fake))
    r = cmp_bench._run("logxide", "simple", 5, 60)
    assert r.get("failed") is True
    assert not r.get("skipped")
    assert "seeded crash" in (r.get("reason") or "")


def test_q7_compare_run_failed_payload_is_failure(tmp_path, monkeypatch):
    fake = _fake_worker(
        tmp_path, {"failed": True, "reason": "seeded runtime error"}, exit_code=1
    )
    monkeypatch.setattr(cmp_bench, "THIS", fake)
    r = cmp_bench._run("logxide", "simple", 5, 60)
    assert r.get("failed") is True
    assert not r.get("skipped")


def test_q7_compare_run_missing_dependency_is_skip(tmp_path, monkeypatch):
    fake = _fake_worker(
        tmp_path,
        {"skipped": True, "reason": "No module named picologging"},
        exit_code=0,
    )
    monkeypatch.setattr(cmp_bench, "THIS", fake)
    r = cmp_bench._run("logxide", "simple", 5, 60)
    assert r.get("skipped") is True
    assert not r.get("failed")


def test_q7_real_handlers_run_worker_crash_is_failure_not_skip(tmp_path, monkeypatch):
    fake = tmp_path / "fake_worker.py"
    fake.write_text("import sys\nsys.stderr.write('seeded crash\\n')\nsys.exit(1)\n")
    monkeypatch.setattr(rh_bench, "THIS", str(fake))
    r = rh_bench._run("logxide", "file", 5, 60)
    assert r.get("failed") is True
    assert not r.get("skipped")
    assert "seeded crash" in (r.get("reason") or "")


def test_q7_gil_run_rejects_nonzero_exit_with_json(tmp_path, monkeypatch):
    fake = _fake_worker(tmp_path, {"confirmed": 5, "total_s": 0.5}, exit_code=4)
    monkeypatch.setattr(gil_bench, "THIS", fake)
    with pytest.raises(RuntimeError, match="exit"):
        gil_bench._run("stdlib", 5, 60)


def test_q7_perf_vs_stdlib_run_rejects_nonzero_exit_with_json(tmp_path, monkeypatch):
    fake = _fake_worker(tmp_path, {"confirmed": 5, "total_s": 0.5}, exit_code=4)
    monkeypatch.setattr(pvs_bench, "THIS", fake)
    with pytest.raises(RuntimeError, match="exit"):
        pvs_bench._run("stdlib", "simple", 5, 60)


# --------------------------------------------------------------------------- #
# Q8 - orchestrator exit codes (unit seams with faked worker plumbing)
# --------------------------------------------------------------------------- #
def test_q8_basic_handlers_orchestrator_nonzero_on_failure(monkeypatch):
    def fake_run_worker(
        script, library, scenario, iterations, warmup, extra_args=None, timeout=300.0
    ):
        r = bhb.ScenarioResult(
            library=library, scenario=scenario, iterations=iterations
        )
        if library == "logxide":
            r.ok = False
            r.error = "sink mismatch: confirmed 0 of 10"
        else:
            r.skipped = True
            r.error = "missing library: nope"
        return r

    monkeypatch.setattr(bhb, "run_worker", fake_run_worker)
    monkeypatch.setattr(bhb, "_save", lambda results, args: None)
    ns = argparse.Namespace(
        iterations=1, warmup=0, timeout=30, scenarios=[], libraries=[], output=""
    )
    assert bhb.orchestrator_main(ns) == 1


def test_q8_basic_handlers_orchestrator_zero_on_ok_and_skips(monkeypatch):
    def fake_run_worker(
        script, library, scenario, iterations, warmup, extra_args=None, timeout=300.0
    ):
        r = bhb.ScenarioResult(
            library=library, scenario=scenario, iterations=iterations
        )
        if library in ("logxide", "python"):
            r.ok = True
            r.sink_confirmed = iterations
            r.sink_expected = iterations
        else:
            r.skipped = True
            r.error = "missing library: nope"
        return r

    monkeypatch.setattr(bhb, "run_worker", fake_run_worker)
    monkeypatch.setattr(bhb, "_save", lambda results, args: None)
    ns = argparse.Namespace(
        iterations=1, warmup=0, timeout=30, scenarios=[], libraries=[], output=""
    )
    assert bhb.orchestrator_main(ns) == 0


def test_q8_compare_loggers_nonzero_on_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(
        cmp_bench,
        "_run",
        lambda *a, **k: {"failed": True, "reason": "sink mismatch: confirmed 0 of 1"},
    )
    monkeypatch.setattr(cmp_bench, "THIS", str(tmp_path / "compare_loggers.py"))
    monkeypatch.setattr(
        sys, "argv", ["compare_loggers.py", "-n", "1", "--timeout", "30"]
    )
    assert cmp_bench.main() == 1


def test_q8_compare_loggers_nonzero_on_sink_mismatch(monkeypatch, tmp_path):
    monkeypatch.setattr(
        cmp_bench,
        "_run",
        lambda *a, **k: {"confirmed": 0, "total_s": 0.5, "expected": 1},
    )
    monkeypatch.setattr(cmp_bench, "THIS", str(tmp_path / "compare_loggers.py"))
    monkeypatch.setattr(
        sys, "argv", ["compare_loggers.py", "-n", "1", "--timeout", "30"]
    )
    assert cmp_bench.main() == 1


def test_q8_compare_loggers_zero_on_ok_and_skips(monkeypatch, tmp_path):
    def fake_run(library, scenario, n, timeout):
        if library in ("picologging", "structlog"):
            return {"skipped": True, "reason": "No module named 'picologging'"}
        return {"confirmed": n, "total_s": 0.5, "expected": n}

    monkeypatch.setattr(cmp_bench, "_run", fake_run)
    monkeypatch.setattr(cmp_bench, "THIS", str(tmp_path / "compare_loggers.py"))
    monkeypatch.setattr(
        sys, "argv", ["compare_loggers.py", "-n", "1", "--timeout", "30"]
    )
    assert cmp_bench.main() == 0


def test_q8_real_handlers_nonzero_on_failure(monkeypatch, tmp_path):
    monkeypatch.setattr(
        rh_bench,
        "_run",
        lambda *a, **k: {"failed": True, "reason": "worker exited with code 1"},
    )
    monkeypatch.setattr(
        sys, "argv", ["real_handlers_comparison.py", "-n", "1", "--timeout", "30"]
    )
    assert rh_bench.main() == 1


def test_q8_real_handlers_nonzero_on_sink_mismatch(monkeypatch, tmp_path):
    monkeypatch.setattr(
        rh_bench,
        "_run",
        lambda *a, **k: {"confirmed": 0, "total_s": 0.5, "expected": 1},
    )
    monkeypatch.setattr(
        sys, "argv", ["real_handlers_comparison.py", "-n", "1", "--timeout", "30"]
    )
    assert rh_bench.main() == 1


def test_q8_real_handlers_zero_on_ok_and_skips(monkeypatch, tmp_path):
    def fake_run(library, handler, n, timeout):
        if library in ("picologging", "structlog"):
            return {"skipped": True, "reason": "No module named 'picologging'"}
        return {"confirmed": n, "total_s": 0.5, "expected": n}

    monkeypatch.setattr(rh_bench, "_run", fake_run)
    monkeypatch.setattr(
        sys, "argv", ["real_handlers_comparison.py", "-n", "1", "--timeout", "30"]
    )
    assert rh_bench.main() == 0


def test_q8_perf_vs_stdlib_nonzero_on_sink_mismatch(monkeypatch, tmp_path):
    monkeypatch.setattr(
        pvs_bench, "_run", lambda *a, **k: {"confirmed": 3, "total_s": 0.5}
    )
    monkeypatch.setattr(pvs_bench, "THIS", str(tmp_path / "perf_vs_stdlib.py"))
    monkeypatch.setattr(
        sys, "argv", ["perf_vs_stdlib.py", "-n", "4", "--timeout", "30"]
    )
    assert pvs_bench.main() == 1


def test_q8_perf_vs_stdlib_nonzero_on_worker_failure(monkeypatch, tmp_path):
    def fake_run(library, scenario, n, timeout):
        if library == "logxide":
            raise RuntimeError("worker exited with code 1: seeded")
        return {"confirmed": n, "total_s": 0.5}

    monkeypatch.setattr(pvs_bench, "_run", fake_run)
    monkeypatch.setattr(pvs_bench, "THIS", str(tmp_path / "perf_vs_stdlib.py"))
    monkeypatch.setattr(
        sys, "argv", ["perf_vs_stdlib.py", "-n", "4", "--timeout", "30"]
    )
    assert pvs_bench.main() == 1


def test_q8_perf_vs_stdlib_zero_on_ok(monkeypatch, tmp_path):
    monkeypatch.setattr(
        pvs_bench, "_run", lambda *a, **k: {"confirmed": 4, "total_s": 0.5}
    )
    monkeypatch.setattr(pvs_bench, "THIS", str(tmp_path / "perf_vs_stdlib.py"))
    monkeypatch.setattr(
        sys, "argv", ["perf_vs_stdlib.py", "-n", "4", "--timeout", "30"]
    )
    assert pvs_bench.main() == 0


def test_q8_gil_nonzero_on_sink_mismatch(monkeypatch):
    monkeypatch.setattr(
        gil_bench, "_run", lambda *a, **k: {"confirmed": 4, "total_s": 0.5}
    )
    monkeypatch.setattr(sys, "argv", ["gil_benchmark.py", "-n", "5", "--timeout", "30"])
    assert gil_bench.main() == 1


def test_q8_gil_nonzero_on_worker_failure(monkeypatch):
    def boom(*a, **k):
        raise RuntimeError("worker exited with code 1: seeded")

    monkeypatch.setattr(gil_bench, "_run", boom)
    monkeypatch.setattr(sys, "argv", ["gil_benchmark.py", "-n", "5", "--timeout", "30"])
    assert gil_bench.main() == 1


def test_q8_gil_zero_on_ok(monkeypatch):
    monkeypatch.setattr(
        gil_bench, "_run", lambda *a, **k: {"confirmed": 5, "total_s": 0.5}
    )
    monkeypatch.setattr(sys, "argv", ["gil_benchmark.py", "-n", "5", "--timeout", "30"])
    assert gil_bench.main() == 0


def test_q8_perf_micro_nonzero_on_failure(monkeypatch, tmp_path):
    def fake_run_worker(
        script, library, scenario, iterations, warmup, extra_args=None, timeout=300.0
    ):
        r = pm_bench.ScenarioResult(
            library=library, scenario=scenario, iterations=iterations
        )
        if scenario == "file_info":
            r.ok = False
            r.error = "sink mismatch: confirmed 0 of 1"
        else:
            r.ok = True
            r.sink_confirmed = iterations
            r.sink_expected = iterations
        return r

    monkeypatch.setattr(pm_bench, "run_worker", fake_run_worker)
    monkeypatch.setattr(pm_bench, "_save", lambda results, args: None)
    ns = argparse.Namespace(
        iterations=1, warmup=0, runs=1, threads=2, timeout=30, label="seam"
    )
    assert pm_bench.orchestrator_main(ns) == 1


def test_q8_perf_micro_zero_on_ok(monkeypatch, tmp_path):
    def fake_run_worker(
        script, library, scenario, iterations, warmup, extra_args=None, timeout=300.0
    ):
        r = pm_bench.ScenarioResult(
            library=library, scenario=scenario, iterations=iterations
        )
        r.ok = True
        r.sink_confirmed = iterations
        r.sink_expected = iterations
        return r

    monkeypatch.setattr(pm_bench, "run_worker", fake_run_worker)
    monkeypatch.setattr(pm_bench, "_save", lambda results, args: None)
    ns = argparse.Namespace(
        iterations=1, warmup=0, runs=1, threads=2, timeout=30, label="seam"
    )
    assert pm_bench.orchestrator_main(ns) == 0


# --------------------------------------------------------------------------- #
# Real subprocess CLI controls (actual entry points, tiny deterministic inputs)
# --------------------------------------------------------------------------- #
def _parse_result_json(stdout: str):
    for line in stdout.splitlines():
        if line.startswith("RESULT_JSON:"):
            return json.loads(line[len("RESULT_JSON:") :])
    return None


def _ctl(cmd: str, kind: str):
    return (cmd.split(), kind)


WORKER_CONTROLS = [
    _ctl(
        "basic_handlers_benchmark.py --worker --library python --scenario file"
        " -n 5 -w 1",
        "ok",
    ),
    _ctl(
        "basic_handlers_benchmark.py --worker --library logxide --scenario file"
        " -n 5 -w 1",
        "ok",
    ),
    _ctl(
        "basic_handlers_benchmark.py --worker --library logxide --scenario"
        " http_block -n 5 -w 0",
        "async",
    ),
    _ctl(
        "basic_handlers_benchmark.py --worker --library logxide --scenario"
        " http_drop -n 5 -w 0",
        "async",
    ),
    _ctl("gil_benchmark.py --worker --library stdlib -n 5", "confirmed"),
    _ctl("gil_benchmark.py --worker --library logxide -n 5", "confirmed"),
    _ctl(
        "perf_vs_stdlib.py --worker --library stdlib --scenario simple -n 5",
        "confirmed",
    ),
    _ctl(
        "perf_vs_stdlib.py --worker --library logxide --scenario args -n 5",
        "confirmed",
    ),
    _ctl(
        "compare_loggers.py --worker --library logging --scenario simple -n 5",
        "confirmed",
    ),
    _ctl(
        "compare_loggers.py --worker --library logxide --scenario structured -n 5",
        "confirmed",
    ),
    _ctl(
        "real_handlers_comparison.py --worker --library logxide --handler stream -n 5",
        "confirmed",
    ),
    _ctl(
        "perf_micro.py --worker --library logxide --scenario memory_info -n 5 -w 1",
        "ok",
    ),
]


@pytest.mark.timeout(180)
@pytest.mark.parametrize("argv,kind", WORKER_CONTROLS)
def test_cli_worker_success_control(argv, kind):
    proc = subprocess.run(
        [sys.executable, str(BENCH_DIR / argv[0]), *argv[1:]],
        capture_output=True,
        text=True,
        timeout=SUBPROC_TIMEOUT,
    )
    assert proc.returncode == 0, proc.stderr[-800:]
    payload = _parse_result_json(proc.stdout)
    assert payload is not None, proc.stdout[-500:]
    if kind == "ok":
        assert payload.get("ok") is True and not payload.get("skipped")
        assert payload["sink_confirmed"] == payload["sink_expected"]
    elif kind == "async":
        assert payload.get("ok") is True and not payload.get("skipped")
        assert payload["metrics"]["identity_ok"] is True
        assert payload["metrics"]["in_flight"] == 0
    else:
        assert payload["confirmed"] == payload.get("expected", 5)
        assert not payload.get("failed")
        assert not payload.get("skipped")


def _bench_copy(tmp_path: Path, names, seed=None) -> Path:
    dst = tmp_path / "bench"
    dst.mkdir()
    for name in names:
        shutil.copy2(BENCH_DIR / name, dst / name)
    if seed is not None:
        target, old, new = seed
        p = dst / target
        text = p.read_text()
        assert text.count(old) == 1, "seed anchor not unique"
        p.write_text(text.replace(old, new))
    return dst


SEED_SYNC_MISMATCH = (
    "basic_handlers_benchmark.py",
    "expected = warmup + n\n"
    "        confirmed = wait_until_count(lambda: count_lines(log_file), expected)",
    "expected = warmup + n + 1\n"
    "        confirmed = wait_until_count(lambda: count_lines(log_file), expected)",
)

SEED_COMPARE_CRASH = (
    "compare_loggers.py",
    '    if library == "logxide":\n        from logxide import logxide as lx\n',
    '    if library == "logxide":\n        from logxide import logxide as lx\n'
    '        raise RuntimeError("seeded worker crash")\n',
)


def _run_orchestrator(script: Path, extra_args, timeout_s: int = SUBPROC_TIMEOUT):
    return subprocess.run(
        [sys.executable, str(script), *extra_args],
        capture_output=True,
        text=True,
        timeout=timeout_s,
    )


@pytest.mark.timeout(ORCH_TIMEOUT_MARK)
def test_q8_cli_orchestrator_fails_on_seeded_sink_mismatch(tmp_path):
    dst = _bench_copy(
        tmp_path,
        ["_bench_common.py", "basic_handlers_benchmark.py"],
        seed=SEED_SYNC_MISMATCH,
    )
    proc = _run_orchestrator(
        dst / "basic_handlers_benchmark.py", ["-n", "3", "-w", "1", "--timeout", "120"]
    )
    assert proc.returncode != 0, (
        f"orchestrator exited 0 despite seeded sink mismatch; tail:\n{proc.stdout[-1500:]}"
    )
    assert "sink mismatch" in proc.stdout
    assert "FAILED" in proc.stdout


@pytest.mark.timeout(ORCH_TIMEOUT_MARK)
def test_q8_cli_orchestrator_succeeds_when_all_verified(tmp_path):
    dst = _bench_copy(tmp_path, ["_bench_common.py", "basic_handlers_benchmark.py"])
    proc = _run_orchestrator(
        dst / "basic_handlers_benchmark.py", ["-n", "3", "-w", "1", "--timeout", "120"]
    )
    assert proc.returncode == 0, proc.stdout[-1500:] + proc.stderr[-500:]
    assert "Results saved to" in proc.stdout
    # missing optional libraries are skips, not failures
    assert "SKIPPED" in proc.stdout
    artifacts = list(dst.glob("basic_handlers_benchmark_*.json"))
    assert len(artifacts) == 1
    data = json.loads(artifacts[0].read_text())
    bad = [r for r in data["results"] if not r.get("skipped") and not r.get("ok")]
    assert bad == []


@pytest.mark.timeout(ORCH_TIMEOUT_MARK)
def test_q7_cli_compare_loggers_worker_crash_is_failure_not_skip(tmp_path):
    dst = _bench_copy(
        tmp_path, ["_bench_common.py", "compare_loggers.py"], seed=SEED_COMPARE_CRASH
    )
    proc = _run_orchestrator(
        dst / "compare_loggers.py", ["-n", "3", "--timeout", "120"]
    )
    assert proc.returncode != 0, (
        f"orchestrator exited 0 despite seeded worker crash; tail:\n{proc.stdout[-1500:]}"
    )
    assert "seeded worker crash" in proc.stdout
    assert "FAILED" in proc.stdout
    for line in proc.stdout.splitlines():
        if line.startswith("logxide"):
            assert "SKIPPED" not in line, line


@pytest.mark.timeout(120)
def test_cli_basic_handlers_flag_subset_happy_exit_zero(tmp_path):
    out = tmp_path / "happy.json"
    proc = _run_orchestrator(
        BENCH_DIR / "basic_handlers_benchmark.py",
        [
            "--iterations",
            "4",
            "--warmup",
            "0",
            "--scenarios",
            "file",
            "--libraries",
            "logxide",
            "--output",
            str(out),
        ],
    )
    assert proc.returncode == 0, proc.stdout[-1200:] + proc.stderr[-400:]
    data = json.loads(out.read_text())
    assert [r["scenario"] for r in data["results"]] == ["file"]
    assert all(r["ok"] and not r["skipped"] for r in data["results"])
    assert all(r["sink_confirmed"] == r["sink_expected"] for r in data["results"])


@pytest.mark.timeout(120)
def test_cli_basic_handlers_invalid_library_exit_nonzero_result_not_ok(tmp_path):
    out = tmp_path / "bad.json"
    proc = _run_orchestrator(
        BENCH_DIR / "basic_handlers_benchmark.py",
        [
            "--iterations",
            "4",
            "--warmup",
            "0",
            "--scenarios",
            "file",
            "--libraries",
            "invalid-qa-library",
            "--output",
            str(out),
        ],
    )
    assert proc.returncode != 0, proc.stdout[-1200:]
    assert "FAILED" in proc.stdout
    results = json.loads(out.read_text())["results"]
    assert len(results) == 1
    row = results[0]
    assert row["ok"] is False
    assert row["skipped"] is False
    assert "unknown library" in (row["error"] or "")


@pytest.mark.timeout(60)
def test_cli_basic_handlers_unknown_scenario_rejected_at_gate(tmp_path):
    proc = _run_orchestrator(
        BENCH_DIR / "basic_handlers_benchmark.py",
        [
            "--iterations",
            "4",
            "--warmup",
            "0",
            "--scenarios",
            "bogus",
            "--output",
            str(tmp_path / "x.json"),
        ],
        timeout_s=50,
    )
    assert proc.returncode != 0
    assert "unknown scenario" in proc.stderr + proc.stdout
    assert not (tmp_path / "x.json").exists()


@pytest.mark.timeout(ORCH_TIMEOUT_MARK)
def test_q7_cli_compare_loggers_success_and_skip_boundary(tmp_path):
    dst = _bench_copy(tmp_path, ["_bench_common.py", "compare_loggers.py"])
    proc = _run_orchestrator(
        dst / "compare_loggers.py", ["-n", "3", "--timeout", "120"]
    )
    assert proc.returncode == 0, proc.stdout[-1500:] + proc.stderr[-500:]
    assert "SKIPPED" in proc.stdout  # picologging/structlog absent -> clean skip
    artifacts = list(dst.glob("logger_comparison_file_io_*.json"))
    assert len(artifacts) == 1
    data = json.loads(artifacts[0].read_text())
    for scenario in data["results"].values():
        for row in scenario.values():
            assert row["confirmed"] == row["expected"]
