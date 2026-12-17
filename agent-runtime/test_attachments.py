#!/usr/bin/env python3
"""Тесты вложений в рантайме: формат текста, история, vision, llm_client.

Запуск из agent-runtime:  python3 test_attachments.py
"""
from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

import context_builder as cb
from llm_client import LLMClient, _anthropic_content, _flatten_for_text_only, _message_text


class AttachmentFormatTests(unittest.TestCase):
    def test_prefers_full_text_and_truncates(self) -> None:
        full = "Начало " + ("x" * 5000) + " КОНЕЦ-ФАЙЛА"
        atts = [{"id": 1, "filename": "doc.pdf", "kind": "doc", "size": 1000,
                 "text_preview": "краткий", "text_content": full,
                 "note": "PDF: извлечено"}]
        out = cb.format_user_content("Проверь файл", atts, text_budget=2000)
        self.assertIn("Проверь файл", out)
        self.assertIn("Начало", out)
        self.assertIn("обрезан", out)
        self.assertNotIn("КОНЕЦ-ФАЙЛА", out)
        self.assertIn("PDF: извлечено", out)
        # полный текст без обрезки, если укладывается в бюджет
        atts2 = [{"id": 2, "filename": "a.txt", "kind": "text", "size": 10,
                  "text_preview": "preview", "text_content": "ПОЛНЫЙ ТЕКСТ ФАЙЛА"}]
        out2 = cb.format_user_content("", atts2, text_budget=1000)
        self.assertIn("ПОЛНЫЙ ТЕКСТ ФАЙЛА", out2)
        self.assertNotIn("preview", out2)

    def test_budget_shared_between_files(self) -> None:
        atts = [
            {"id": 1, "filename": "a.txt", "kind": "text", "size": 1,
             "text_content": "A" * 1000},
            {"id": 2, "filename": "b.txt", "kind": "text", "size": 1,
             "text_content": "B" * 1000},
        ]
        out = cb.format_user_content("", atts, text_budget=600)
        self.assertIn("A" * 300, out)
        self.assertIn("B" * 300, out)
        self.assertNotIn("A" * 400, out)

    def test_image_notes_vision_modes(self) -> None:
        att = [{"id": 7, "filename": "plan.png", "kind": "image", "size": 100,
                "mime": "image/png", "text_content": "", "note": "PNG 10×10"}]
        no_vis = cb.format_user_content("Смотри", att, vision_available=False)
        self.assertIn("OCR/vision недоступны", no_vis)
        vis = cb.format_user_content("Смотри", att, vision_available=True,
                                     vision_included_ids={7})
        self.assertIn("vision", vis)
        self.assertIn("передано модели", vis)


class HistoryVisionTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        base = Path(self.tmp.name)
        self.root = base / "knowledge"
        self.root.mkdir()
        (self.root / "INDEX.md").write_text("# INDEX\n", encoding="utf-8")
        self.no_db = str(base / "no-index.db")

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_history_keeps_file_text_for_followup(self) -> None:
        hist = [
            {"role": "user", "content": "Вот файл", "attachments": [
                {"id": 1, "filename": "rule.pdf", "kind": "doc", "size": 500,
                 "text_content": "УНИКАЛЬНЫЙ ТЕКСТ ПРАВИЛА 42"}]},
            {"role": "assistant", "content": "Вижу правило."},
        ]
        msgs = cb.build_work_messages("А что сказано про 42?", hist, self.root,
                                      index_db_path=self.no_db)
        hist_texts = [m.get("content") for m in msgs
                      if m["role"] in ("user", "assistant")
                      and isinstance(m.get("content"), str)]
        self.assertTrue(any("УНИКАЛЬНЫЙ ТЕКСТ ПРАВИЛА 42" in t for t in hist_texts))
        self.assertEqual(msgs[-1]["role"], "user")
        self.assertEqual(msgs[-1]["content"], "А что сказано про 42?")

    def test_history_budget_truncates_old_attachment(self) -> None:
        hist = [{"role": "user", "content": "Файл", "attachments": [
            {"id": 1, "filename": "big.txt", "kind": "text", "size": 1,
             "text_content": "Q" * (cb.ATTACH_TEXT_BUDGET_HISTORY + 5000)}]}]
        msgs = cb.build_work_messages("Вопрос", hist, self.root,
                                      index_db_path=self.no_db)
        text = "\n".join(str(m.get("content")) for m in msgs)
        self.assertIn("обрезан", text)

    def test_current_user_message_multimodal(self) -> None:
        imgs = [{"data_url": "data:image/png;base64,AAAA", "filename": "p.png"}]
        msgs = cb.build_learning_messages("Что на схеме?", [], self.root,
                                          index_db_path=self.no_db,
                                          user_images=imgs, vision_available=True)
        msg = msgs[-1]
        self.assertEqual(msg["role"], "user")
        self.assertIsInstance(msg["content"], list)
        self.assertEqual(msg["content"][0], {"type": "text", "text": "Что на схеме?"})
        self.assertEqual(msg["content"][1]["type"], "image_url")
        self.assertTrue(msg["content"][1]["image_url"]["url"].startswith(
            "data:image/png;base64,"))

    def test_vision_capability(self) -> None:
        self.assertTrue(cb.model_supports_vision("openai", "gpt-4o"))
        self.assertTrue(cb.model_supports_vision("openai", "gpt-4o-mini"))
        self.assertFalse(cb.model_supports_vision("openai_compatible", "deepseek-chat"))
        self.assertFalse(cb.model_supports_vision("openai", "gpt-3.5-turbo"))
        self.assertTrue(cb.model_supports_vision("anthropic", "claude-3-5-sonnet"))


class LlmContentTests(unittest.TestCase):
    def test_helpers(self) -> None:
        content = [{"type": "text", "text": "привет"},
                   {"type": "image_url",
                    "image_url": {"url": "data:image/png;base64,QUJD"}}]
        self.assertEqual(_message_text(content), "привет")
        ann = _anthropic_content(content)
        self.assertEqual(ann[0], {"type": "text", "text": "привет"})
        self.assertEqual(ann[1]["type"], "image")
        self.assertEqual(ann[1]["source"]["media_type"], "image/png")
        flat = _flatten_for_text_only([{"role": "user", "content": content}])
        self.assertEqual(flat[0]["content"], "привет")

    def test_mock_with_multimodal_content(self) -> None:
        llm = LLMClient(mock=True)
        res = llm.chat([{"role": "user", "content": [
            {"type": "text", "text": "Что на картинке?"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]}],
            tools=None, model="gpt-4o")
        self.assertIn("Что на картинке", res.content)

    def test_openai_payload_keeps_image_parts(self) -> None:
        captured: dict = {}
        llm = LLMClient()

        def fake_post(url, headers, body):
            captured["url"] = url
            captured["body"] = body
            return {"choices": [{"message": {"content": "ok"}}],
                    "usage": {"prompt_tokens": 1, "completion_tokens": 1}}

        llm._post = fake_post  # type: ignore[method-assign]
        msgs = [{"role": "user", "content": [
            {"type": "text", "text": "x"},
            {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}]}]
        old = os.environ.get("OPENAI_API_KEY")
        os.environ["OPENAI_API_KEY"] = "sk-test"
        try:
            res = llm._openai(msgs, None, "gpt-4o")
        finally:
            if old is None:
                os.environ.pop("OPENAI_API_KEY", None)
            else:
                os.environ["OPENAI_API_KEY"] = old
        self.assertEqual(res.content, "ok")
        sent = captured["body"]["messages"][0]["content"]
        self.assertEqual(sent[1]["type"], "image_url")
        self.assertTrue(sent[1]["image_url"]["url"].startswith("data:image/png;base64,"))


if __name__ == "__main__":
    unittest.main(verbosity=2)
