#!/usr/bin/env python3
"""Тесты этапа 3.4: гибридный поиск (FTS+морфология / vector / RRF, k_const=60).

Корпус — 4 чанка; эмбеддинги — тестовая «концепт-модель» (стемы → оси смысла),
чтобы проверить vector-плечо и RRF без обращения к OpenAI.

Запуск:  python3 test_search.py
"""
from __future__ import annotations

import hashlib
import math
import tempfile
import unittest
from pathlib import Path

from morphology import stem_text
from vector_store import RRF_K, Chunk, SQLiteVecStore

# Тестовая «семантическая» модель: ось смысла → набор стемов.
CONCEPT_STEMS: dict[int, set[str]] = {
    0: {"арматур", "армирован", "армирова", "стержн"},  # арматура
    1: {"плит", "перекрыт", "панел", "монолитн"},        # плиты/перекрытия
    2: {"снегов", "нагрузк", "воздейств", "покрыт"},     # нагрузки
    3: {"надежн", "конструкц", "гост", "отказ"},         # надёжность
    4: {"фундамент", "основан", "грунт"},                # основания
}


def concept_embed(text: str, dim: int = 8) -> list[float]:
    """Детерминированный «семантический» эмбеддинг для тестов."""
    vec = [0.0] * dim
    for token in stem_text(text).split():
        for axis, stems in CONCEPT_STEMS.items():
            if token in stems:
                vec[axis] += 1.0
    if not any(vec):
        # текст без концептов — маленький детерминированный шум
        h = hashlib.sha256(text.encode("utf-8")).digest()
        vec = [((h[i] / 255.0) - 0.5) * 0.01 for i in range(dim)]
    norm = math.sqrt(sum(x * x for x in vec)) or 1.0
    return [x / norm for x in vec]


# Корпус (4 чанка)
SP20 = {
    "id": "sp20#0", "path": "rules/sp-20-13330.md", "chapter": "Снеговые нагрузки",
    "content": ("[sp-20 / Снеговые нагрузки] СП 20.13330.2016 Нагрузки и воздействия. "
                "Снеговые нагрузки на покрытия зданий принимают по приложению к своду правил."),
}
GOST = {
    "id": "gost#0", "path": "rules/gost-27751.md", "chapter": "Надёжность",
    "content": ("[gost / Надёжность] ГОСТ 27751 Надёжность строительных конструкций "
                "и оснований. Основные положения по расчёту."),
}
PLITA = {
    "id": "plita#0", "path": "books/armirovanie/plita.md", "chapter": "Подбор арматуры",
    "content": ("[armirovanie / Подбор арматуры] Подбор арматуры для плиты перекрытия "
                "выполняют по СП 63.13330.2018. Арматура плиты назначается по расчёту "
                "на прочность."),
}
PANELI = {
    "id": "paneli#0", "path": "books/armirovanie/paneli.md",
    "chapter": "Монолитные панели",
    "content": ("[armirovanie / Монолитные панели] Рекомендации по армированию "
                "монолитных панелей стержнями приведены для типовых решений."),
}


class HybridSearchTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.store = SQLiteVecStore(Path(self.tmp.name) / "index.db", dim=8)
        chunks = []
        for item in (SP20, GOST, PLITA, PANELI):
            chunks.append(Chunk(
                id=item["id"], path=item["path"], chapter=item["chapter"],
                content=item["content"],
                stemmed_content=stem_text(item["content"]),
                book_slug=item["path"].split("/")[1],
                chunk_index=0, tokens=max(1, len(item["content"]) // 4),
                embedding=concept_embed(item["content"]),
            ))
        self.store.upsert(chunks)

    def tearDown(self) -> None:
        self.store.close()
        self.tmp.cleanup()

    # 1. Точные термины: «СП 20.13330», «ГОСТ 27751» → FTS
    def test_exact_codes_fts(self) -> None:
        for query, expected in (("СП 20.13330", SP20["path"]),
                                ("ГОСТ 27751", GOST["path"])):
            fts = self.store.search_fts(query, 3)
            self.assertTrue(fts, f"FTS ничего не нашёл по {query!r}")
            self.assertEqual(fts[0].path, expected)
            self.assertEqual(fts[0].source, "fts")
            # гибрид с k=1: FTS-победитель остаётся первым
            hyb = self.store.search_hybrid(query, concept_embed(query), 1)
            self.assertEqual(hyb[0].path, expected)

    # 2. Морфология: «арматуры для плиты» → находит «арматура» через FTS
    def test_morphology_fts(self) -> None:
        fts = self.store.search_fts("арматуры для плиты", 3)
        self.assertTrue(fts)
        self.assertEqual(fts[0].path, PLITA["path"])
        # стоп-слово «для» отброшено, формы совпали (арматуры/арматура, плиты/плита)
        self.assertEqual(stem_text("арматуры для плиты"), stem_text("арматура плита"))
        self.assertTrue(self.store.search_fts("арматура плита", 3))
        # «армирование» (другой стем) в этом корпусе НЕ матчит «арматура» — честный FTS
        # (но найдётся vector-плечом — см. test_semantic_vector)

    # 3. Семантика: «подбор арматуры для плиты перекрытия» находит через vector
    def test_semantic_vector(self) -> None:
        query = "подбор арматуры для плиты перекрытия"
        qvec = concept_embed(query)
        vec = self.store.search_vector(qvec, 2)
        self.assertEqual({r.path for r in vec}, {PLITA["path"], PANELI["path"]})
        for r in vec:
            self.assertEqual(r.source, "vec")
            self.assertGreater(r.score, 0.9)
        # PANELI не содержит слов запроса — FTS его не видит,
        # но vector-плечо добавляет его в гибрид
        fts = self.store.search_fts(query, 5)
        self.assertEqual([r.path for r in fts], [PLITA["path"]])
        hyb = self.store.search_hybrid(query, qvec, 2)
        self.assertEqual(hyb[0].path, PLITA["path"])
        self.assertEqual(hyb[0].source, "both")
        self.assertEqual(hyb[1].path, PANELI["path"])
        self.assertEqual(hyb[1].source, "vec")

    # 4. Смешанный запрос: оба плеча дают вклад, RRF объединяет (k=3)
    def test_mixed_query_rrf(self) -> None:
        query = "СП 63.13330 арматура плиты"
        qvec = concept_embed(query)
        fts = self.store.search_fts(query, 3)
        self.assertEqual(fts[0].path, PLITA["path"])       # ранг 1 по FTS
        self.assertEqual(fts[1].path, SP20["path"])        # ранг 2 по FTS (слово «сп»)
        vec = self.store.search_vector(qvec, 3)
        self.assertEqual(vec[0].path, PLITA["path"])       # ранг 1 по vector
        self.assertEqual(vec[1].path, PANELI["path"])      # ранг 2 по vector
        hyb = self.store.search_hybrid(query, qvec, 3)
        self.assertEqual(len(hyb), 3)
        # RRF: PLITA = FTS#1 + VEC#1, SP20 = FTS#2, PANELI = VEC#2
        self.assertEqual(hyb[0].path, PLITA["path"])
        by_path = {r.path: r for r in hyb}
        self.assertEqual(by_path[PLITA["path"]].source, "both")
        self.assertAlmostEqual(by_path[PLITA["path"]].score,
                               round(1 / (RRF_K + 1) + 1 / (RRF_K + 1), 6), places=6)
        self.assertEqual(by_path[PANELI["path"]].source, "vec")
        self.assertEqual(by_path[SP20["path"]].source, "fts")
        self.assertAlmostEqual(by_path[PANELI["path"]].score,
                               round(1 / (RRF_K + 2), 6), places=6)
        self.assertAlmostEqual(by_path[SP20["path"]].score,
                               round(1 / (RRF_K + 2), 6), places=6)
        # порядок по score (убывание)
        scores = [r.score for r in hyb]
        self.assertEqual(scores, sorted(scores, reverse=True))

    # 5. «снеговые нагрузки покрытия» — FTS и vector согласны (оба → SP20)
    def test_snow_loads(self) -> None:
        query = "снеговые нагрузки покрытия"
        qvec = concept_embed(query)
        fts = self.store.search_fts(query, 3)
        self.assertEqual(fts[0].path, SP20["path"])
        self.assertEqual(self.store.search_vector(qvec, 1)[0].path, SP20["path"])
        hyb = self.store.search_hybrid(query, qvec, 3)
        self.assertEqual(hyb[0].path, SP20["path"])
        self.assertEqual(hyb[0].source, "both")
        self.assertAlmostEqual(hyb[0].score, round(2 / (RRF_K + 1), 6), places=6)

    # 6. «надёжность конструкций» — ё-нормализация + морфология (оба → GOST)
    def test_reliability(self) -> None:
        query = "надёжность конструкций"
        qvec = concept_embed(query)
        fts = self.store.search_fts(query, 3)
        self.assertTrue(fts)
        self.assertEqual(fts[0].path, GOST["path"])
        hyb = self.store.search_hybrid(query, qvec, 3)
        self.assertEqual(hyb[0].path, GOST["path"])
        self.assertEqual(hyb[0].source, "both")

    # 7. Формат результата и разумность сортировки
    def test_result_shape_and_sorting(self) -> None:
        query = "СП 63.13330 арматура плиты"
        hyb = self.store.search_hybrid(query, concept_embed(query), 4)
        self.assertTrue(hyb)
        scores = []
        for r in hyb:
            self.assertTrue(r.chunk_id and r.path and r.content)
            self.assertIn(r.source, ("fts", "vec", "both"))
            self.assertGreater(r.score, 0.0)
            scores.append(r.score)
        self.assertEqual(scores, sorted(scores, reverse=True))
        # чанк, найденный обоими плечами, выше чанков, найденных одним плечом
        both_scores = [r.score for r in hyb if r.source == "both"]
        single_scores = [r.score for r in hyb if r.source != "both"]
        if both_scores and single_scores:
            self.assertGreater(min(both_scores), max(single_scores))
        # k ограничивает выдачу
        self.assertLessEqual(len(self.store.search_hybrid(query, concept_embed(query), 1)), 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)
