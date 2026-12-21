"""Unit tests for aml_sanctions.fetch using mocked HTTP transport (no network)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import httpx
import pytest

from aml_sanctions.fetch import FetchError, fetch_all

FIXTURE_DIR = Path(__file__).resolve().parent / "fixtures" / "sanctions"


def _fixture_bytes() -> dict[str, bytes]:
    return {
        "sdn.csv": (FIXTURE_DIR / "sdn.csv").read_bytes(),
        "alt.csv": (FIXTURE_DIR / "alt.csv").read_bytes(),
        "add.csv": (FIXTURE_DIR / "add.csv").read_bytes(),
        "consolidated.xml": (FIXTURE_DIR / "consolidated.xml").read_bytes(),
    }


def _make_mock_client(handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), follow_redirects=True)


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
    for fname, expected_bytes in payloads.items():
        saved = tmp_path / fname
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
    for fname, expected_bytes in payloads.items():
        assert (tmp_path / fname).read_bytes() == expected_bytes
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

    assert (tmp_path / "sdn.csv").read_bytes() == payloads["sdn.csv"]
    assert json.loads((tmp_path / "manifest.json").read_text(encoding="utf-8")) == first_manifest
