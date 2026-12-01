"""Observe the real native CLI request on both sides of the adapter."""

from contextlib import closing
import json

from aiohttp import web

from codex_deepseek.gateway import Gateway
from codex_deepseek.protocol import Registry
from codex_deepseek.state import Store
from test_gateway import fake_upstream
from test_native_payload_retry import (
    TOKEN,
    binary,
    capacity_native_plan_effects,
    capacity_natural_exit_assertions,
    configure,
    events,
    invoke,
)

TURN_METADATA = "x-codex-turn-metadata"
WEB_QUERY = "CDS metadata boundary fixture search"
USER_PROMPTS = ("Run the synthetic plan and search.", "Continue the same synthetic task.")
CONTEXT_LABELS = ("Native runtime context:", "Current agent name:", "History initialization:")


def _enable_native_search(home, port):
    configure(home, port, capacity=True)
    config = home / "config.toml"
    config.write_text('web_search = "live"\n' + config.read_text("utf-8"), "utf-8")


def _plan_tool_call(body):
    for namespace in (None, "functions"):
        registry = Registry()
        plan_name = registry.add("update_plan", namespace, "function").wire
        code_name = registry.add("exec", namespace, "custom").wire
        advertised = {tool.get("name") for tool in body["tools"]}
        if plan_name not in advertised and code_name not in advertised:
            continue
        plan = {"plan": [{"step": "CAPACITY_NATIVE_PLAN_STEP_1", "status": "in_progress"}]}
        if plan_name in advertised:
            name, arguments = plan_name, plan
        else:
            name = code_name
            arguments = {"input": "text(await tools.update_plan(" + json.dumps(plan) + "));"}
        return {
            "type": "function_call", "id": "fc_boundary_plan", "status": "completed",
            "call_id": "call_boundary_plan", "name": name, "arguments": json.dumps(arguments),
        }
    raise AssertionError("Pinned Codex did not advertise the native planning tool")


async def test_native_turn_metadata_stays_in_local_receipts_across_tool_and_cold_resume(
    fake_upstream, tmp_path, monkeypatch,
):
    binary()
    home, work = tmp_path / "home", tmp_path / "work"
    work.mkdir()
    monkeypatch.setenv("HOME", str(tmp_path))
    native, outbound = [], []

    class ObserveNativeGateway(Gateway):
        async def responses(self, request):
            body = await request.json()
            native.append((body, request.headers.get(TURN_METADATA)))
            return await super().responses(request)

    web_result = {
        "type": "openrouter:web_search", "id": "boundary_search", "status": "completed",
        "action": {"type": "search", "query": WEB_QUERY},
    }

    async def provider(request):
        assert TURN_METADATA not in request.headers
        body = await request.json()
        outbound.append(body)
        reply = (events(output=[web_result, _plan_tool_call(body)]) if len(outbound) == 1
                 else events(text="CDS_METADATA_BOUNDARY_OK"))
        return web.Response(text=reply, content_type="text/event-stream")

    fake_upstream.append(provider)
    with closing(Store(tmp_path / "adapter.sqlite")) as store:
        async with ObserveNativeGateway("SYNTHETIC_PROVIDER_KEY", TOKEN, store, {}) as gateway:
            _enable_native_search(home, gateway.port)
            warm = await invoke(home, gateway.port, work, ephemeral=False, prompt=USER_PROMPTS[0])
        async with ObserveNativeGateway("SYNTHETIC_PROVIDER_KEY", TOKEN, store, {}) as gateway:
            _enable_native_search(home, gateway.port)
            cold = await invoke(home, gateway.port, work, resume=True, ephemeral=False, prompt=USER_PROMPTS[1])
        receipts = store.db.execute("select native_request, status, upstream_status from receipts order by started").fetchall()

    for run in (warm, cold):
        capacity_natural_exit_assertions(run)
        assert run["exit_code"] == 0 and "CDS_METADATA_BOUNDARY_OK" in run["stdout"], run
    assert warm["pid"] != cold["pid"]
    assert capacity_native_plan_effects(warm)["counts"] == {"1": 1, "2": 0}
    assert capacity_native_plan_effects(cold)["counts"] == {"1": 0, "2": 0}
    warm_events = [json.loads(line) for line in warm["stdout"].splitlines() if line.strip()]
    assert sum(row.get("type") == "item.completed" and row.get("item", {}).get("type") == "web_search"
               for row in warm_events) == 1

    assert len(native) == len(outbound) == len(receipts) == 3
    input_metadata = [json.loads(body["client_metadata"][TURN_METADATA]) for body, _ in native]
    assert all(entry["agent_name"] == "/root" for entry in input_metadata)
    assert input_metadata[0]["history_initialization"] == "new"
    assert input_metadata[-1]["history_initialization"] == "cold_resume"
    thread = input_metadata[0]["thread_id"]
    assert input_metadata[0]["turn_id"] == input_metadata[1]["turn_id"] != input_metadata[2]["turn_id"]
    assert all(row["thread_id"] == thread for row in input_metadata)

    leaks = []
    for (source, header), selected, sent, (proof, status, http) in zip(native, input_metadata, outbound, receipts):
        if header is not None:
            assert json.loads(header)["turn_id"] == selected["turn_id"]
        row = json.loads(proof)
        assert (status, http, row["status"], row["request_kind"]) == ("completed", 200, "recognized", "turn")
        assert (row["thread_id"], row["turn_id"]) == (thread, selected["turn_id"])
        assert row["header_consistency"] == ("match" if header is not None else "absent")
        assert sent["prompt_cache_key"] == source["prompt_cache_key"] == thread
        assert any(tool["type"] == "openrouter:web_search" for tool in sent["tools"])
        content = json.dumps([sent["input"], sent.get("instructions")])
        leaks.append({
            "client_metadata_on_wire": "client_metadata" in sent,
            "synthesized_context_in_prompt": any(label in content for label in CONTEXT_LABELS),
        })

    cold_items = outbound[-1]["input"]
    assert [item["type"] for item in cold_items if item.get("call_id") == "call_boundary_plan"] == [
        "function_call", "function_call_output",
    ]
    assert [item for item in cold_items if item.get("id") == web_result["id"]] == [web_result]
    assert all(prompt in json.dumps(cold_items) for prompt in USER_PROMPTS)
    assert all(not any(row.values()) for row in leaks), leaks
