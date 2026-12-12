"""Check the dedicated catalog with the actual CLI and a loopback Responses fixture."""
import json
from pathlib import Path
from types import SimpleNamespace

from aiohttp import web
import pytest

from test_native_payload_retry import (
    binary,
    capacity_native_plan_effects,
    capacity_natural_exit_assertions,
    configure,
    events,
    invoke,
    native_no_external_tool_events,
    server,
)


@pytest.mark.parametrize(
    "profile,advertise,expect_code,expect_direct",
    [
        ("default", True, True, False),
        ("hybrid", True, True, True),
        ("direct", True, False, True),
        ("default", False, True, False),
    ],
)
async def test_code_mode_declaration_preserves_native_selection(
    tmp_path, monkeypatch, profile, advertise, expect_code, expect_direct,
):
    binary()
    monkeypatch.delenv("DEEPSEEK_API_KEY", raising=False)
    home, work = tmp_path / "home", tmp_path / "work"
    work.mkdir()
    requests = []

    async def respond(request):
        requests.append(await request.json())
        if len(requests) == 1 and expect_code:
            plan = {"plan": [{"step": "CAPACITY_NATIVE_PLAN_STEP_1", "status": "in_progress"}]}
            reply = events(output=[{
                "id": "ctc_catalog", "type": "custom_tool_call", "name": "exec",
                "status": "completed", "call_id": "call_catalog",
                "input": "text(await tools.update_plan(" + json.dumps(plan) + "));",
            }])
        else:
            reply = events()
        return web.Response(text=reply, content_type="text/event-stream")

    runner, port = await server(SimpleNamespace(handle=respond))
    try:
        configure(home, port, capacity=True)
        if profile != "default":
            config = home / "config.toml"
            enabled = "true" if profile == "hybrid" else "false"
            features = f"[features]\ncode_mode={enabled}\ncode_mode_only=false\n"
            config.write_text(config.read_text("utf-8").replace("[features]\n", features), "utf-8")
        if not advertise:
            # Remove only the capability from a private catalog copy. The warning
            # must return and the CLI must still execute the requested tool.
            source = Path(__file__).resolve().parents[1] / "catalog.json"
            value = json.loads(source.read_bytes())
            value["models"][0]["experimental_supported_tools"].remove("code_mode")
            catalog = tmp_path / "unmarked.json"
            catalog.write_text(json.dumps(value), "utf-8")
            policy = home / "runtime-policy/config.toml"
            policy.write_text(policy.read_text("utf-8").replace(
                json.dumps(str(source)), json.dumps(str(catalog)),
            ), "utf-8")
        result = await invoke(home, port, work)
    finally:
        await runner.cleanup()

    capacity_natural_exit_assertions(result)
    assert native_no_external_tool_events(result)["terminal"] == "turn.completed"
    assert len(requests) == (2 if expect_code else 1)
    tools = {tool.get("name") for tool in requests[0]["tools"]}
    assert ("exec" in tools) == expect_code
    assert ("wait" in tools) == expect_code
    assert ("view_image" in tools) == expect_direct
    assert capacity_native_plan_effects(result)["counts"] == {"1": int(expect_code), "2": 0}
    if expect_code:
        pair = [item["type"] for item in requests[1]["input"] if item.get("call_id") == "call_catalog"]
        assert pair == ["custom_tool_call", "custom_tool_call_output"]
    notifications = [json.loads(line) for line in result["stdout"].splitlines()]
    warnings = [
        event["item"]["message"]
        for event in notifications
        if event.get("item", {}).get("type") == "error"
    ]
    assert sum("does not advertise Code Mode support" in msg for msg in warnings) == int(not advertise)
    prefix = "Under-development features enabled: "
    unstable = {
        feature
        for message in warnings if message.startswith(prefix)
        for feature in message.removeprefix(prefix).split(".", 1)[0].split(", ")
    }
    assert ("code_mode" in unstable) == expect_code
    assert ("code_mode_only" in unstable) == (profile == "default")
