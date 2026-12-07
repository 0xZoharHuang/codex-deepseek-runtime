"""A failed provider stream cannot publish model items to the native caller."""

import asyncio
import json

import aiohttp
from aiohttp import web
import pytest

from codex_deepseek import gateway as gateway_module
from codex_deepseek.gateway import Gateway
from codex_deepseek.protocol import Events, MODEL, encode_sse
from codex_deepseek.state import Store
from test_gateway import fake_upstream


REASONING = {
    "type": "reasoning",
    "id": "reasoning_fixture",
    "summary": [],
    "content": [{"type": "reasoning_text", "text": "isolated fixture reasoning"}],
}
COMMAND = {
    "type": "function_call",
    "id": "tool_fixture",
    "call_id": "call_fixture",
    "name": "fixture",
    "arguments": "{}",
    "status": "completed",
}
REQUEST = {
    "model": MODEL,
    "input": [{"type": "message", "role": "user", "content": "fixture"}],
    "tools": [
        {"type": "function", "name": "fixture", "parameters": {"type": "object"}},
        {"type": "web_search"},
    ],
    "reasoning": {"effort": "max"},
    "stream": True,
}
USAGE = {"input_tokens": 9, "output_tokens": 5, "total_tokens": 14}
ERROR = {"code": "server_error", "message": "fixture upstream failure"}
HTTP_ERROR = b'{"error":{"code":502,"message":"fixture bad gateway"}}'
AUTH = {"Authorization": "Bearer LOCAL"}


def response_event(status, output, *, response_id="response_fixture", **extra):
    return {
        "type": "response." + status,
        "response": {"id": response_id, "status": status, "output": output, **extra},
    }


def item_event(suffix, index, item):
    return {"type": "response.output_item." + suffix, "output_index": index, "item": item}


def events_in(wire):
    return [json.loads(line[6:]) for line in wire.splitlines() if line.startswith(b"data: ")]


@pytest.mark.parametrize(
    "case,receipt_status,terminal_type",
    [
        ("server_error", "failed", "response.failed"),
        ("generic_error", "failed", "response.failed"),
        ("undeclared_tool", "adapter_error", "response.failed"),
        ("transport_eof", "adapter_error", "response.failed"),
        ("incomplete", "incomplete", "response.incomplete"),
        ("interrupted", "incomplete", "response.incomplete"),
        ("cancelled", "cancelled", None),
        ("completed", "completed", "response.completed"),
        ("completed_progress", "completed", "response.completed"),
    ],
)
async def test_stream_publishes_only_completed_output(
    fake_upstream, monkeypatch, tmp_path, case, receipt_status, terminal_type
):
    payloads = []
    tail_processed = asyncio.Event()
    upstream_closed = asyncio.Event()
    allow_terminal = asyncio.Event()
    first_handler_closed = asyncio.Event()
    prefix = [
        {"type": "response.created", "response": {"id": "response_fixture", "status": "in_progress"}},
        item_event("added", 0, {**REASONING, "content": []}),
        {"type": "response.reasoning_text.delta", "item_id": REASONING["id"],
         "output_index": 0, "content_index": 0, "delta": REASONING["content"][0]["text"]},
    ]
    tail = [
        item_event("done", 0, REASONING),
        item_event("added", 1, {**COMMAND, "arguments": "", "status": "in_progress"}),
        {"type": "response.function_call_arguments.delta", "item_id": COMMAND["id"],
         "output_index": 1, "delta": "{}"},
        item_event("done", 1, COMMAND),
    ]
    output = [REASONING, COMMAND]
    complete = response_event("completed", output, usage=USAGE)
    completion = receipt_status == "completed"
    progress_fixture = case == "completed_progress"
    if progress_fixture:
        monkeypatch.setattr(gateway_module, "BUFFERED_PROGRESS_INTERVAL", 0)
    transform = Events.transform

    def observe_tail(self, event):
        result = transform(self, event)
        if event == tail[-1]:
            tail_processed.set()
        return result

    monkeypatch.setattr(Events, "transform", observe_tail)

    class ObservedGateway(Gateway):
        async def responses(self, request):
            try:
                return await super().responses(request)
            finally:
                first_handler_closed.set()

    async def provider(request):
        payloads.append(await request.json())
        if len(payloads) != 1:
            return web.Response(
                body=encode_sse(response_event("completed", [], response_id="retry_fixture")),
                content_type="text/event-stream",
            )
        stream = web.StreamResponse(headers={"Content-Type": "text/event-stream"})
        await stream.prepare(request)
        try:
            for event in prefix + tail:
                await stream.write(encode_sse(event))
            await allow_terminal.wait()
            terminal = None
            if case == "server_error":
                terminal = response_event("failed", output, usage=USAGE, error=ERROR)
            elif case == "generic_error":
                terminal = {"type": "error", **ERROR}
            elif case == "undeclared_tool":
                terminal = item_event("added", 2, {
                    **COMMAND, "id": "undeclared_item", "call_id": "undeclared_call", "name": "undeclared",
                })
            elif case in {"incomplete", "interrupted"}:
                terminal = response_event("incomplete", output, usage=USAGE, incomplete_details={
                    "reason": "max_output_tokens" if case == "incomplete" else "interrupted",
                })
            elif completion:
                terminal = complete
            if terminal:
                await stream.write(encode_sse(terminal))
            if completion:
                # Ordinary completion must release items without waiting for upstream EOF.
                await asyncio.Event().wait()
            await stream.write_eof()
            return stream
        finally:
            upstream_closed.set()

    fake_upstream.append(provider)
    store = Store(tmp_path / "adapter.sqlite")
    try:
        async with ObservedGateway("SYNTHETIC", "LOCAL", store, {}) as gateway:
            url = f"http://127.0.0.1:{gateway.port}/v1/responses"
            async with aiohttp.ClientSession(trust_env=False) as client, asyncio.timeout(8):
                async with client.post(url, json=REQUEST, headers=AUTH) as reply:
                    assert reply.status == 200
                    observed_prefix = b"".join([
                        await reply.content.readuntil(b"\n\n") for _ in prefix
                    ])
                    assert observed_prefix == b"".join([
                        encode_sse({**event, "sequence_number": index})
                        for index, event in enumerate(prefix)
                    ])
                    await tail_processed.wait()
                    if progress_fixture:
                        # The accelerated active-tail timer can emit a no-op,
                        # but still cannot expose tool previews or completions.
                        progress_count = 0
                        for _ in range(len(tail) + 1):
                            try:
                                progress = await asyncio.wait_for(reply.content.readuntil(b"\n\n"), 0.1)
                            except TimeoutError:
                                break
                            assert events_in(progress) == [{"type": "response.in_progress"}]
                            progress_count += 1
                        assert 0 < progress_count <= len(tail)
                    else:
                        with pytest.raises(TimeoutError):
                            await asyncio.wait_for(reply.content.readuntil(b"\n\n"), 0.1)
                    if case == "cancelled":
                        reply.close()
                        observed_wire = observed_prefix
                    else:
                        allow_terminal.set()
                        observed_wire = observed_prefix + await reply.read()
                await first_handler_closed.wait()
                await upstream_closed.wait()
                observed = events_in(observed_wire)
                done = [event["item"] for event in observed if event["type"] == "response.output_item.done"]
                if completion:
                    expected = prefix + tail + [complete]
                    assert observed_wire == b"".join(
                        encode_sse({**event, "sequence_number": index}) for index, event in enumerate(expected)
                    )
                    assert done == output
                elif terminal_type is None:
                    assert len(observed) == len(prefix) and not done
                else:
                    assert [event["type"] for event in observed] == [
                        *[event["type"] for event in prefix], terminal_type,
                    ]
                    final = observed[-1]["response"]
                    assert final["output"] == [] and final["id"] == "response_fixture"
                    if case in {"server_error", "generic_error"}:
                        assert {key: final["error"][key] for key in ERROR} == ERROR
                        if case == "server_error":
                            assert final["usage"] == USAGE
                    elif case in {"incomplete", "interrupted"}:
                        reason = "max_output_tokens" if case == "incomplete" else "interrupted"
                        assert final["incomplete_details"] == {"reason": reason} and final["usage"] == USAGE
                    assert not done

                evidence_count = store.db.execute("SELECT count(*) FROM completed_native_evidence").fetchone()[0]
                assert evidence_count == (2 if completion else 0)
                history = REQUEST["input"] + done
                if done:
                    history.append({"type": "function_call_output", "call_id": COMMAND["call_id"], "output": "ok"})
                async with client.post(url, json={**REQUEST, "input": history}, headers=AUTH) as retry:
                    assert retry.status == 200
                    assert events_in(await retry.read())[-1]["type"] == "response.completed"
        assert all(payload["provider"]["only"] == ["deepseek"] for payload in payloads)
        assert all(any(tool["type"] == "openrouter:web_search" for tool in payload["tools"]) for payload in payloads)
        if not done:
            assert payloads[1]["input"] == payloads[0]["input"]
        assert store.db.execute(
            "SELECT status,provider,route_reason,upstream_status FROM receipts ORDER BY started,id"
        ).fetchall() == [
            (receipt_status, "deepseek", "official_default", 200),
            ("completed", "deepseek", "official_default", 200),
        ]
    finally:
        allow_terminal.set()
        store.close()


async def test_pre_stream_http_error_stays_http_and_preserves_official_route(fake_upstream, tmp_path):
    calls = []

    async def provider(request):
        calls.append(await request.json())
        if len(calls) == 1:
            return web.Response(body=HTTP_ERROR, status=502, content_type="application/json")
        return web.Response(
            body=encode_sse(response_event("completed", [])), content_type="text/event-stream",
        )

    fake_upstream.append(provider)
    store = Store(tmp_path / "adapter.sqlite")
    try:
        async with Gateway("SYNTHETIC", "LOCAL", store, {}) as gateway:
            url = f"http://127.0.0.1:{gateway.port}/v1/responses"
            async with aiohttp.ClientSession(trust_env=False) as client, asyncio.timeout(8):
                async with client.post(url, json=REQUEST, headers=AUTH) as failure:
                    assert failure.status == 502 and failure.content_type == "application/json"
                    assert await failure.read() == HTTP_ERROR
                async with client.post(url, json=REQUEST, headers=AUTH) as retry:
                    assert retry.status == 200 and events_in(await retry.read())[-1]["type"] == "response.completed"
        assert [call["provider"]["only"] for call in calls] == [["deepseek"], ["deepseek"]]
        assert store.db.execute(
            "SELECT status,route_reason,upstream_status FROM receipts ORDER BY started,id"
        ).fetchall() == [("upstream_error", "official_default", 502), ("completed", "official_default", 200)]
    finally:
        store.close()
