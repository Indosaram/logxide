import shlex
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def benchmark_recipe():
    compose = yaml.safe_load((ROOT / "docker-compose.yml").read_text())
    service = compose["services"]["benchmark"]
    shell = shlex.split(service["command"])
    assert shell[:2] == ["bash", "-c"]
    assert len(shell) == 3
    commands = [shlex.split(command) for command in shell[2].split("&&")]
    return service, commands


def test_q13_docker_benchmark_entry_exists():
    service, commands = benchmark_recipe()
    assert service["working_dir"] == "/app"
    assert ".:/app" in service["volumes"]
    assert service["build"] == {
        "context": ".",
        "dockerfile": "Dockerfile",
        "target": "dev",
    }
    interpreter, entrypoint = commands[-1]
    assert interpreter == "python"
    assert (ROOT / entrypoint).is_file(), f"Missing benchmark entrypoint: {entrypoint}"
    assert Path(entrypoint) == Path("benchmark/basic_handlers_benchmark.py")


def test_q13_docker_benchmark_installs_before_running():
    _, commands = benchmark_recipe()
    create, activate, install, _ = commands
    # The dev image supplies python3 + python3-venv, not a versioned binary.
    assert create[:3] == ["python3", "-m", "venv"]
    assert len(create) == 4
    assert activate == ["source", f"{create[3]}/bin/activate"]
    assert install == ["pip", "install", "-e", "."]
