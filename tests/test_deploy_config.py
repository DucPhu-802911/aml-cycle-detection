"""Render and the workflow that keeps the API awake must agree on which changes deploy the API."""
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]


def _ignored():
    services = yaml.safe_load((ROOT / "render.yaml").read_text(encoding="utf-8"))["services"]
    return next(s for s in services if s["name"] == "aml-cycle-api")["buildFilter"]["ignoredPaths"]


def test_the_two_path_lists_are_the_same():
    workflow = yaml.safe_load((ROOT / ".github/workflows/deploy_awake.yml").read_text(encoding="utf-8"))
    assert workflow[True]["push"]["paths-ignore"] == _ignored()  # YAML reads the key `on` as True


def test_nothing_the_api_uses_is_ignored():
    ignored = {p.split("/")[0] for p in _ignored()}
    assert not ignored & {"api", "aml_detection", "aml_sanctions", "pipeline", "config", "data", "render.yaml"}
