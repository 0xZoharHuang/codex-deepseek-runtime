"""Run the pinned Codex CLI through native tool dispatch and cold resume."""

import json

from aiohttp import web

from codex_deepseek.gateway import Gateway
from codex_deepseek.protocol import PROVIDER, Registry
from codex_deepseek.state import Store
from test_gateway import fake_upstream
from test_native_payload_retry import (
    binary, capacity_native_plan_effects, capacity_natural_exit_assertions, configure, events, invoke,
)


async def test_native_tool_continuation_and_cold_resume(fake_upstream, tmp_path):
    binary()
    home, work = tmp_path / "home", tmp_path / "work"
    work.mkdir()
    path = tmp_path / "state.sqlite"
    reasoning = [
        {"type": "reasoning", "id": f"rs_server_test_{index}", "summary": [], "content": None,
         "encrypted_content": str(index) * size, "signature": f"synthetic-signature-{index}"}
        for index, size in enumerate((16067, 226, 10975, 226), 1)
    ]
    requests = []
    name_to_kind = {}
    for namespace in (None, "functions"):
        registry = Registry()
        name_to_kind[registry.add("update_plan", namespace, "function").wire] = "function"
        name_to_kind[registry.add("exec", namespace, "custom").wire] = "custom"

    async def upstream(request):
        body = await request.json()
        requests.append(body)
        if len(requests) == 1:
            advertised = [tool["name"] for tool in body["tools"] if tool.get("name") in name_to_kind]
            assert advertised
            plan = {"plan": [{"step": "CAPACITY_NATIVE_PLAN_STEP_1", "status": "in_progress"}]}
            arguments = (plan if name_to_kind[advertised[0]] == "function" else
                         {"input": "text(await tools.update_plan(" + json.dumps(plan) + "));"})
            call = {"type": "function_call", "id": "fc_opaque_test", "status": "completed",
                    "call_id": "call_opaque_test", "name": advertised[0], "arguments": json.dumps(arguments)}
            reply = events(output=[*reasoning, call])
        else:
            reply = events(text="OPAQUE_REPLAY_OK")
        return web.Response(text=reply, content_type="text/event-stream")

    fake_upstream.append(upstream)
    store = Store(path)
    try:
        async with Gateway("SYNTHETIC_NATIVE_OPAQUE_KEY", "synthetic-native-413-fixture-token",
                           store, {}) as gateway:
            configure(home, gateway.port, capacity=True)
            warm = await invoke(home, gateway.port, work, ephemeral=False, prompt="Run the planning fixture.")
        assert warm["exit_code"] == 0 and "OPAQUE_REPLAY_OK" in warm["stdout"], warm
        capacity_natural_exit_assertions(warm)
        assert capacity_native_plan_effects(warm)["counts"] == {"1": 1, "2": 0}
        assert len(requests) == 2
    finally:
        store.close()

    store = Store(path)
    try:
        async with Gateway("SYNTHETIC_NATIVE_OPAQUE_KEY", "synthetic-native-413-fixture-token",
                           store, {}) as gateway:
            configure(home, gateway.port, capacity=True)
            cold = await invoke(home, gateway.port, work, resume=True, ephemeral=False, prompt="Read the prior plan.")
        assert cold["exit_code"] == 0 and "OPAQUE_REPLAY_OK" in cold["stdout"], cold
        capacity_natural_exit_assertions(cold)
        assert capacity_native_plan_effects(cold)["counts"] == {"1": 0, "2": 0}
        assert len(requests) == 3
        for body in requests[1:]:
            assert body["provider"]["only"] == [PROVIDER]
            assert [{key: item[key] for key in reasoning[0]} for item in body["input"]
                    if item.get("id") in {source["id"] for source in reasoning}] == reasoning
            assert [item["type"] for item in body["input"] if item.get("call_id") == "call_opaque_test"] == [
                "function_call", "function_call_output"]
    finally:
        store.close()


async def test_native_completed_empty_reasoning_survives_cold_resume_without_provider_switch(
    fake_upstream, tmp_path,
):
    binary()
    home, work = tmp_path / 'home', tmp_path / 'work'
    work.mkdir()
    path = tmp_path / 'state.sqlite'
    placeholder = {'type': 'reasoning', 'id': 'rs_native_completed_empty', 'summary': [], 'content': None}
    requests = []
    native_requests = []
    registry = Registry()
    function_names = {registry.add('update_plan', ns, 'function').wire for ns in (None, 'functions')}
    custom_names = {registry.add('exec', ns, 'custom').wire for ns in (None, 'functions')}

    class ObservedGateway(Gateway):
        async def responses(self, request):
            native_requests.append(await request.json())
            return await super().responses(request)

    async def upstream(request):
        body = await request.json()
        requests.append(body)
        if len(requests) > 1:
            return web.Response(text=events(text='EMPTY_REPLAY_OK'), content_type='text/event-stream')
        tool = next(entry['name'] for entry in body['tools']
                    if entry.get('name') in function_names | custom_names)
        plan = {'plan': [{'step': 'CAPACITY_NATIVE_PLAN_STEP_1', 'status': 'in_progress'}]}
        args = plan if tool in function_names else {
            'input': 'text(await tools.update_plan(' + json.dumps(plan) + '));'}
        call = {'type': 'function_call', 'name': tool, 'arguments': json.dumps(args),
                'id': 'fc_native_empty_replay', 'call_id': 'call_native_empty_replay', 'status': 'completed'}
        return web.Response(text=events(output=[placeholder, call]), content_type='text/event-stream')

    fake_upstream.append(upstream)
    for resume in (False, True):
        store = Store(path)
        try:
            async with ObservedGateway('SYNTHETIC_EMPTY_REASONING_KEY', 'synthetic-native-413-fixture-token',
                                       store, {}) as gateway:
                configure(home, gateway.port, capacity=True)
                config = home / 'config.toml'
                config.write_text('web_search="live"\n' + config.read_text('utf-8'), encoding='utf-8')
                record = await invoke(home, gateway.port, work, ephemeral=False, resume=resume,
                                      prompt='Continue the isolated planning fixture.')
            assert record['exit_code'] == 0 and 'EMPTY_REPLAY_OK' in record['stdout'], record
            capacity_natural_exit_assertions(record)
            assert capacity_native_plan_effects(record)['counts'] == {'1': int(not resume), '2': 0}
            assert store.completed_native_response(placeholder)
        finally:
            store.close()
    assert len(native_requests) == len(requests) == 3
    assert all(any(tool['type'] == 'openrouter:web_search' for tool in body['tools']) for body in requests)
    assert all(body['provider']['only'] == [PROVIDER] for body in requests)
    for native, upstream_request in zip(native_requests[1:], requests[1:]):
        preserved = [item for item in native['input'] if item.get('id') == placeholder['id']]
        assert len(preserved) == 1 and preserved[0].get('content') in ([], None)
        assert all(item.get('id') != placeholder['id'] for item in upstream_request['input'])
        assert [item['type'] for item in upstream_request['input']
                if item.get('call_id') == 'call_native_empty_replay'] == ['function_call', 'function_call_output']
