"""离线验收选段阅读步骤、上下文和多轮追问。

    python backend/scripts/smoke_reading.py
"""

import json
import sys
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest.mock import patch
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from app.api import ai as ai_api
from app.config import settings
from app.db import init_db, read, tx
from app.services import ai, highlights, llm, search

INVERTED = "There, hidden beneath the farms, lies what experts believe was the capital."
FRAGMENT = "The sudden traffic surge beginning around 8 a.m."
PARAGRAPH = "The plan seemed affordable. Yet few workers joined."
BEFORE = "The experts pointed to a cluster of villages."
AFTER = "Monday crashed the app."


def completion(content):
    return llm.LLMResult(content, json.dumps(content), llm.model_name())


def guide(text):
    return {
        "translation": "译文",
        "reading": {
            "paragraph_link_cn": "",
            "units": [{"text": text, "steps": [{"quote": text, "explanation_cn": "阅读提示"}]}],
        },
        "grammar_points": [{"pattern": "There + verb + subject", "category": "倒装",
                            "explain_cn": "先找谓语，再找后面的主语。"}],
    }


def sse(response):
    response.raise_for_status()
    return {
        frame.splitlines()[0].removeprefix("event: "): json.loads(frame.splitlines()[1][6:])
        for frame in response.text.strip().split("\n\n") if frame.startswith("event: ")
    }


class ReadingSmoke(unittest.TestCase):
    def setUp(self):
        temp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.enterContext(patch.object(settings, "db_path", temp / "test.db"))
        self.enterContext(patch.object(settings, "data_dir", temp))
        self.enterContext(patch.object(settings, "llm_api_key", "unused-test-key"))
        init_db()
        with tx() as conn:
            conn.execute("INSERT INTO articles (id,url,canonical_url,created_at) "
                         "VALUES (1,'https://example.com','https://example.com','2026-01-01')")
            conn.executemany(
                "INSERT INTO blocks (id,article_id,block_uid,order_index,type,text) VALUES (?,1,?,?,'para',?)",
                [(i, str(i), i, text) for i, text in enumerate([
                    "Distant " * 200, BEFORE + " " + INVERTED, FRAGMENT + " " + AFTER,
                    PARAGRAPH, "Other " * 200,
                ], 1)],
            )
        self.highlight = highlights.create_highlight(
            1, 2, len(BEFORE) + 1, len(BEFORE) + 1 + len(INVERTED),
        )
        app = FastAPI()
        app.include_router(ai_api.router)
        self.client = self.enterContext(TestClient(app))

    def explain(self, text=INVERTED, block_id=2, highlight_id=None):
        payload = dict(article_id=1, block_id=block_id, text=text, highlight_id=highlight_id)
        response = self.client.post("/api/ai/explain", json=payload)
        response.raise_for_status()
        return response.json()

    def stub_explain(self, text=INVERTED, result=None):
        content = guide(text) if result is None else result

        def call(system, user, *, validate, on_delta, **kwargs):
            validate(content)
            if on_delta:
                on_delta("{")
            return completion(content)

        return patch.object(llm, "chat_json", side_effect=call)

    def test_context_cache_and_reading_steps(self):
        result = guide(INVERTED)
        steps = result["reading"]["units"][0]["steps"]
        steps.insert(0, {"quote": "The warehouses", "explanation_cn": "不在原文的引文"})
        with self.stub_explain(result=result) as model:
            first = self.explain(highlight_id=self.highlight["id"])
            frames = sse(self.client.post("/api/ai/stream", json={
                "kind": "explain", "article_id": 1, "text": INVERTED, "block_id": 2,
                "highlight_id": self.highlight["id"],
            }))
            self.assertNotIn("delta", frames)
            self.assertEqual(frames["done"]["result"], first["result"])
            self.assertTrue(frames["done"]["cached"])
            self.assertEqual(first["enrolled"], {"points": 1})
            self.assertEqual(self.explain()["source"], "cache")
            self.assertEqual(model.call_count, 1)
            prompt = model.call_args.args[1]
            self.assertIn(BEFORE, prompt)
            self.assertIn(AFTER, prompt)
            self.assertEqual(len(first["result"]["reading"]["units"][0]["steps"]), 1)

        with self.stub_explain(FRAGMENT) as model:
            self.explain(FRAGMENT, block_id=3)
            self.assertIn(AFTER, model.call_args.args[1])

        result = guide(PARAGRAPH)
        result["reading"] = {
            "paragraph_link_cn": "前一句说计划可负担，后一句用 Yet 引出实际参与少。",
            "units": [guide(sentence)["reading"]["units"][0] for sentence in
                      ["Yet few workers joined.", "The plan seemed affordable."]],
        }
        with self.stub_explain(PARAGRAPH, result):
            reading = self.explain(PARAGRAPH, block_id=4)["result"]["reading"]
            self.assertIn("Yet", reading["paragraph_link_cn"])
            self.assertEqual(reading["units"][0]["text"], "The plan seemed affordable.")

    def test_translation_alone_retries_and_is_not_cached(self):
        selection = dict(article_id=1, block_id=2, text=INVERTED)
        with patch.object(llm, "_post_once",
                          return_value=('{"translation":"译文"}', {"finish_reason": "stop"}, {})) as model:
            response = self.client.post("/api/ai/explain", json=selection)
        self.assertEqual(response.status_code, 502)
        self.assertGreater(model.call_count, 1)
        self.assertEqual(self.client.get("/api/ai/logs").json()["total"], 0)

    def test_follow_ups_keep_snapshot_chain_and_history(self):
        with self.stub_explain():
            root = self.explain(highlight_id=self.highlight["id"])["ai_log_id"]
        with tx() as conn:
            conn.execute("UPDATE blocks SET text = 'Changed after the explanation' WHERE id = 2")

        endpoint = f"/api/ai/logs/{root}/follow-ups"
        payload = {"question": "为什么这里是 lies？", "request_id": str(uuid4())}

        def answer(system, user, *, validate, **kwargs):
            context = json.loads(user)
            self.assertEqual(context["原始选区"], INVERTED)
            self.assertIn(BEFORE, context["选区附近的原文"])
            content = {"answer": "**inversion** 先找 lies，再看后面的主语。"}
            if context["当前问题"].startswith("换成"):
                self.assertEqual(context["最近问答"][0]["问题"], payload["question"])
                self.assertIn("inversion", context["最近问答"][0]["回答"])
                content = {"answer": "What experts believe was the capital lies there."}
            validate(content)
            return completion(content)

        with patch.object(llm, "chat_json", side_effect=answer) as model:
            first = sse(self.client.post(endpoint, json=payload))["done"]
            self.assertEqual(first["answer"], "inversion 先找 lies，再看后面的主语。")
            repeated = sse(self.client.post(endpoint, json=payload))["done"]
            self.assertEqual(first, repeated)
            second = sse(self.client.post(endpoint, json={
                "question": "换成正常语序怎么写？", "request_id": str(uuid4()),
                "after_log_id": first["id"],
            }))["done"]
            conflict = sse(self.client.post(endpoint, json={**payload, "request_id": str(uuid4())}))
            self.assertEqual(conflict["error"]["status"], 409)
            self.assertEqual(model.call_count, 2)
        self.assertEqual(self.client.get(endpoint).json(), {"items": [first, second], "pending": False})
        history = self.client.get("/api/ai/logs").json()
        self.assertEqual(history["total"], 1)
        self.assertEqual(history["items"][0]["selection_text"], INVERTED)
        self.assertEqual(search.search_all("inversion")["ai"][0]["highlight_id"], self.highlight["id"])
        with read() as conn:
            self.assertEqual(conn.execute("SELECT COUNT(*) FROM grammar_points").fetchone()[0], 1)
        self.assertEqual(self.client.delete(f"/api/ai/logs/{root}?with_highlight=true").status_code, 200)
        self.assertEqual(self.client.get(endpoint).status_code, 404)
        self.assertEqual(search.search_all("inversion")["ai"], [])

    def test_late_answer_cannot_overwrite_newer_conversation(self):
        with self.stub_explain():
            root = self.explain()["ai_log_id"]
        started, release = threading.Event(), threading.Event()

        def answer(system, user, **kwargs):
            if json.loads(user)["当前问题"] == "先问":
                started.set()
                if not release.wait(5):
                    raise TimeoutError("未完成并发验收")
            return completion({"answer": "答案"})

        with patch.object(llm, "chat_json", side_effect=answer), ThreadPoolExecutor() as executor:
            token = str(uuid4())
            future = executor.submit(ai.ask_follow_up, root, "先问", token, None)
            try:
                self.assertTrue(started.wait(5))
                self.assertEqual(ai.follow_up_history(root), {"items": [], "pending": True})
                with self.assertRaises(ai.FollowUpError):
                    ai.ask_follow_up(root, "先问", token, None)
                winner = ai.ask_follow_up(root, "后问", str(uuid4()), None)
            finally:
                release.set()
            with self.assertRaises(ai.FollowUpError) as conflict:
                future.result()
            self.assertEqual(conflict.exception.status, 409)
        self.assertEqual(ai.follow_up_history(root), {"items": [winner], "pending": False})

    def test_legacy_record_remains_readable(self):
        with tx() as conn:
            log_id = ai._save_log(
                conn, article_id=1, highlight_id=self.highlight["id"], prompt_type="explain",
                h="legacy", input_text=INVERTED + "\n---\n" + BEFORE,
                output_json='{"translation":"旧译文","skeleton":"lies"}', model="legacy", source="llm",
            )
            conn.execute("UPDATE ai_logs SET prompt_version='m8.0' WHERE id=?", (log_id,))
        legacy = self.client.get("/api/ai/logs").json()["items"][0]
        self.assertEqual(legacy["selection_text"], INVERTED)
        self.assertEqual(legacy["result"]["skeleton"], "lies")
        with self.stub_explain() as model:
            current = self.explain(highlight_id=self.highlight["id"])
            self.assertNotEqual(current["ai_log_id"], log_id)
            self.assertEqual(model.call_count, 1)


if __name__ == "__main__":
    unittest.main()
