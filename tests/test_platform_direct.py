"""Model, credential and transport boundaries for DeepSeek Platform."""
import json
from pathlib import Path
from uuid import uuid4

import aiohttp
from aiohttp import web
import pytest

from codex_deepseek import official, provider_config
from codex_deepseek.alpha_search import _prepare as search
from codex_deepseek.cli import native_environment
from codex_deepseek.gateway import Gateway
from codex_deepseek.opaque_replay import remember_completed, restore
from codex_deepseek.policy import bindings, check_cli
from codex_deepseek.protocol import MODEL, UPSTREAM_MODEL, ProtocolError, prepare
from codex_deepseek.state import Store

CATALOG = Path(__file__).resolve().parents[1] / "catalog.json"


@pytest.mark.parametrize("model", official.MODELS)
def test_profile_is_explicit_and_isolated(tmp_path, monkeypatch, model):
    for name in ("CODEX_DEEPSEEK_HOME", official.MODEL_ENV):
        monkeypatch.setenv(name, "")
        monkeypatch.delenv(name)
    monkeypatch.setenv("OPENROUTER_API_KEY", "other-service")
    monkeypatch.setenv("DEEPSEEK_API_KEY", "sk-synthetic")
    assert official.select_profile(["--platform", model, "exec"], tmp_path) == ["exec"]
    home = tmp_path / "platform" / model
    home.mkdir(parents=True)
    catalog = official.bind_home(home, model, CATALOG)
    assert official.bind_home(home, model, CATALOG) == catalog
    entry, = json.loads(catalog.read_text(encoding="utf-8"))["models"]
    assert entry["slug"] == entry["auto_review_model_override"] == model
    assert ("image" in entry["input_modalities"]) == (model == official.FLASH)
    assert "code_mode" in entry["experimental_supported_tools"] and not entry.get("tool_mode")
    assert provider_config.load(home)["policy"] == official.policy(model)
    with pytest.raises(ProtocolError):
        official.check_home(home, None)
    other = next(k for k in official.MODELS if k != model)
    with pytest.raises(ProtocolError):
        official.bind_home(home, other, CATALOG)
    expected = bindings({}, catalog, home, model=model)
    check_cli(["exec", "-m", model], expected)
    with pytest.raises(ProtocolError):
        check_cli(["exec", "-m", other], expected)
    assert expected["memories.extract_model"] == expected["memories.consolidation_model"] == model
    child = native_environment(home, "local", tmp_path/"bin/codex", install_shims=False, port=32001)
    assert child[official.MODEL_ENV] == model and child["CODEX_DEEPSEEK_BRIDGE_TOKEN"] == "local"
    assert "DEEPSEEK_API_KEY" not in child and "OPENROUTER_API_KEY" not in child
    assert "sk-synthetic" not in json.dumps(child)


def test_platform_fails_closed_before_reusing_an_existing_home(tmp_path, monkeypatch):
    monkeypatch.delenv(official.MODEL_ENV, raising=False)
    with pytest.raises(ProtocolError):
        official.select_profile(["--platform", "unlisted"], tmp_path)
    (tmp_path/"sessions").mkdir()
    with pytest.raises(ProtocolError, match="fresh"):
        official.bind_home(tmp_path, official.FLASH, CATALOG)
    assert not (tmp_path/"provider-state/model-route").exists()
    assert official.bind_home(tmp_path, None, CATALOG) == CATALOG
    with pytest.raises(ProtocolError):
        official.bind_home(tmp_path, official.PRO, CATALOG)


@pytest.mark.parametrize("model", official.MODELS)
def test_platform_wire_and_local_metadata(model):
    body = {"model":model, "tools":[{"type":"custom","name":"exec"}],
            "input":[{"type":"message","role":"user","content":"Example"}],
            "client_metadata":{"agent_name":"/root","history_initialization":"new"},
            "include":["reasoning.encrypted_content"],"reasoning":{"effort":"xhigh"},
            "prompt_cache_key":"private-uuid","metadata":{"trace":"private"}}
    payload, registry = prepare(body, platform_model=model)
    assert payload["tools"][0]["type"] == "function"
    assert payload["reasoning"] == {"effort":"max"}
    assert registry.route_reason == "platform/" + model
    assert not (payload.keys() & {"include","provider","metadata","client_metadata","prompt_cache_key"})
    assert "private" not in json.dumps(payload) and payload["model"] == model
    assert search({"id":"1","model":model,"commands":{}}, model)["model"] == model
    with pytest.raises(ValueError):
        search({"id":"1","model":UPSTREAM_MODEL,"commands":{}}, model)
    for bad in ({"model":MODEL}, {"provider":{"only":["other"]}}, {"parallel_tool_calls":False},
                {"tools":[{"type":"web_search"}]}, {"service_tier":"priority"}):
        with pytest.raises(ProtocolError):
            prepare({**body,**bad},platform_model=model)


def test_pro_cannot_silently_discard_images():
    image = {"type":"input_image","image_url":"data:image/png;base64,AAAA"}
    for item in ({"role":"user","content":[image]},
                 {"type":"function_call_output","call_id":"c1","output":[image]}):
        with pytest.raises(ProtocolError,match="text-only"):
            prepare({"model":official.PRO,"input":[item]},platform_model=official.PRO)


def test_platform_replay_is_bound_to_model_credential_and_completed_receipt(tmp_path):
    item = {"type":"reasoning","id":str(uuid4()),"encrypted_content":"proof","summary":[],
            "content":[{"type":"reasoning_text","text":"synthetic"}]}
    store = Store(tmp_path/"state.sqlite")
    try:
        receipt = store.start(official.route(official.FLASH))
        store.db.execute("UPDATE receipts SET status='completed', upstream_status=200, response_id='response' WHERE id=?", (receipt,))
        assert remember_completed(store.db,"correct",receipt,[item]) == 1
        valid = {"model":official.FLASH, "input":[item]}
        restore(valid,store.db,"correct")
        assert valid["input"] == [item]
        for invalid, password in (({"model":official.PRO},"correct"), ({},"changed"),
                                  ({"model":MODEL,"provider":{"only":["deepseek"]}},"correct"),
                                  ({"input":[dict(item,content=[])]},"correct")):
            with pytest.raises(ProtocolError):
                restore({**valid,**invalid},store.db,password)
    finally:
        store.close()


@pytest.mark.parametrize("returned,ok", [(official.FLASH,True),(official.PRO,False),(None,False)])
async def test_real_loopback_model_identity_and_no_retries(tmp_path,monkeypatch,returned,ok):
    calls=[]
    async def respond(request):
        body=await request.json()
        calls.append((request.headers["Authorization"], body["model"], "provider" in body))
        return web.json_response({"status":"completed","model":returned,"id":"response","output":[]})
    app=web.Application()
    app.router.add_post("/responses",respond)
    runner=web.AppRunner(app)
    await runner.setup()
    await web.TCPSite(runner,"127.0.0.1",0).start()
    monkeypatch.setattr(official,"URL",f"http://127.0.0.1:{runner.addresses[0][1]}/responses")
    store=Store(tmp_path/"state.sqlite")
    try:
        async with Gateway("platform-key","local",store,{},platform_model=official.FLASH,
                           search_key="platform-key", ordinary_default_provider=official.PROVIDER) as gateway:
            async with aiohttp.ClientSession() as client:
                async with client.post(f"http://127.0.0.1:{gateway.port}/v1/responses",
                                       headers={"Authorization":"Bearer local"},
                                       json={"model":official.FLASH,"input":"test"}) as reply:
                    assert (reply.status==200) is ok
        assert calls == [("Bearer platform-key",official.FLASH,False)]
        status,provider = store.db.execute("SELECT status,provider FROM receipts").fetchone()
        assert provider == official.route(official.FLASH)
        assert (status=="completed") is ok
    finally:
        store.close()
        await runner.cleanup()


def test_uuid_mapping_covers_delta_and_terminal_without_mutating_the_ledger():
    original = str(uuid4())
    item = {"type":"reasoning","id":original,"summary":[],
            "content":[{"type":"reasoning_text","text":"synthetic"}]}
    wire = {"item":item, "item_id":original, "response":{"id":"response","output":[item]}}
    event = official.native_event(wire)
    assert event["item_id"] == event["item"]["id"] == "ds_" + original
    assert event["response"]["output"][0]["id"] == event["item_id"]
    assert item["id"] == original and wire["item_id"] == original
    assert event["response"]["id"] == "response"
    native=[event["item"], {"type":"message","role":"assistant","content":"hello"}]
    body,_=prepare({"model":official.FLASH,"input":native+[{"role":"user","content":"next"}]},
                   platform_model=official.FLASH)
    assert body["input"][0]["id"] == original and native[0]["id"] != original


@pytest.mark.parametrize("flag", ["--image","-i","--image=example.png","-iexample.png"])
def test_explicit_pro_image_cannot_be_rewritten_to_an_omission(flag):
    with pytest.raises(ProtocolError,match="text-only"):
        check_cli(["exec",flag,"example.png"],{"model":official.PRO})
    check_cli(["exec","--",flag],{"model":official.PRO})


def test_migration_accepts_native_ids_and_rotated_key_only_for_the_right_profile(tmp_path):
    from codex_deepseek.opaque_replay import ReplayIdentity, ensure_replay_identity, migrate_legacy_item
    item={"type":"reasoning","id":str(uuid4()),"encrypted_content":"proof","summary":[],
          "content":[{"type":"reasoning_text","text":"fixture"}]}
    store=Store(tmp_path/"ledger.sqlite")
    try:
        receipt=store.start(official.route(official.PRO))
        store.db.execute("UPDATE receipts SET status='completed', upstream_status=200, response_id='response' WHERE id=?",(receipt,))
        remember_completed(store.db,"prior",receipt,[item])
        identity=ReplayIdentity(b"a"*32)
        ensure_replay_identity(store.db,identity,enroll=True)
        native=official.native_item(item)
        assert migrate_legacy_item(store.db,native,"prior",identity)
        assert native["id"]=="ds_"+item["id"]
        payload={"model":official.PRO,"input":[item]}
        restore(payload,store.db,"rotated",identity=identity)
        assert payload["input"]==[item]
        with pytest.raises(ProtocolError):
            restore(payload,store.db,"rotated",identity=ReplayIdentity(b"b"*32))
    finally:
        store.close()


@pytest.mark.parametrize("name",["stream_options","safety_identifier","prompt_cache_retention"])
def test_unrepresentable_request_controls_are_explicit(name):
    with pytest.raises(ProtocolError,match=name):
        prepare({"model":official.FLASH,"input":"ok",name:"explicit"},platform_model=official.FLASH)


def test_missing_marker_never_migrates_a_platform_home_to_openrouter(tmp_path):
    profile=tmp_path / "runtime-policy"
    profile.mkdir()
    (profile/"config.toml").write_text('model = "deepseek-flash"\n')
    with pytest.raises(ProtocolError,match="marker missing"):
        official.bind_home(tmp_path, None, CATALOG)
    assert not (tmp_path/"provider-state/model-route").exists()


def test_platform_interrupted_history_keeps_reasoning_out_of_visible_messages():
    thought = {"type":"reasoning","content":[{"type":"reasoning_text","text":"fixture"}]}
    user = {"role":"user","content":"Continue"}
    for items in ([thought], [thought,user]):
        payload, _ = prepare({"model":official.FLASH,"input":items},platform_model=official.FLASH)
        assert payload["input"] == items
    summary = {"type":"reasoning","summary":[{"type":"summary_text","text":"fixture"}]}
    with pytest.raises(ProtocolError, match="original reasoning content"):
        prepare({"model":official.FLASH,"input":[summary,user]},platform_model=official.FLASH)


def test_nested_method_docs_cannot_be_confused_with_outer_function_names():
    nested = "### `read_report`\nA nested method.\n### `arbitrary prose`"
    tool = {"name":"exec", "type":"custom", "description":nested}
    payload, registry = prepare({"model":official.FLASH,"tools":[tool]},platform_model=official.FLASH)
    outer, = payload["tools"]
    assert outer["name"] == "exec"
    assert "### `tools.read_report` (JavaScript inside exec)" in outer["description"]
    assert "### `arbitrary prose`" in outer["description"]
    assert registry.resolve("read_report") is None
    unchanged, _ = prepare({"model":MODEL,"tools":[tool]})
    assert nested in unchanged["tools"][0]["description"]
