"""Keep the public documentation and deployment inputs in sync with the app."""
from __future__ import annotations

import json
import re
import tomllib
from pathlib import Path

import pytest

from app.config import Settings


ROOT = Path(__file__).resolve().parents[2]
DOCS = ROOT / "website/docs"


def _read(relative_path: str) -> str:
    return (ROOT / relative_path).read_text(encoding="utf-8")


def _route(method: str, path: str) -> str:
    return method + " " + re.sub(r"\{[^}]+}", "{}", path)


@pytest.mark.parametrize("locale", ["en", "zh"])
def test_documented_api_matches_registered_routes(locale):
    from app.main import app

    reference = DOCS / ("zh" if locale == "zh" else "") / "reference/api.md"
    rows = re.findall(r"^\| `([A-Z]+) (/api/[^`]+)` \|", reference.read_text(encoding="utf-8"), re.M)
    documented = {_route(method, path) for method, path in rows}
    registered = {
        _route(method.upper(), path)
        for path, operations in app.openapi()["paths"].items() if path.startswith("/api/")
        for method in operations if method in {"get", "post", "put", "delete", "patch", "head", "options", "trace"}
    }
    assert len(rows) == len(documented), "Duplicate API reference entries"
    assert documented == registered


def test_configuration_example_matches_all_defaults():
    defaults = Settings().model_dump()
    example = _read("config.example.toml")
    values = tomllib.loads(example)
    # TOML has no null literal. An omitted temperature means the model chooses it.
    assert defaults["localization"].pop("volc_llm_temperature") is None
    assert "# volc_llm_temperature =" in example
    assert values == defaults
    for locale in ("", "zh/"):
        reference = _read(f"website/docs/{locale}reference/configuration.md")
        for section, fields in Settings().model_dump().items():
            for name in fields:
                label = name if section in {"upload", "localization"} else f"{section}.{name}"
                assert f"`{label}`" in reference, (locale, section, name)


def test_release_version_matches_runtime_packages_and_locks():
    from app.main import app

    version = tomllib.loads(_read("backend/pyproject.toml"))["project"]["version"]
    packages = tomllib.loads(_read("backend/uv.lock"))["package"]
    assert next(package for package in packages if package["name"] == "vidharbor")["version"] == version
    assert app.version == version
    for package in ("frontend", "website"):
        assert json.loads(_read(f"{package}/package.json"))["version"] == version
        lock = json.loads(_read(f"{package}/package-lock.json"))
        assert lock["version"] == lock["packages"][""]["version"] == version
