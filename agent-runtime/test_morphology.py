#!/usr/bin/env python3
"""Тесты этапа 3.2: морфология (Snowball) — стемминг текста и запросов.

Запуск:  python3 test_morphology.py
"""
from __future__ import annotations

import unittest

from morphology import STOP_WORDS_RU, stem_query, stem_text


class MorphologyTests(unittest.TestCase):
    def test_books_forms_equal(self) -> None:
        self.assertEqual(stem_text("книги"), "книг")
        self.assertEqual(stem_text("книга"), "книг")
        self.assertEqual(stem_text("книги"), stem_text("книга"))

    def test_rebar_forms_equal(self) -> None:
        self.assertEqual(stem_text("арматуры"), "арматур")
        self.assertEqual(stem_text("арматура"), "арматур")
        self.assertEqual(stem_text("арматуры"), stem_text("арматура"))

    def test_sp_code_preserved(self) -> None:
        self.assertEqual(stem_text("СП 20.13330"), "сп 20.13330")
        self.assertEqual(stem_text("СП 63.13330.2018"), "сп 63.13330.2018")
        self.assertEqual(stem_text("2.01.07-85"), "2.01.07-85")

    def test_gost_code_preserved(self) -> None:
        self.assertEqual(stem_text("ГОСТ 27751"), "гост 27751")

    def test_mixed_text(self) -> None:
        # «ЛИРА-САПР и reinforcement»: дефисное слово делится, стоп-слово «и»
        # отбрасывается, латиница стеммируется английским Snowball-стеммером.
        self.assertEqual(stem_text("ЛИРА-САПР и reinforcement"), "лир сапр reinforc")
        self.assertEqual(stem_text("reinforcement concrete"), "reinforc concret")

    def test_stop_words_dropped(self) -> None:
        # «для» — стоп-слово: до стемминга отбрасывается
        self.assertEqual(stem_text("арматура для плиты перекрытия"),
                         "арматур плит перекрыт")
        for w in ("и", "в", "на", "с", "по", "для", "что", "это"):
            self.assertIn(w, STOP_WORDS_RU)
            self.assertEqual(stem_text(w), "")

    def test_case_and_yo(self) -> None:
        self.assertEqual(stem_text("АРМАТУРА"), "арматур")
        # ё нормализуется в е; запрос и текст обрабатываются одинаково
        self.assertEqual(stem_text("расчёт"), stem_text("расчет"))

    def test_empty(self) -> None:
        self.assertEqual(stem_text(""), "")
        self.assertEqual(stem_query(""), "")
        self.assertEqual(stem_text("   ,.;:!?  "), "")

    def test_query_same_as_text(self) -> None:
        for s in ("Книги", "арматуры для плиты", "СП 20.13330", "ГОСТ 27751"):
            self.assertEqual(stem_query(s), stem_text(s))


if __name__ == "__main__":
    unittest.main(verbosity=2)
