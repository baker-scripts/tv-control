import re
import tomllib
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]


def minor(version: str) -> tuple[int, int]:
    m = re.search(r"(\d+)\.(\d+)", version)
    assert m, version
    return int(m.group(1)), int(m.group(2))


def mypy_covers_requires_python(cfg: dict[str, object]) -> bool:
    project = cfg["project"]
    tool = cfg["tool"]
    assert isinstance(project, dict) and isinstance(tool, dict)
    floor = minor(project["requires-python"])
    return minor(tool["mypy"]["python_version"]) >= floor


def test_mypy_python_version_covers_requires_python() -> None:
    cfg = tomllib.loads((ROOT / "pyproject.toml").read_text())
    assert mypy_covers_requires_python(cfg)


def test_older_mypy_python_version_is_rejected() -> None:
    cfg = {
        "project": {"requires-python": ">=3.15.3"},
        "tool": {"mypy": {"python_version": "3.13"}},
    }
    assert not mypy_covers_requires_python(cfg)
