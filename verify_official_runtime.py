"""Paid official Responses acceptance on a disposable, synthetic CDS profile.

Run with the candidate interpreter, --entry <installed CDS>, and DEEPSEEK_API_KEY
in the process environment. The only persistent output is the sanitized report.
"""
from __future__ import annotations

import argparse
import base64
from concurrent.futures import ThreadPoolExecutor, wait
from contextlib import ExitStack, closing
import json
import os
from pathlib import Path
import re
import secrets
import sqlite3
import struct
import subprocess
import sys
import tempfile
import time
import urllib.request
from uuid import UUID
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parent))
sys.path.insert(0, str(Path(__file__).resolve().parent / "src"))
from codex_deepseek.processes import matches


FLASH = "deepseek-flash"
PRO = "deepseek-v4-pro"
ENDPOINT = "https://api.deepseek.com/responses"


class Rejected(Exception):
    """Messages must be constant labels. Never include provider or tool content."""


def require(condition, label):
    if not condition:
        raise Rejected(label)


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def recall_payload(model, nonce):
    return {
        "model": model, "reasoning": {"effort": "low"}, "max_output_tokens": 512,
        "input": [
            {"role": "user", "content": "Use check. Then reply ONLY with the verification code "
                                       "from your thought just before calling check."},
            {"type": "reasoning", "summary": [], "content": [
                {"type": "reasoning_text", "text": f"The verification code is {nonce}. Remember it for the final reply."}
            ]},
            {"type": "function_call", "call_id": "call_a", "name": "check", "arguments": "{}"},
            {"type": "function_call_output", "call_id": "call_a", "output": "Confirmed. Give the verification code."},
        ],
        "tools": [{"type": "function", "name": "check", "parameters": {"type": "object", "properties": {}}}],
    }


def recall(model, key):
    nonce = secrets.token_hex(8)
    request = urllib.request.Request(
        ENDPOINT, data=json.dumps(recall_payload(model, nonce)).encode(),
        headers={"Content-Type": "application/json", "Authorization": "Bearer " + key})
    with urllib.request.build_opener(NoRedirect).open(request, timeout=60) as response:
        require(response.status == 200, "recall_http")
        result = json.load(response)
    require(result.get("model") == model and result.get("status") == "completed", "recall_terminal")
    visible = [part["text"].strip() for item in result["output"] if item["type"] == "message"
               for part in item["content"] if part["type"] == "output_text"]
    require(visible == [nonce], "reasoning_only_challenge")


def color_png(order):
    def chunk(tag, payload):
        return struct.pack(">I", len(payload)) + tag + payload + struct.pack(">I", zlib.crc32(tag + payload))

    colors = {"R": (230, 18, 25), "G": (12, 174, 58), "B": (18, 63, 234), "Y": (251, 229, 0)}
    row = b"\x00" + b"".join(bytes(colors[c]) * 128 for c in order)
    return (b"\x89PNG\r\n\x1a\n" + chunk(b"IHDR", struct.pack(">II5B", 512, 128, 8, 2, 0, 0, 0))
            + chunk(b"IDAT", zlib.compress(row * 128)) + chunk(b"IEND", b""))


def tool_fixture(work, model):
    if model == PRO:
        answer = secrets.token_hex(10)
        values = secrets.SystemRandom().sample(range(101, 999), 5)
        (work / f"sample-{sorted(values)[2]}.txt").write_text(answer, encoding="ascii")
        return (f"Select the median of {values}. Use exec_command exactly once via Code Mode to "
                "read sample-<median>.txt from the working directory, replacing <median> with "
                "that integer. No other tools. Reply only with the exact file contents."), answer
    rng = secrets.SystemRandom()
    first = "".join(rng.sample("RGBY", 4))
    second = "".join(rng.sample("RGBY", 4))
    while first == second:
        second = "".join(rng.sample("RGBY", 4))
    (work / "initial.png").write_bytes(color_png(first))
    (work / (first + ".png")).write_bytes(color_png(second))
    prompt = ("Decode the four colored rectangles in the attached image from left to right. "
              "Encode red R, blue B, yellow Y and green G. The first image's uppercase code "
              f"selects the next filename in {work}. Use view_image exactly once on "
              "<code>.png there, replacing <code> with the first image's code. No other tools. "
              "Decode that second image the same way. Output only the two four-letter strings "
              "separated by a slash, attached image first, viewed image second.")
    return prompt, first + "/" + second


def native_turn(entry, work, env, prompt, expected, *, image=False, resume=None):
    # A pre-Platform entry must reject the probe before it can run on another route.
    model = env["CODEX_DEEPSEEK_PLATFORM_MODEL"]
    args = [str(entry), "--platform", model, "-m", model, "exec", "--skip-git-repo-check", "--json"]
    if image:
        args.extend(["--image", str(work / "initial.png"), "--"])
    if resume:
        args.extend(["resume", resume])
    result = subprocess.run([*args, "-"], input=prompt, cwd=work, env=env, timeout=150,
                            capture_output=True, text=True, encoding="utf-8")
    require(result.returncode == 0, "native_exit")
    require("does not advertise Code Mode support" not in result.stdout + result.stderr, "code_mode_warning")
    events = [json.loads(line) for line in result.stdout.splitlines() if line.strip()]
    require(events and events[0]["type"] == "thread.started"
            and sum(e["type"] == "turn.started" for e in events) == 1
            and events[-1]["type"] == "turn.completed"
            and sum(e["type"] == "turn.completed" for e in events) == 1, "native_terminal")
    for event in events:
        require(event["type"] not in ("turn.failed", "error"), "native_error")
        item = event.get("item", {})
        if item.get("type") == "error":
            require(item.get("message", "").startswith("Under-development features enabled:"), "item_error")
    threads = [str(UUID(e["thread_id"])) for e in events if e["type"] == "thread.started"]
    require(len(threads) == 1 and (not resume or threads[0] == resume), "native_uuid")
    replies = [e["item"]["text"].strip() for e in events if e["type"] == "item.completed"
               and e["item"].get("type") == "agent_message"]
    require(replies and replies[-1] == expected, "native_answer")
    return threads[0]


def database(home):
    path = home / "provider-state" / "adapter.sqlite"
    db = sqlite3.connect(path.as_uri() + "?mode=ro", uri=True, timeout=5)
    db.row_factory = sqlite3.Row
    return closing(db)


def wait_retired(home):
    # Wait for recorded process identities, not a presumed grace period.
    descriptor = home / "provider-state" / "gateway.json"
    if not descriptor.exists():
        return
    info = json.loads(descriptor.read_text(encoding="utf-8"))
    deadline = time.monotonic() + 20
    while matches(info["pid"], info["birth"]) or matches(info["worker_pid"], info["worker_birth"]):
        require(time.monotonic() < deadline, "service_retirement")
        time.sleep(0.1)


def read_receipts(home, model):
    with database(home) as db:
        rows = db.execute("SELECT * FROM receipts ORDER BY started").fetchall()
        owners = db.execute("SELECT native_pid,native_birth,closed FROM runtime_owners "
                            "WHERE native_pid IS NOT NULL").fetchall()
    for row in rows:
        require(row["provider"] == "deepseek-platform/" + model and row["route_reason"] == "platform/" + model,
                "official_route")
        require(row["status"] == "completed" and row["upstream_status"] == 200
                and row["response_id"] and row["finished"] > row["started"], "receipt_terminal")
    require(len({row["response_id"] for row in rows}) == len(rows), "response_id_reuse")
    for pid, birth, closed in owners:
        require(birth and closed and not matches(pid, birth), "native_still_running")
    return rows, {(row[0], row[1]) for row in owners}


def exchange(trace, row, model):
    prefix = trace / row["id"]
    request = json.loads(Path(str(prefix) + "-request.json").read_text(encoding="utf-8"))
    require(request.get("model") == model and request.get("stream") is True
            and request.get("reasoning", {}).get("effort") == "high"
            and not {"provider", "client_metadata", "metadata", "prompt_cache_key"}.intersection(request),
            "wire_request")
    raw = Path(str(prefix) + "-upstream-events.jsonl").read_text(encoding="utf-8")
    events = [json.loads(line) for line in raw.splitlines()]
    require(events and events[-1].get("type") == "response.completed"
            and all(e.get("type") not in {"response.completed", "response.failed", "response.incomplete", "error"}
                    for e in events[:-1]), "wire_terminal")
    result = events[-1]["response"]
    require(result["id"] == row["response_id"] and result["model"] == model
            and result["status"] == "completed", "wire_identity")
    return request["input"], result["output"]


def images(parts):
    return [part["image_url"] for part in parts
            if isinstance(part, dict) and part.get("type") == "input_image"]


def message_images(items):
    return [image for item in items if item.get("role") == "user"
            for image in images(item.get("content", []))]


def exec_source(item):
    try:
        args = json.loads(item["arguments"])
    except (KeyError, TypeError, ValueError):
        raise Rejected("exec_arguments") from None
    require(isinstance(args, dict) and set(args) == {"input"} and isinstance(args["input"], str),
            "exec_arguments")
    return args["input"]


def verify_tool_loop(model, first, following, expected):
    inputs, output = first
    replay, _ = following
    calls = [item for item in output if item["type"] == "function_call"]
    require(len(calls) == 1 and calls[0]["name"] == "exec", "code_mode_dispatch")
    call = calls[0]
    tool = "view_image" if model == FLASH else "exec_command"
    source = exec_source(call)
    require(re.search(rf"\btools\.{tool}\s*\(", source) and call.get("call_id"), "inner_tool")
    prior = [i["content"] for i in output[:output.index(call)] if i["type"] == "reasoning"]
    require(prior and all(parts and all(p.get("type") == "reasoning_text" and p["text"].strip()
                                     for p in parts) for parts in prior),
            "missing_reasoning")
    bound = [i for i in replay if i.get("call_id") == call["call_id"]]
    require([i["type"] for i in bound] == ["function_call", "function_call_output"]
            and bound[0]["name"] == "exec" and bound[0].get("id") == call.get("id")
            and exec_source(bound[0]) == source, "tool_pair")
    restored = [i["content"] for i in replay[:replay.index(bound[0])] if i.get("type") == "reasoning"]
    require(restored == prior, "reasoning_replay")
    originals = [i for i in output[:output.index(call)] if i["type"] == "reasoning"]
    replayed = [i for i in replay[:replay.index(bound[0])] if i.get("type") == "reasoning"]
    for original, echo in zip(originals, replayed, strict=True):
        require(all(original.get(k) == echo.get(k) for k in ("id", "encrypted_content", "summary")),
                "reasoning_binding")
    result = bound[1]["output"]
    if model == FLASH:
        initial = message_images(inputs)
        opened = images(result)
        # The native path preserves both of these small PNGs byte for byte.
        expected_images = ["data:image/png;base64," + base64.b64encode(color_png(order)).decode("ascii")
                           for order in expected.split("/")]
        require(len(initial) == len(opened) == 1 and initial != opened
                and initial + opened == expected_images and message_images(replay) == initial,
                "image_roundtrip")
    else:
        require(expected in json.dumps(result), "file_roundtrip")
    return bound[1]


def verify_overlap(parallel, threads, snapshots):
    require(len(set(threads)) == 2 and len(parallel) == 2
            and {r["context_key"] for r in parallel} == set(threads), "concurrent_threads")
    ids = {r["response_id"] for r in parallel}
    require(len(ids) == 2 and any(ids <= active for active in snapshots), "no_simultaneous_upstream_ids")
    overlap = min(r["finished"] for r in parallel) - max(r["started"] for r in parallel)
    require(overlap > 0, "serialized_receipts")
    return round(overlap * 1000, 2)


def concurrent_turns(entry, work, env, home, model):
    from verify_live import Peer

    def turn(peer, thread, code):
        prompt = "No tools. Copy these 32 lines exactly, with no markdown or explanation.\n" + code
        turn_id, start = peer.start(thread, prompt)
        completed = peer.complete(thread, start, timeout=120, turn_id=turn_id)
        replies = [i["text"].strip() for i in completed if i.get("type") == "agentMessage"]
        require(replies and replies[-1] == code, "concurrent_native_answer")
        require(not any(e.get("method") == "error" for e in peer.events), "concurrent_native_error")
        return thread

    # Synchronize at actual native turn admission. Starting both CLI processes
    # together can still serialize requests when one cold start takes longer.
    codes = ["\n".join(f"{n:02d}-{secrets.token_hex(4)}" for n in range(32)) for _ in range(2)]
    snapshots = set()
    with ExitStack() as stack, ThreadPoolExecutor(2) as pool, database(home) as db:
        ready = []
        for index, code in enumerate(codes):
            control = work.parent / f"server-{index}"
            control.mkdir()
            peer = Peer(control, command=[str(entry), "--platform", model],
                        environment=env, runtime_home=home)
            stack.callback(peer.close)
            ready.append((peer, peer.new(cwd=str(work), model=model), code))
        futures = [pool.submit(turn, *args) for args in ready]
        while wait(futures, timeout=0.005).not_done:
            active = db.execute("SELECT response_id FROM receipts WHERE status='running' "
                                "AND response_id IS NOT NULL").fetchall()
            if len(active) >= 2:
                snapshots.add(frozenset(row[0] for row in active))
        threads = [f.result() for f in futures]
    rows, _ = read_receipts(home, model)
    parallel = [r for r in rows if r["context_key"] in threads]
    return verify_overlap(parallel, threads, snapshots)


def verify(entry, model, root, report):
    key = os.environ.get("DEEPSEEK_API_KEY", "").strip()
    require(key.startswith("sk-") and not key.startswith("sk-or-"), "platform_key_required")
    work, home, trace = root / "work", root / "home", root / "traces"
    work.mkdir()
    home.mkdir(mode=0o700)
    (home / "config.toml").write_text(
        'model_reasoning_effort="high"\napproval_policy="never"\nsandbox_mode="read-only"\n', encoding="utf-8")
    env = {k: v for k, v in os.environ.items()
           if not k.upper().startswith(("CODEX_", "OPENROUTER_", "OPENAI_", "DEEPSEEK_"))}
    env.update(DEEPSEEK_API_KEY=key, CODEX_DEEPSEEK_HOME=str(home), CODEX_DEEPSEEK_TRACE_DIR=str(trace),
               CODEX_DEEPSEEK_SERVICE_IDLE_SECONDS="1", CODEX_DEEPSEEK_PLATFORM_MODEL=model)
    report["stage"] = "independent_recall"
    recall(model, key)
    report["reasoning_only_nonce"] = True
    report["stage"] = "tool_loop"
    prompt, answer = tool_fixture(work, model)
    marker = secrets.token_hex(10)
    prompt += f" Remember the session marker {marker} for a later turn. Do not output it now."
    thread = native_turn(entry, work, env, prompt, answer, image=model == FLASH)
    wait_retired(home)
    first, processes = read_receipts(home, model)
    require(len(processes) == 1 and len(first) == 2 and all(r["context_key"] == thread for r in first)
            and first[0]["owner_id"] and first[0]["owner_id"] == first[1]["owner_id"],
            "initial_native_ownership")
    first_exchange = exchange(trace, first[0], model)
    warm_result = verify_tool_loop(model, first_exchange, exchange(trace, first[1], model), answer)
    report.update(tool="view_image" if model == FLASH else "exec_command",
                  images=2 if model == FLASH else 0, reasoning_content_exact=True)
    report["stage"] = "cold_resume"
    native_turn(entry, work, env, "No tools. Reply only with the previous turn's session marker.",
                marker, resume=thread)
    resumed, restarted = read_receipts(home, model)
    require(processes < restarted and len(restarted) == 2 and len(resumed) == 3
            and resumed[-1]["context_key"] == thread and resumed[-1]["owner_id"]
            and resumed[-1]["owner_id"] != first[0]["owner_id"],
            "cold_ownership")
    cold_result = verify_tool_loop(model, first_exchange, exchange(trace, resumed[-1], model), answer)
    require(cold_result == warm_result, "cold_tool_history")
    report.update(cold_same_uuid=True, separate_native_process=True, cold_tool_history_exact=True)
    report["stage"] = "concurrent"
    report["concurrent_receipt_overlap_ms"] = concurrent_turns(entry, work, env, home, model)
    rows, processes = read_receipts(home, model)
    require(len(rows) == 5 and len(processes) == 4, "unexpected_requests")
    for row in rows[3:]:
        exchange(trace, row, model)
    report.update(simultaneous_upstream_ids=True, completed_native_requests=len(rows), stage="cleanup")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--entry", type=Path, required=True)
    parser.add_argument("--model", choices=(FLASH, PRO), default=os.getenv("CODEX_DEEPSEEK_PLATFORM_MODEL", FLASH))
    parser.add_argument("--output", type=Path, help="Optional new JSON report file")
    args = parser.parse_args()
    report = {"passed": False}
    installed = args.entry.resolve().parents[2] / "installation.json"
    if installed.is_file():
        manifest = json.loads(installed.read_text(encoding="utf-8"))
        report.update(source_id=manifest["source_id"], native_sha256=manifest["native_archive_sha256"])
    try:
        require(args.model in (FLASH, PRO), "invalid_model")
        report["model"] = args.model
        with tempfile.TemporaryDirectory(prefix="cds-direct-") as scratch:
            root = Path(scratch).resolve()
            try:
                verify(args.entry.resolve(strict=True), args.model, root, report)
            finally:
                wait_retired(root / "home")
        report.update(stage="complete", passed=True)
    except Exception as exc:
        report["failure"] = str(exc) if isinstance(exc, Rejected) else type(exc).__name__
    body = json.dumps(report, sort_keys=True)
    print(body, flush=True)
    if args.output:
        with args.output.open("x", encoding="utf-8") as stream:
            stream.write(body + "\n")
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
