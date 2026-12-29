"""An early `unknown` model still fails, but its receipt names the upstream error."""
import asyncio
import json

import aiohttp
from aiohttp import web
import pytest

from codex_deepseek import gateway as gateway_module
from codex_deepseek.gateway import Gateway, Store
from codex_deepseek.protocol import MODEL, encode_sse
from test_gateway import fake_upstream
from test_gateway_observed_identity import HEADERS, events_from, no_attestations

CREATED = {"type": "response.created", "response": {
    "id": "gen-loopback", "status": "in_progress", "model": "unknown", "output": []}}
FAILED = {"type": "response.failed", "response": {
    "id": "gen-loopback", "status": "failed", "model": "unknown", "output": [],
    "error": {"code": "server_error", "message": "PRIVATE upstream words"}}}
ERROR = {"type": "error", "code": "rate_limit_exceeded", "message": "PRIVATE upstream words"}
COMPLETED = {"type": "response.completed", "response": {
    "id": "gen-loopback", "status": "completed", "model": "unknown", "output": []}}


async def run(fake_upstream, tmp_path, later, *, hang=False, created=CREATED):
    calls = []

    async def provider(request):
        calls.append(await request.json())
        reply = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await reply.prepare(request)
        for event in [created, *later]:
            await reply.write(event if isinstance(event, bytes) else encode_sse(event))
        if hang:
            await asyncio.sleep(30)
        return reply

    fake_upstream.append(provider)
    store = Store(tmp_path / "state.sqlite")
    try:
        async with Gateway("SYNTHETIC", "LOCAL", store, {}) as gateway, aiohttp.ClientSession() as client:
            async with client.post(f"http://127.0.0.1:{gateway.port}/v1/responses", headers=HEADERS,
                                   json={"model": MODEL, "stream": True}) as reply:
                text = await reply.text()
        status, detail = store.db.execute("SELECT status,detail FROM receipts").fetchone()
        assert len(calls) == 1 and status == "adapter_error" and no_attestations(store)
        # The client sees exactly the failure it saw before this diagnosis existed.
        events = events_from(text)
        assert [event["type"] for event in events] == ["response.failed"]
        assert events[0]["response"]["error"]["message"].startswith("Upstream returned an incompatible model: ")
        assert "PRIVATE" not in text and "PRIVATE" not in detail
        return json.loads(detail)
    finally:
        store.close()


@pytest.mark.parametrize("later,code", [
    ([FAILED], "server_error"),
    ([{"type": "response.in_progress", "response": CREATED["response"]}, FAILED], "server_error"),
    ([ERROR], "rate_limit_exceeded"),
])
async def test_receipt_names_the_upstream_error(fake_upstream, tmp_path, later, code):
    detail = await run(fake_upstream, tmp_path, later)
    assert detail["provider_failure"]["error_code"] == code
    assert detail["provider_failure"]["event_type"] == later[-1]["type"]
    assert detail["upstream_identity_context"]["event_phase"] == "response.created"


@pytest.mark.parametrize("later", [[], [COMPLETED, FAILED], [b"data: {broken\n\n"],
                                   [{"type": "response.in_progress"}] * 20 + [FAILED]])
async def test_missing_cause_keeps_the_original_rejection(fake_upstream, tmp_path, later):
    assert "provider_failure" not in await run(fake_upstream, tmp_path, later)


async def test_silent_upstream_is_bounded(fake_upstream, tmp_path, monkeypatch):
    monkeypatch.setattr(gateway_module, "UPSTREAM_CAUSE_SECONDS", .2)
    async with asyncio.timeout(10):
        assert "provider_failure" not in await run(fake_upstream, tmp_path, [], hang=True)


async def test_a_named_wrong_model_is_not_read_further(fake_upstream, tmp_path):
    created = {**CREATED, "response": {**CREATED["response"], "model": "deepseek/other-model"}}
    assert "provider_failure" not in await run(fake_upstream, tmp_path, [FAILED], created=created)
