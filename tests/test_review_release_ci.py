"""Machine-readable release and benchmark workflow regressions."""

import itertools
import re
import shlex
import tomllib
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]


def workflow(name):
    # BaseLoader preserves GitHub's YAML 1.2 `on` key (not a YAML 1.1 bool).
    return yaml.load(
        (ROOT / ".github/workflows" / name).read_text(), Loader=yaml.BaseLoader
    )


def _declared_cpython_versions() -> set[str]:
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    return {
        c.rsplit(" :: ", 1)[1]
        for c in project["project"]["classifiers"]
        if re.fullmatch(r"Programming Language :: Python :: 3\.\d+", c)
    }


@pytest.mark.parametrize(
    "output",
    [
        "benchmark/perf_results/results_20260905.json",
        "benchmark/basic_handlers_benchmark_20260905_120000.json",
    ],
)
def test_q9_benchmark_upload_collects_output(tmp_path, output):
    artifact = tmp_path / output
    artifact.parent.mkdir(parents=True)
    artifact.write_text("{}")
    steps = workflow("benchmark.yml")["jobs"]["benchmark"]["steps"]
    upload = next(
        s for s in steps if s.get("uses", "").startswith("actions/upload-artifact@")
    )
    collected = set()
    for pattern in upload["with"]["path"].splitlines():
        for match in tmp_path.glob(pattern):
            if match.is_dir():
                collected.update(match.rglob("*"))
            else:
                collected.add(match)
    assert artifact in collected


def test_q10_manylinux_covers_declared_cpython_on_every_target():
    declared = _declared_cpython_versions()
    job = workflow("publish.yml")["jobs"]["manylinux"]
    matrix = job["strategy"]["matrix"]
    versions = matrix.get("python-version", [])
    assert set(versions) == declared
    targets = {p["target"] for p in matrix["platform"]}
    assert targets == {"x86_64", "x86", "aarch64", "armv7", "s390x", "ppc64le"}
    assert not matrix.get("exclude")
    build = next(s for s in job["steps"] if s.get("uses") == "PyO3/maturin-action@v1")
    upload = next(
        s
        for s in job["steps"]
        if s.get("uses", "").startswith("actions/upload-artifact@")
    )
    assert build["with"]["manylinux"] == "auto"
    assert build["with"]["target"] == "${{ matrix.platform.target }}"
    names = set()
    for target, version in itertools.product(targets, versions):
        args = shlex.split(
            build["with"]["args"].replace("${{ matrix.python-version }}", version)
        )
        selector = "--interpreter" if "--interpreter" in args else "-i"
        assert args[args.index(selector) + 1] == f"python{version}"
        assert "--find-interpreter" not in args
        assert "--release" in args
        assert args[args.index("--out") + 1] == upload["with"]["path"]
        name = upload["with"]["name"].replace("${{ matrix.platform.target }}", target)
        name = name.replace("${{ matrix.python-version }}", version)
        assert "${{" not in name
        assert name.startswith("wheels-")
        assert name not in names
        names.add(name)


def test_ci_and_native_wheel_jobs_cover_declared_cpython():
    declared = _declared_cpython_versions()
    assert "3.15" in declared

    ci_wf = workflow("ci.yml")
    ci_test_versions = set(
        ci_wf["jobs"]["test"]["strategy"]["matrix"]["python-version"]
    )
    assert ci_test_versions == declared

    ci_build_setup = next(
        s
        for s in ci_wf["jobs"]["build"]["steps"]
        if s.get("uses", "").startswith("actions/setup-python@")
    )
    ci_build_versions = set(ci_build_setup["with"]["python-version"].split())
    assert ci_build_versions == declared

    pub_wf = workflow("publish.yml")
    for job_name in ("windows", "macos"):
        setup_step = next(
            s
            for s in pub_wf["jobs"][job_name]["steps"]
            if s.get("uses", "").startswith("actions/setup-python@")
        )
        installed_versions = set(setup_step["with"]["python-version"].split())
        assert installed_versions == declared, (
            f"publish.yml job '{job_name}' setup-python versions {installed_versions} "
            f"do not match declared classifiers {declared}"
        )
