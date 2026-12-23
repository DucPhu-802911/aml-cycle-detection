"""An old sanctions snapshot is announced and never stops anything."""
from datetime import datetime, timezone

import pytest

from api.aml_service import screening

NOW = datetime(2026, 12, 31, 12, tzinfo=timezone.utc)


@pytest.mark.parametrize("built_at, warns", [("2026-12-17T12:00:00Z", False), ("2026-12-16T11:00:00Z", True)])
def test_a_snapshot_unchanged_for_more_than_14_days_is_announced(built_at, warns):
    message = screening.snapshot_age_warning({"built_at": built_at}, NOW)
    assert (message is not None) is warns
    if warns:
        assert "15 days ago (2026-12-16, limit 14)" in message


def test_an_unreadable_manifest_is_a_message_not_an_exception(monkeypatch, tmp_path):
    monkeypatch.setattr(screening, "MANIFEST_PATH", tmp_path / "missing.json")
    assert "could not be read" in screening.snapshot_age_warning()
    health = screening.with_snapshot_age({"status": "ok", "warnings": [], "failing": []})
    assert health["status"] == "warning" and len(health["warnings"]) == 1
