"""Offline negative controls for verify_official_runtime.py."""
import base64
import json
from pathlib import Path
import sqlite3
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import patch
from uuid import uuid4

import verify_official_runtime as live


ANSWER = "RGBY/YBGR"


def image_url(order):
    return "data:image/png;base64," + base64.b64encode(live.color_png(order)).decode("ascii")


def tool_loop():
    initial = {"type": "message", "role": "user", "content": [
        {"type": "input_image", "image_url": image_url("RGBY")}]}
    thought = {"type": "reasoning", "id": "r1", "encrypted_content": "synthetic-seal", "summary": [],
               "content": [{"type": "reasoning_text", "text": "synthetic"}]}
    call = {"type": "function_call", "id": "c1", "name": "exec", "call_id": "abc",
            "arguments": json.dumps({"input": "text(await tools.view_image({path:'inside.png'}))"})}
    image = {"type": "input_image", "image_url": image_url("YBGR")}
    result = {"type": "function_call_output", "call_id": "abc", "output": [image]}
    replay = json.loads(json.dumps([initial, thought, call, result]))
    return ([initial], [thought, call]), (replay, [])


class OfficialAcceptanceTests(unittest.TestCase):
    def test_reasoning_only_challenge_cannot_be_solved_from_visible_input(self):
        nonce = "private-test-code"
        payload = live.recall_payload(live.FLASH, nonce)
        thought = payload["input"].pop(1)
        self.assertEqual(thought["type"], "reasoning")
        self.assertIn(nonce, thought["content"][0]["text"])
        self.assertNotIn(nonce, json.dumps(payload))

    def test_rejects_repaired_or_empty_reasoning_and_wrong_tool_pairs(self):
        live.verify_tool_loop(live.FLASH, *tool_loop(), ANSWER)
        for problem in ("empty", "changed", "reordered", "id", "same_image", "text", "wrong_tool"):
            with self.subTest(problem=problem):
                first, following = tool_loop()
                replay = following[0]
                if problem == "empty":
                    first[1][0]["content"][0]["text"] = " "
                    replay[1]["content"][0]["text"] = " "
                elif problem == "changed":
                    replay[1]["content"][0]["text"] += " "
                elif problem == "reordered":
                    replay[1], replay[2] = replay[2], replay[1]
                elif problem == "id":
                    replay[3]["call_id"] = "unrelated"
                elif problem == "same_image":
                    replay[3]["output"] = replay[0]["content"]
                elif problem == "text":
                    replay[3]["output"] = "I opened the image."
                else:
                    first[1][1]["arguments"] = json.dumps({"input": "tools.exec_command()"})
                with self.assertRaises(live.Rejected):
                    live.verify_tool_loop(live.FLASH, first, following, ANSWER)

    def test_replay_requires_typed_reasoning_exact_arguments_and_both_original_images(self):
        for key, value in (("id", "changed"), ("encrypted_content", "changed"), ("summary", ["changed"])):
            first, following = tool_loop()
            following[0][1][key] = value
            with self.assertRaisesRegex(live.Rejected, "reasoning_binding"):
                live.verify_tool_loop(live.FLASH, first, following, ANSWER)
        first, following = tool_loop()
        first[1][0]["content"][0]["type"] = following[0][1]["content"][0]["type"] = "output_text"
        with self.assertRaisesRegex(live.Rejected, "missing_reasoning"):
            live.verify_tool_loop(live.FLASH, first, following, ANSWER)
        first, following = tool_loop()
        following[0][2]["arguments"] = json.dumps({"input": "tools.view_image({path:'other.png'})"})
        with self.assertRaisesRegex(live.Rejected, "tool_pair"):
            live.verify_tool_loop(live.FLASH, first, following, ANSWER)
        for replacement in ("not-an-image", image_url("BRYG")):
            first, following = tool_loop()
            following[0][3]["output"][0]["image_url"] = replacement
            with self.assertRaisesRegex(live.Rejected, "image_roundtrip"):
                live.verify_tool_loop(live.FLASH, first, following, ANSWER)

    def test_cold_session_marker_alone_cannot_pass_history_replay(self):
        first, following = tool_loop()
        marker = {"type": "message", "role": "user", "content": "session marker"}
        with self.assertRaisesRegex(live.Rejected, "tool_pair"):
            live.verify_tool_loop(live.FLASH, first, ([marker], []), ANSWER)
        following[0].append(marker)
        following[0][3]["output"] = []
        with self.assertRaisesRegex(live.Rejected, "image_roundtrip"):
            live.verify_tool_loop(live.FLASH, first, following, ANSWER)

    def test_accepts_pro_only_when_file_value_was_in_tool_output(self):
        first, following = tool_loop()
        first[1][1]["arguments"] = following[0][2]["arguments"] = json.dumps({"input": "tools.exec_command()"})
        following[0][3]["output"] = "read from file: sample-value"
        live.verify_tool_loop(live.PRO, first, following, "sample-value")
        with self.assertRaisesRegex(live.Rejected, "file_roundtrip"):
            live.verify_tool_loop(live.PRO, first, following, "different-value")

    def test_concurrent_requests_need_simultaneous_upstream_ids_and_distinct_threads(self):
        rows = [{"response_id": "a", "context_key": "A", "started": 1, "finished": 4},
                {"response_id": "b", "context_key": "B", "started": 3, "finished": 8}]
        self.assertEqual(live.verify_overlap(rows, ["A", "B"], [{"a", "b"}]), 1000)
        with self.assertRaisesRegex(live.Rejected, "no_simultaneous_upstream_ids"):
            live.verify_overlap(rows, ["A", "B"], [{"a"}, {"b"}])
        with self.assertRaisesRegex(live.Rejected, "concurrent_threads"):
            live.verify_overlap(rows, ["A", "A"], [{"a", "b"}])
        rows[1]["started"] = 4
        with self.assertRaisesRegex(live.Rejected, "serialized_receipts"):
            live.verify_overlap(rows, ["A", "B"], [{"a", "b"}])

    @patch.object(live.subprocess, "run")
    def test_successful_output_cannot_mask_a_fork_or_code_mode_warning(self, run):
        thread = str(uuid4())
        run.return_value.returncode = 0
        run.return_value.stderr = ""
        run.return_value.stdout = "\n".join(map(json.dumps, [
            {"type": "thread.started", "thread_id": thread},
            {"type": "turn.started"},
            {"type": "item.completed", "item": {"type": "agent_message", "text": "answer"}},
            {"type": "turn.completed"},
        ]))
        args = ("entry", Path("."), {"CODEX_DEEPSEEK_PLATFORM_MODEL": live.FLASH}, "prompt", "answer")
        self.assertEqual(live.native_turn(*args, resume=thread), thread)
        self.assertEqual(run.call_args.args[0][1:5], ["--platform", live.FLASH, "-m", live.FLASH])
        with self.assertRaisesRegex(live.Rejected, "native_uuid"):
            live.native_turn(*args, resume=str(uuid4()))
        run.return_value.stderr = "model does not advertise Code Mode support"
        with self.assertRaisesRegex(live.Rejected, "code_mode_warning"):
            live.native_turn(*args, resume=thread)

    def test_wrong_model_or_mismatched_receipt_invalidates_wire_evidence(self):
        with TemporaryDirectory() as scratch:
            trace = Path(scratch)
            (trace / "test-request.json").write_text(json.dumps({
                "model": live.FLASH, "input": [], "reasoning": {"effort": "high"}, "stream": True}))
            row = {"id": "test", "response_id": "r"}
            event = {"type": "response.completed", "response": {
                "id": "r", "status": "completed", "model": live.FLASH, "output": []}}
            for key, value in (("model", live.PRO), ("id", "unrelated")):
                corrupted = {**event, "response": {**event["response"], key: value}}
                (trace / "test-upstream-events.jsonl").write_text(json.dumps(corrupted))
                with self.assertRaisesRegex(live.Rejected, "wire_identity"):
                    live.exchange(trace, row, live.FLASH)
            (trace / "test-upstream-events.jsonl").write_text(
                json.dumps({"type": "response.failed"}) + "\n" + json.dumps(event))
            with self.assertRaisesRegex(live.Rejected, "wire_terminal"):
                live.exchange(trace, row, live.FLASH)
            (trace / "test-upstream-events.jsonl").write_text(json.dumps(event))
            for bad in ({"reasoning": {"effort": "low"}}, {"stream": False}, {"metadata": {}}):
                request = {"model": live.FLASH, "input": [], "reasoning": {"effort": "high"}, "stream": True}
                (trace / "test-request.json").write_text(json.dumps({**request, **bad}))
                with self.assertRaisesRegex(live.Rejected, "wire_request"):
                    live.exchange(trace, row, live.FLASH)

    def test_late_success_cannot_hide_a_failed_attempt_or_another_route(self):
        with TemporaryDirectory() as scratch:
            home = Path(scratch)
            (home / "provider-state").mkdir()
            db = sqlite3.connect(home / "provider-state" / "adapter.sqlite")
            try:
                db.executescript("""
                    CREATE TABLE runtime_owners(native_pid, native_birth, closed);
                    CREATE TABLE receipts(provider, route_reason, status, upstream_status, response_id,
                                          started, finished);
                    INSERT INTO receipts VALUES ('deepseek-platform/deepseek-flash','platform/deepseek-flash',
                                                'failed',502,NULL,1,2);
                    INSERT INTO receipts VALUES ('deepseek-platform/deepseek-flash','platform/deepseek-flash',
                                                'completed',200,'ok',3,4);
                """)
                with self.assertRaisesRegex(live.Rejected, "receipt_terminal"):
                    live.read_receipts(home, live.FLASH)
                db.execute("UPDATE receipts SET provider='deepseek' WHERE started=1")
                db.commit()
                with self.assertRaisesRegex(live.Rejected, "official_route"):
                    live.read_receipts(home, live.FLASH)
            finally:
                db.close()
