import json
import tomllib
from pathlib import Path

import yaml
from packaging.requirements import Requirement

ROOT = Path(__file__).resolve().parents[1]


def test_ruff_version_is_consistent():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    precommit = yaml.safe_load((ROOT / ".pre-commit-config.yaml").read_text())
    ruff = next(p for p in lock["package"] if p["name"] == "ruff")
    requirement = next(
        Requirement(dep)
        for dep in project["project"]["optional-dependencies"]["dev"]
        if Requirement(dep).name == "ruff"
    )
    hook = next(
        repo
        for repo in precommit["repos"]
        if repo["repo"] == "https://github.com/astral-sh/ruff-pre-commit"
    )
    assert ruff["version"] == "0.12.3"
    assert str(requirement.specifier) == f"=={ruff['version']}"
    assert hook["rev"] == f"v{ruff['version']}"


def test_editable_metadata_matches_release():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    lock = tomllib.loads((ROOT / "uv.lock").read_text())
    package = next(p for p in lock["package"] if p["name"] == "logxide")
    assert package["source"] == {"editable": "."}
    assert package["version"] == project["project"]["version"]
    assert lock["requires-python"] == project["project"]["requires-python"]


def test_pyright_interpreter_configuration():
    project = tomllib.loads((ROOT / "pyproject.toml").read_text())
    config = json.loads((ROOT / "pyrightconfig.json").read_text())
    for settings in (config, project["tool"]["pyright"]):
        assert settings["pythonVersion"] == "3.12"
        assert not {"venv", "venvPath", "autoSearchPaths"} & settings.keys()
    assert project["project"]["requires-python"] == ">=3.12"
    assert project["tool"]["ruff"]["target-version"] == "py312"
