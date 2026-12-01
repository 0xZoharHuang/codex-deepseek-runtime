"""Diagnostic trace faults are isolated from the provider and native receipts."""

from contextlib import asynccontextmanager, closing
import errno
import json
import logging

import aiohttp
from aiohttp import web
import pytest

from codex_deepseek import gateway as module
from codex_deepseek.gateway import Gateway, Store
from codex_deepseek.protocol import MODEL
from test_gateway import fake_upstream
from test_native_peer_trace import delivered, fixture as peer_request, load_native_peer_evidence


AUTH = {"Authorization": "Bearer LOCAL"}
PROVIDER_KEY = "SYNTHETIC-PROVIDER-KEY"
PRIVATE_FAULT = "SYNTHETIC-PRIVATE-TRACE-DIAGNOSTIC"
REQUEST = {"model": MODEL, "input": "Owned trace fault fixture", "stream": False}
RESULT = {"id": "resp_trace_fixture", "status": "completed", "output": []}


def fault_on_trace_write(monkeypatch, suffix):
    writes = []
    original = module.private_write

    def write(path, data):
        if path.name.endswith(suffix):
            writes.append(path)
            raise OSError(errno.ENOSPC, PRIVATE_FAULT)
        return original(path, data)

    monkeypatch.setattr(module, "private_write", write)
    return writes


@asynccontextmanager
async def request_gateway(tmp_path, trace_source):
    with closing(Store(tmp_path / "state.sqlite")) as store:
        async with Gateway(PROVIDER_KEY, "LOCAL", store, {}, trace_source=trace_source) as gateway:
            async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=10)) as client:
                url = f"http://127.0.0.1:{gateway.port}/v1/responses"
                yield client, url, store


def receipt(store):
    return store.db.execute("SELECT status, upstream_status, response_id, detail FROM receipts").fetchone()


@pytest.mark.parametrize("source_error", ["read-error", "invalid-type", "existing-file"])
async def test_bad_trace_source_still_delivers_provider_response(
    fake_upstream, tmp_path, caplog, source_error,
):
    outbound = []
    trace_path = tmp_path / "trace"
    if source_error == "existing-file":
        trace_path.write_bytes(b"preserve existing file")

    def trace_source():
        if source_error == "read-error":
            raise OSError(errno.EIO, PRIVATE_FAULT)
        if source_error == "invalid-type":
            return [PRIVATE_FAULT]
        return str(trace_path)

    async def provider(request):
        outbound.append(await request.json())
        return web.json_response(RESULT)

    fake_upstream.append(provider)
    with caplog.at_level(logging.WARNING):
        async with request_gateway(tmp_path, trace_source) as (client, url, store):
            async with client.post(url, json=REQUEST, headers=AUTH) as response:
                assert response.status == 200
                received = await response.json()
                assert received["id"] == RESULT["id"] and received["status"] == "completed"
                assert response.headers["X-Adapter-Request-Id"]
            assert receipt(store) == ("completed", 200, RESULT["id"], None)
    assert len(outbound) == 1
    assert PRIVATE_FAULT not in caplog.text and PROVIDER_KEY not in caplog.text
    if source_error == "existing-file":
        assert trace_path.read_bytes() == b"preserve existing file"


@pytest.mark.parametrize("suffix", ["-request.json", "-native-client-metadata.json", "-network.json"])
async def test_optional_trace_writer_does_not_block_peer_request(
    fake_upstream, tmp_path, monkeypatch, caplog, suffix,
):
    watches = fault_on_trace_write(monkeypatch, suffix)
    trace_path = tmp_path / "trace"
    peer, inbound, prepared, _, fixture_records = peer_request()
    assert delivered(peer, prepared, fixture_records), "The peer fixture is a qualified positive control"
    outbound = []

    async def provider(request):
        assert "x-codex-turn-metadata" not in request.headers
        outbound.append(await request.json())
        return web.json_response(RESULT)

    fake_upstream.append(provider)
    with caplog.at_level(logging.WARNING):
        async with request_gateway(tmp_path, lambda: str(trace_path)) as (client, url, store):
            async with client.post(url, json=inbound, headers=AUTH) as response:
                assert response.status == 200
                assert (await response.json())["status"] == "completed"
                request_id = response.headers["X-Adapter-Request-Id"]
            assert receipt(store) == ("completed", 200, RESULT["id"], None)
    assert outbound == [prepared], "A trace fault must never alter the provider payload"
    assert watches == [trace_path / (request_id + suffix)]
    assert not watches[0].exists()
    assert PRIVATE_FAULT not in caplog.text and PROVIDER_KEY not in caplog.text
    evidence = load_native_peer_evidence(trace_path)
    if suffix == "-network.json":
        assert delivered(peer, prepared, evidence)
    else:
        assert not delivered(peer, prepared, evidence)


async def test_error_trace_failure_preserves_429_wire_and_terminal_receipt(
    fake_upstream, tmp_path, monkeypatch, caplog,
):
    writes = fault_on_trace_write(monkeypatch, "-error.json")
    body = {"error": {"code": 429, "type": "rate_limit_error", "message": "try later"}}
    forwarded = []

    async def provider(request):
        forwarded.append(await request.json())
        return web.json_response(body, status=429, headers={"Retry-After": "7", "X-Request-Id": "fixture-429"})

    fake_upstream.append(provider)
    with caplog.at_level(logging.WARNING):
        async with request_gateway(tmp_path, lambda: str(tmp_path / "trace")) as (client, url, store):
            async with client.post(url, json=REQUEST, headers=AUTH) as response:
                forwarded_body = await response.json()
                assert response.status == 429
                assert response.headers["Retry-After"] == "7"
                assert response.headers["X-Request-Id"] == "fixture-429"
                request_id = response.headers["X-Adapter-Request-Id"]
                assert forwarded_body == body
            status, upstream, response_id, detail = receipt(store)
            assert (status, upstream, response_id) == ("upstream_error", 429, None)
            assert json.loads(detail) == {
                "schema": 1, "event_type": "upstream.http_error", "body_status": "json",
                "error_code": 429, "error_type": "rate_limit_error",
            }
    assert len(forwarded) == 1
    assert writes == [tmp_path / "trace" / (request_id + "-error.json")]
    assert PRIVATE_FAULT not in caplog.text and PROVIDER_KEY not in caplog.text


async def streaming_provider(request):
    await request.json()
    events = [
        {"type": "response.created", "response": {**RESULT, "status": "in_progress"}},
        {"type": "response.completed", "response": RESULT},
    ]
    return web.Response(
        text="".join("data: " + json.dumps(event) + "\n\n" for event in events),
        content_type="text/event-stream",
    )


async def test_stream_trace_failure_keeps_completion_and_response_id(
    fake_upstream, tmp_path, monkeypatch, caplog,
):
    writes = fault_on_trace_write(monkeypatch, "-upstream-events.jsonl")
    fake_upstream.append(streaming_provider)
    with caplog.at_level(logging.WARNING):
        async with request_gateway(tmp_path, lambda: str(tmp_path / "trace")) as (client, url, store):
            async with client.post(url, json={**REQUEST, "stream": True}, headers=AUTH) as response:
                assert response.status == 200
                events = [
                    json.loads(line.removeprefix("data: "))
                    for line in (await response.text()).splitlines()
                    if line.startswith("data: ")
                ]
                request_id = response.headers["X-Adapter-Request-Id"]
                assert [event["type"] for event in events][-1] == "response.completed"
                assert all(event["type"] != "response.failed" for event in events)
            assert receipt(store) == ("completed", 200, RESULT["id"], None)
    assert writes == [tmp_path / "trace" / (request_id + "-upstream-events.jsonl")]
    assert PRIVATE_FAULT not in caplog.text and PROVIDER_KEY not in caplog.text


async def test_delivery_trace_failure_keeps_native_disconnect_outcome(
    fake_upstream, tmp_path, monkeypatch, caplog,
):
    writes = fault_on_trace_write(monkeypatch, "-delivery.json")
    original_write = web.StreamResponse.write

    async def write(response, data):
        if "X-Adapter-Request-Id" in response.headers:
            raise ConnectionResetError("Synthetic native stream disconnected")
        return await original_write(response, data)

    monkeypatch.setattr(web.StreamResponse, "write", write)
    fake_upstream.append(streaming_provider)
    with caplog.at_level(logging.WARNING):
        async with request_gateway(tmp_path, lambda: str(tmp_path / "trace")) as (client, url, store):
            async with client.post(url, json={**REQUEST, "stream": True}, headers=AUTH) as response:
                assert response.status == 200
                assert await response.read() == b""
                request_id = response.headers["X-Adapter-Request-Id"]
            status, upstream, response_id, detail = receipt(store)
            assert (status, upstream, response_id) == ("cancelled", 200, RESULT["id"])
            assert detail == (
                "Downstream response disconnected during write; delivery outcome unknown"
            )
    assert writes == [tmp_path / "trace" / (request_id + "-delivery.json")]
    assert PRIVATE_FAULT not in caplog.text and PROVIDER_KEY not in caplog.text
