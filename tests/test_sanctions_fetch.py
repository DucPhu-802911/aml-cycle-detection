"""Unit tests for aml_sanctions.fetch using mocked HTTP transport (no network)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import httpx
import pytest

from aml_sanctions.fetch import FetchError, fetch_all, resolve_raw_bundle

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "sanctions"


def _fixture_bytes() -> dict[str, bytes]:
    return {
        "sdn.csv": (FIXTURE_DIR / "sdn.csv").read_bytes(),
        "alt.csv": (FIXTURE_DIR / "alt.csv").read_bytes(),
        "add.csv": (FIXTURE_DIR / "add.csv").read_bytes(),
        "consolidated.xml": (FIXTURE_DIR / "consolidated.xml").read_bytes(),
    }


def _make_mock_client(handler) -> httpx.Client:
    """Mock OFAC/UN servers. Like the real ones, every 200 carries a Last-Modified header (the publication
    day check needs it); handlers that set their own keep it."""

    def with_last_modified(request: httpx.Request) -> httpx.Response:
        resp = handler(request)
        if resp.status_code == 200 and "last-modified" not in resp.headers:
            resp.headers["last-modified"] = "Fri, 18 Dec 2026 16:32:24 GMT"
        return resp

    return httpx.Client(transport=httpx.MockTransport(with_last_modified), follow_redirects=True)


def test_fetch_all_success_writes_files_and_sha256_manifest(tmp_path: Path):
    payloads = _fixture_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        path_lower = request.url.path.lower()
        for fname, content in payloads.items():
            if path_lower.endswith(fname):
                return httpx.Response(
                    200,
                    content=content,
                    headers={"last-modified": "Fri, 18 Dec 2026 16:32:24 GMT"},
                )
        return httpx.Response(404)

    with _make_mock_client(handler) as client:
        manifest = fetch_all(raw_dir=tmp_path, client=client, sleep_fn=lambda _: None)

    assert "fetched_at" in manifest
    assert set(manifest["files"].keys()) == set(payloads.keys())
    resolved = resolve_raw_bundle(tmp_path)
    for fname, expected_bytes in payloads.items():
        saved = resolved[fname]
        assert saved.exists()
        assert saved.read_bytes() == expected_bytes
        expected_sha = hashlib.sha256(expected_bytes).hexdigest()
        assert manifest["files"][fname]["sha256"] == expected_sha
        assert manifest["files"][fname]["size_bytes"] == len(expected_bytes)

    manifest_disk = json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8"))
    assert manifest_disk == manifest


def test_fetch_retries_transient_503_and_succeeds(tmp_path: Path):
    payloads = _fixture_bytes()
    attempts = {"sdn": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        path_lower = request.url.path.lower()
        if path_lower.endswith("sdn.csv"):
            attempts["sdn"] += 1
            if attempts["sdn"] == 1:
                return httpx.Response(503)
            return httpx.Response(200, content=payloads["sdn.csv"])
        for fname, content in payloads.items():
            if path_lower.endswith(fname):
                return httpx.Response(200, content=content)
        return httpx.Response(404)

    with _make_mock_client(handler) as client:
        manifest = fetch_all(raw_dir=tmp_path, client=client, sleep_fn=lambda _: None)

    assert attempts["sdn"] == 2
    assert manifest["files"]["sdn.csv"]["size_bytes"] == len(payloads["sdn.csv"])


def test_fetch_preserves_previous_snapshot_on_network_failure(tmp_path: Path):
    payloads = _fixture_bytes()

    # Seed good previous snapshot
    def ok_handler(request: httpx.Request) -> httpx.Response:
        path_lower = request.url.path.lower()
        for fname, content in payloads.items():
            if path_lower.endswith(fname):
                return httpx.Response(200, content=content)
        return httpx.Response(404)

    with _make_mock_client(ok_handler) as client:
        first_manifest = fetch_all(raw_dir=tmp_path, client=client, sleep_fn=lambda _: None)

    # Second fetch fails on UN XML after OFAC CSVs already downloaded
    def fail_un_handler(request: httpx.Request) -> httpx.Response:
        path_lower = request.url.path.lower()
        if path_lower.endswith("consolidated.xml"):
            return httpx.Response(500)
        for fname, content in payloads.items():
            if path_lower.endswith(fname):
                return httpx.Response(200, content=content + b"\n9999,\"NEW\",-0-,\"CUBA\",-0-,-0-,-0-,-0-,-0-,-0-,-0-,-0-\n")
        return httpx.Response(404)

    with _make_mock_client(fail_un_handler) as client:
        with pytest.raises(FetchError, match="consolidated.xml"):
            fetch_all(raw_dir=tmp_path, client=client, sleep_fn=lambda _: None)

    # Previous snapshot and manifest MUST be completely untouched (atomic all-or-nothing)
    resolved = resolve_raw_bundle(tmp_path)
    for fname, expected_bytes in payloads.items():
        assert resolved[fname].read_bytes() == expected_bytes
    assert json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8")) == first_manifest


def test_fetch_refuses_empty_payload_and_keeps_previous_snapshot(tmp_path: Path):
    payloads = _fixture_bytes()

    def ok_handler(request: httpx.Request) -> httpx.Response:
        path_lower = request.url.path.lower()
        for fname, content in payloads.items():
            if path_lower.endswith(fname):
                return httpx.Response(200, content=content)
        return httpx.Response(404)

    with _make_mock_client(ok_handler) as client:
        first_manifest = fetch_all(raw_dir=tmp_path, client=client, sleep_fn=lambda _: None)

    # Return HTTP 200 with empty body for sdn.csv
    def empty_sdn_handler(request: httpx.Request) -> httpx.Response:
        path_lower = request.url.path.lower()
        if path_lower.endswith("sdn.csv"):
            return httpx.Response(200, content=b"")
        for fname, content in payloads.items():
            if path_lower.endswith(fname):
                return httpx.Response(200, content=content)
        return httpx.Response(404)

    with _make_mock_client(empty_sdn_handler) as client:
        with pytest.raises(FetchError, match="empty"):
            fetch_all(raw_dir=tmp_path, client=client, sleep_fn=lambda _: None)

    resolved = resolve_raw_bundle(tmp_path)
    assert resolved["sdn.csv"].read_bytes() == payloads["sdn.csv"]
    assert json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8")) == first_manifest


def test_fetch_rejects_html_waf_page_and_fails_over_to_fallback(tmp_path: Path):
    """HTTP 200 HTML error/WAF page must fail validation inside retry loop and try fallback URL."""
    payloads = _fixture_bytes()
    seen_urls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url_str = str(request.url)
        seen_urls.append(url_str)
        path_lower = request.url.path.lower()
        if path_lower.endswith("alt.csv"):
            # Primary treasury.gov URL returns HTTP 200 HTML WAF page; fallback returns real CSV
            if "treasury.gov" in request.url.host:
                return httpx.Response(
                    200,
                    content=b"<!DOCTYPE html><html><body>Access Denied WAF</body></html>",
                    headers={"content-type": "text/html"},
                )
            return httpx.Response(200, content=payloads["alt.csv"])
        for fname, content in payloads.items():
            if path_lower.endswith(fname):
                return httpx.Response(200, content=content)
        return httpx.Response(404)

    with _make_mock_client(handler) as client:
        manifest = fetch_all(raw_dir=tmp_path, client=client, sleep_fn=lambda _: None)

    assert any("sanctionslistservice.ofac.treas.gov" in u for u in seen_urls)
    assert manifest["files"]["alt.csv"]["sha256"] == hashlib.sha256(payloads["alt.csv"]).hexdigest()


@pytest.mark.parametrize(
    "bad_name,bad_bytes",
    [
        ("alt.csv", b"\x1a"),
        ("sdn.csv", b"<html><body>Maintenance</body></html>"),
        ("alt.csv", b"1001,only_two_cols\n"),
        ("add.csv", b"1001,100,missing_cols\n"),
        ("sdn.csv", b"1001,\xff\xfeinvalid_utf8," + b",".join([b"-0-"] * 10) + b"\n"),
    ],
)
def test_fetch_rejects_malformed_or_invalid_csv_payloads(
    tmp_path: Path, bad_name: str, bad_bytes: bytes
):
    payloads = _fixture_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        path_lower = request.url.path.lower()
        if path_lower.endswith(bad_name):
            return httpx.Response(200, content=bad_bytes)
        for fname, content in payloads.items():
            if path_lower.endswith(fname):
                return httpx.Response(200, content=content)
        return httpx.Response(404)

    with _make_mock_client(handler) as client:
        with pytest.raises(FetchError):
            fetch_all(raw_dir=tmp_path, client=client, sleep_fn=lambda _: None)


def test_fetch_rejects_unlinked_alt_or_add_keys(tmp_path: Path):
    payloads = _fixture_bytes()
    # alt.csv references ent_num 99999 which does not exist in sdn.csv
    payloads["alt.csv"] = b'99999,10,"aka","ORPHAN ALIAS",-0-\n'

    def handler(request: httpx.Request) -> httpx.Response:
        path_lower = request.url.path.lower()
        for fname, content in payloads.items():
            if path_lower.endswith(fname):
                return httpx.Response(200, content=content)
        return httpx.Response(404)

    with _make_mock_client(handler) as client:
        with pytest.raises(FetchError, match="link"):
            fetch_all(raw_dir=tmp_path, client=client, sleep_fn=lambda _: None)


@pytest.mark.parametrize("shrunk", ["alt.csv", "add.csv"])
def test_fetch_rejects_alias_and_address_drift_before_replacing(tmp_path: Path, shrunk: str):
    payloads = _fixture_bytes()

    def ok_handler(request: httpx.Request) -> httpx.Response:
        path_lower = request.url.path.lower()
        for fname, content in payloads.items():
            if path_lower.endswith(fname):
                return httpx.Response(200, content=content)
        return httpx.Response(404)

    with _make_mock_client(ok_handler) as client:
        first_manifest = fetch_all(raw_dir=tmp_path, client=client, sleep_fn=lambda _: None)

    # Keep one row of the aliases or of the addresses while sdn.csv is unchanged
    shrunk_payloads = dict(payloads)
    lines = payloads[shrunk].decode("utf-8").splitlines()
    assert len(lines) > 2
    shrunk_payloads[shrunk] = (lines[0] + "\n").encode("utf-8")

    def shrunk_handler(request: httpx.Request) -> httpx.Response:
        path_lower = request.url.path.lower()
        for fname, content in shrunk_payloads.items():
            if path_lower.endswith(fname):
                return httpx.Response(200, content=content)
        return httpx.Response(404)

    with _make_mock_client(shrunk_handler) as client:
        with pytest.raises(FetchError, match="drift"):
            fetch_all(raw_dir=tmp_path, client=client, sleep_fn=lambda _: None)

    # Prior manifest must remain completely untouched
    assert json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8")) == first_manifest


def test_fetch_publishes_versioned_release_atomically(tmp_path: Path, monkeypatch):
    from aml_sanctions import fetch as fetch_mod

    payloads = _fixture_bytes()

    def ok_handler(request: httpx.Request) -> httpx.Response:
        path_lower = request.url.path.lower()
        for fname, content in payloads.items():
            if path_lower.endswith(fname):
                return httpx.Response(200, content=content)
        return httpx.Response(404)

    with _make_mock_client(ok_handler) as client:
        first_manifest = fetch_all(raw_dir=tmp_path, client=client, sleep_fn=lambda _: None)

    assert "release_dir" in first_manifest
    resolved = fetch_mod.resolve_raw_bundle(tmp_path)
    for fname, expected in payloads.items():
        assert resolved[fname].read_bytes() == expected

    # Simulate failure right when switching the top-level atomic manifest pointer
    orig_atomic = fetch_mod._atomic_write_bytes

    def fail_pointer(dest: Path, data: bytes) -> None:
        if dest == tmp_path / "manifest.json":
            raise OSError("simulated pointer switch crash")
        orig_atomic(dest, data)

    monkeypatch.setattr(fetch_mod, "_atomic_write_bytes", fail_pointer)

    updated_payloads = dict(payloads)
    updated_payloads["sdn.csv"] = payloads["sdn.csv"].replace(b"HOANG, Minh Quang", b"HOANG, Minh Quang V2")

    def updated_handler(request: httpx.Request) -> httpx.Response:
        path_lower = request.url.path.lower()
        for fname, content in updated_payloads.items():
            if path_lower.endswith(fname):
                return httpx.Response(200, content=content)
        return httpx.Response(404)

    with _make_mock_client(updated_handler) as client:
        with pytest.raises(OSError, match="simulated pointer switch crash"):
            fetch_all(raw_dir=tmp_path, client=client, sleep_fn=lambda _: None)

    # Active bundle MUST still be 100% the first version (no mixed files!)
    assert json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8")) == first_manifest
    resolved_after = fetch_mod.resolve_raw_bundle(tmp_path)
    for fname, expected in payloads.items():
        assert resolved_after[fname].read_bytes() == expected


def test_a_un_file_with_a_title_in_its_first_record_is_not_html(tmp_path: Path):
    """UN records have a legitimate <TITLE> element; only an HTML document is refused."""
    from aml_sanctions.fetch import _validate_payload

    xml = (b'<?xml version="1.0" encoding="utf-8"?><CONSOLIDATED_LIST dateGenerated="2026-12-20"><INDIVIDUALS>'
           b"<INDIVIDUAL><DATAID>1</DATAID><FIRST_NAME>A</FIRST_NAME><TITLE><VALUE>Maulavi</VALUE></TITLE>"
           b"</INDIVIDUAL></INDIVIDUALS><ENTITIES/></CONSOLIDATED_LIST>")
    assert _validate_payload("consolidated.xml", xml)["xml_individuals"] == 1
    for html in (b"<!DOCTYPE html><html><head><title>Blocked</title></head></html>",
                 b"<html><head><title>Blocked</title></head></html>"):
        with pytest.raises(FetchError, match="HTML"):
            _validate_payload("consolidated.xml", html)
    with pytest.raises(FetchError, match="HTML"):
        _validate_payload("consolidated.xml", xml, content_type="text/html")
