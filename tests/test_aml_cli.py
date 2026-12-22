"""CLI-level tests for scripts/aml_onboard.py and scripts/aml_replay_demo.py (no database, no network)."""
from __future__ import annotations

import json
import uuid
from datetime import datetime, timedelta, timezone

import httpx
import pytest

from api.aml_service.ingest import MAX_BATCH_ROWS
from scripts import aml_onboard, aml_replay_demo


class FakeRepo:
    def __init__(self, fail_on: str | None = None):
        self.calls: list[tuple[str, dict]] = []
        self.fail_on = fail_on
        self.tenant_id = str(uuid.uuid4())

    def call(self, fn: str, args: dict):
        self.calls.append((fn, args))
        if fn == self.fail_on:
            raise RuntimeError(f"{fn} is down")
        if fn == "aml_create_tenant":
            return self.tenant_id
        return None


@pytest.fixture()
def fake_repo(monkeypatch):
    def install(fail_on: str | None = None) -> FakeRepo:
        repo = FakeRepo(fail_on)
        monkeypatch.setattr(aml_onboard, "get_repo", lambda: repo)
        return repo
    return install


# -- aml_onboard.main --------------------------------------------------------------------------------
@pytest.mark.parametrize("member", ["not-a-uuid:analyst", f"{uuid.uuid4()}:owner", f"{uuid.uuid4()}"])
def test_onboard_rejects_a_bad_member_before_any_write(fake_repo, capsys, member):
    repo = fake_repo()
    with pytest.raises(SystemExit) as exc:
        aml_onboard.main(["--tenant", "NeoViet360", "--member", member])
    assert exc.value.code == 2
    assert "member must be <user-uuid>:analyst|reviewer|admin" in capsys.readouterr().err
    assert repo.calls == []


@pytest.mark.parametrize("argv, message", [
    (["--tenant", "NeoViet360", "--currency", "vnd"], "ISO 4217"),
    (["--tenant", "   "], "1 to 120 characters"),
    (["--tenant", "x", "--tenant-id", "nope"], "badly formed"),
])
def test_onboard_reports_invalid_input_as_a_usage_error(fake_repo, capsys, argv, message):
    repo = fake_repo()
    with pytest.raises(SystemExit) as exc:
        aml_onboard.main(argv)
    assert exc.value.code == 2
    assert message in capsys.readouterr().err
    assert repo.calls == []


def test_onboard_success_prints_the_key_once_and_writes_members_before_the_key(fake_repo, capsys):
    repo = fake_repo()
    user = str(uuid.uuid4())
    assert aml_onboard.main(["--tenant", " NeoViet360 ", "--member", f"{user}:reviewer"]) == 0
    out = capsys.readouterr().out
    assert f"tenant_id: {repo.tenant_id}" in out and f"member: {user} as reviewer" in out
    key_line = next(line for line in out.splitlines() if line.startswith("api_key"))
    assert key_line.split(": ")[-1].startswith("amlk_")
    assert [fn for fn, _ in repo.calls] == ["aml_create_tenant", "aml_add_member", "aml_create_api_key"]
    assert repo.calls[0][1]["p_name"] == "NeoViet360"


def test_onboard_failure_after_the_tenant_exists_names_it_on_stderr(fake_repo, capsys):
    repo = fake_repo(fail_on="aml_add_member")
    assert aml_onboard.main(["--tenant", "NeoViet360", "--member", f"{uuid.uuid4()}:analyst"]) == 1
    captured = capsys.readouterr()
    assert "api_key" not in captured.out
    assert "onboarding stopped: RuntimeError: aml_add_member is down" in captured.err
    assert f"rerun with --tenant-id {repo.tenant_id}" in captured.err
    assert "aml_create_api_key" not in [fn for fn, _ in repo.calls]


def test_onboard_failure_creating_the_tenant_is_a_clean_error(fake_repo, capsys):
    fake_repo(fail_on="aml_create_tenant")
    assert aml_onboard.main(["--tenant", "NeoViet360"]) == 1
    err = capsys.readouterr().err
    assert "onboarding stopped: RuntimeError: aml_create_tenant is down" in err
    assert "no tenant was created" in err and "--tenant-id None" not in err


# -- aml_replay_demo.main ----------------------------------------------------------------------------
@pytest.fixture()
def no_data(monkeypatch):
    def boom(*_a, **_k):
        raise AssertionError("argument errors must stop the replay before any data is read")
    monkeypatch.setattr(aml_replay_demo, "load_rows", boom)


def _replay_argv(*extra: str) -> list[str]:
    return ["--api", "http://aml.test", "--key", "amlk_test_x", *extra]


@pytest.mark.parametrize("extra, message", [
    (["--anchor", "2026-12-01T03:00:00"], "needs a UTC offset"),
    (["--anchor", (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()], "must not be in the future"),
    (["--anchor", "yesterday"], "not an ISO 8601 time"),
    (["--batch-size", "0"], "--batch-size must be between 1 and"),
    (["--batch-size", str(MAX_BATCH_ROWS + 1)], "--batch-size must be between 1 and"),
])
def test_replay_rejects_bad_arguments(no_data, capsys, extra, message):
    with pytest.raises(SystemExit) as exc:
        aml_replay_demo.main(_replay_argv(*extra))
    assert exc.value.code == 2
    assert message in capsys.readouterr().err


def test_replay_reports_the_two_skip_reasons_separately(monkeypatch, capsys):
    raw = [
        {"tx_id": 1, "ts": "2022-09-01 00:00", "src": "A", "dst": "B", "amount_paid": 10.0,
         "currency_paid": "US Dollar", "amount_received": 10.0, "currency_received": "US Dollar",
         "payment_format": "ACH"},
        {"tx_id": 2, "ts": "2022-09-01 00:05", "src": "A", "dst": "C", "amount_paid": 10.0,
         "currency_paid": "Atlantean Drachma", "amount_received": 10.0, "currency_received": "US Dollar",
         "payment_format": "ACH"},
        {"tx_id": 3, "ts": "2022-09-01 00:10", "src": "A", "dst": "D", "amount_paid": 0.00001,
         "currency_paid": "Bitcoin", "amount_received": 0.00001, "currency_received": "Bitcoin",
         "payment_format": "Bitcoin"},
    ]
    monkeypatch.setattr(aml_replay_demo, "load_rows", lambda limit, offset=0: raw)
    sent: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content)
        sent.extend(body["transactions"])
        n = len(body["transactions"])
        return httpx.Response(201, json={"inserted": n, "duplicates": [], "conflicts": [], "scored": n,
                                         "alerts_created": 0})

    real_client = httpx.Client
    monkeypatch.setattr(httpx, "Client", lambda **kw: real_client(transport=httpx.MockTransport(handler), **kw))
    anchor = "2026-12-01T03:00:00+00:00"
    assert aml_replay_demo.main(_replay_argv("--anchor", anchor)) == 0
    out = json.loads(capsys.readouterr().out)
    assert out["anchor"] == anchor
    assert out["skipped_no_reference_rate"] == 1 and out["skipped_rounds_to_zero"] == 1
    assert out["inserted"] == 1 and [r["external_id"] for r in sent] == ["hi-small-1"]
