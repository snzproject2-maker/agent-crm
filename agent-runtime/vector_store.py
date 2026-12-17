"""Векторное хранилище знаний «Второй мозг»: sqlite-vec + FTS5 (морфология Snowball).

Хранилище — отдельный файл БД ``agent-brain/index.db`` (derived, gitignored).
Интерфейс ``VectorStore`` абстрагирует движок: позже его можно заменить
на Qdrant без переписывания рантайма.

Таблицы:
  chunks      — чанки: id, path, book_slug, chapter, chunk_index, content,
                stemmed_content, tokens, created_at
  vec_chunks  — vec0 (sqlite-vec): chunk_id PK, embedding float[dim] (cosine),
                path, book_slug, chapter
  chunks_fts  — FTS5 (unicode61): stemmed_content, path, chapter;
                rowid = chunks.rowid (связь с chunks)
  index_meta  — key/value: model, dim, last_indexed, count, stemmer
"""
from __future__ import annotations

import sqlite3
import sys
from abc import ABC, abstractmethod
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

DEFAULT_MODEL = "text-embedding-3-small"
DEFAULT_DIM = 1536
DEFAULT_STEMMER = "russian"
RRF_K = 60  # константа сглаживания RRF (Reciprocal Rank Fusion)


class VectorStoreError(RuntimeError):
    """Ошибка окружения или хранилища — с понятным сообщением для оператора."""


# ---------------------------------------------------------------------------
# Проверки окружения при старте
# ---------------------------------------------------------------------------

def check_environment() -> dict:
    """Проверить доступность окружения векторного слоя при старте.

    Проверяется: ``sqlite3.Connection.enable_load_extension``, пакет
    ``sqlite_vec`` (и загрузка расширения), встроенный FTS5, пакет ``pystemmer``.

    Возвращает словарь с версиями. Бросает :class:`VectorStoreError` с
    инструкцией по исправлению, если чего-то не хватает.
    """
    info: dict = {"python": sys.version.split()[0], "sqlite": sqlite3.sqlite_version}

    try:
        import sqlite_vec  # type: ignore  # noqa: F401
    except ImportError as exc:
        raise VectorStoreError(
            "Не установлен пакет sqlite-vec. Установка: `pip install sqlite-vec` "
            "(например, через uv: `uv pip install sqlite-vec`)."
        ) from exc

    try:
        import Stemmer  # type: ignore  # noqa: F401  (pystemmer)
    except ImportError as exc:
        raise VectorStoreError(
            "Не установлен пакет pystemmer (Snowball-стеммер для русского). "
            "Установка: `pip install pystemmer` (например: `uv pip install pystemmer`)."
        ) from exc

    con = sqlite3.connect(":memory:")
    try:
        if not hasattr(con, "enable_load_extension"):
            raise VectorStoreError(
                "В этой сборке Python у sqlite3 отключён enable_load_extension "
                "(нужен для sqlite-vec). Используйте системный Python 3.10+ на Linux "
                "(например /usr/bin/python3), собранный с поддержкой загрузки расширений."
            )
        try:
            con.enable_load_extension(True)
            sqlite_vec.load(con)
            con.enable_load_extension(False)
            info["sqlite_vec"] = con.execute("SELECT vec_version()").fetchone()[0]
        except Exception as exc:  # noqa: BLE001 — превращаем в понятную ошибку
            raise VectorStoreError(
                "Не удалось загрузить расширение sqlite-vec "
                f"(enable_load_extension/sqlite_vec.load): {exc}. "
                "Проверьте сборку Python и установку пакета sqlite-vec."
            ) from exc
        try:
            con.execute("CREATE VIRTUAL TABLE _fts_check USING fts5(x)")
        except Exception as exc:  # noqa: BLE001
            raise VectorStoreError(
                "Встроенный FTS5 в этой сборке SQLite недоступен: "
                f"{exc}. Нужен SQLite с включённым FTS5."
            ) from exc
    finally:
        con.close()

    info["fts5"] = True
    info["pystemmer"] = True
    return info


# ---------------------------------------------------------------------------
# Модели данных
# ---------------------------------------------------------------------------

@dataclass
class Chunk:
    """Чанк знания (единица индексации и поиска)."""

    id: str
    path: str
    content: str
    stemmed_content: str = ""
    book_slug: str = ""
    chapter: str = ""
    chunk_index: int = 0
    tokens: int = 0
    embedding: list[float] | None = None


@dataclass
class Result:
    """Результат поиска (FTS / вектор / гибрид)."""

    chunk_id: str
    path: str
    chapter: str
    content: str
    score: float
    source: str = ""  # fts | vec | both
    book_slug: str = ""


# ---------------------------------------------------------------------------
# Интерфейс хранилища
# ---------------------------------------------------------------------------

class VectorStore(ABC):
    """Интерфейс векторного хранилища.

    Реализация по умолчанию — :class:`SQLiteVecStore` (sqlite-vec + FTS5).
    Позволяет позже заменить движок (например, на Qdrant) без переписывания
    рантайма.
    """

    @abstractmethod
    def upsert(self, chunks: list[Chunk]) -> None:
        """Вставить/обновить чанки (идемпотентно по chunk.id)."""

    @abstractmethod
    def search_vector(self, embedding: list[float], k: int = 5) -> list[Result]:
        """KNN-поиск по вектору запроса."""

    @abstractmethod
    def search_fts(self, query: str, k: int = 5) -> list[Result]:
        """Полнотекстовый поиск (FTS5 по стеммированным столбцам)."""

    @abstractmethod
    def search_hybrid(self, query: str, embedding: list[float], k: int = 5) -> list[Result]:
        """Гибридный поиск: FTS + вектор, слияние RRF (k_const=60)."""

    @abstractmethod
    def delete_by_path(self, path: str) -> None:
        """Удалить все чанки файла (path)."""

    @abstractmethod
    def clear(self) -> None:
        """Удалить все чанки (полная пересборка индекса)."""

    @abstractmethod
    def stats(self) -> dict:
        """Статистика индекса: count, last_indexed, model, dim (+ stemmer, size_mb)."""


# ---------------------------------------------------------------------------
# Вспомогательные функции
# ---------------------------------------------------------------------------

def _stem_query(query: str) -> str:
    """Стемминг поискового запроса (модуль morphology, этап 3.2).

    Пока модуля нет — простой fallback (нижний регистр).
    """
    try:
        from morphology import stem_query  # импорт внутри — модуль появится на этапе 3.2
    except ImportError:
        return query.lower()
    return stem_query(query)


def build_fts_match(query_tokens: list[str]) -> str:
    """Собрать FTS5 MATCH-выражение из стеммированных токенов (OR по токенам).

    Каждый токен оборачивается в кавычки (фразовый поиск): так сохраняется
    соседство частей кодов вида ``20.13330`` после токенизации unicode61.
    """
    parts = ['"' + t.replace('"', "") + '"' for t in query_tokens]
    return " OR ".join(parts)


def rrf_fuse(fts_results: list[Result], vec_results: list[Result], k: int,
             k_const: int = RRF_K) -> list[Result]:
    """Слияние результатов двух плеч по RRF: score = Σ 1/(k_const + rank).

    rank начинается с 1 в каждом списке; source: fts | vec | both.
    """
    merged: dict[str, Result] = {}
    scores: dict[str, float] = {}

    for rank, res in enumerate(fts_results, 1):
        cid = res.chunk_id
        scores[cid] = scores.get(cid, 0.0) + 1.0 / (k_const + rank)
        if cid in merged:
            if merged[cid].source != "fts":
                merged[cid].source = "both"
        else:
            merged[cid] = Result(res.chunk_id, res.path, res.chapter, res.content,
                                  0.0, source="fts", book_slug=res.book_slug)

    for rank, res in enumerate(vec_results, 1):
        cid = res.chunk_id
        scores[cid] = scores.get(cid, 0.0) + 1.0 / (k_const + rank)
        if cid in merged:
            if merged[cid].source in ("fts", "vec"):
                merged[cid].source = "both"
        else:
            merged[cid] = Result(res.chunk_id, res.path, res.chapter, res.content,
                                  0.0, source="vec", book_slug=res.book_slug)

    out: list[Result] = []
    for cid, res in merged.items():
        res.score = round(scores[cid], 6)
        out.append(res)
    out.sort(key=lambda r: r.score, reverse=True)
    return out[:max(k, 0)]


# ---------------------------------------------------------------------------
# Реализация: SQLite + sqlite-vec + FTS5
# ---------------------------------------------------------------------------

class SQLiteVecStore(VectorStore):
    """Векторное хранилище в отдельном файле SQLite (``agent-brain/index.db``)."""

    def __init__(self, db_path: str | Path, *,
                 model: str = DEFAULT_MODEL,
                 dim: int = DEFAULT_DIM,
                 stemmer: str = DEFAULT_STEMMER) -> None:
        self.env = check_environment()
        self.db_path = Path(db_path)
        self.model = model
        self.dim = int(dim)
        self.stemmer = stemmer
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._con = self._connect()
        self._init_schema()

    # --- подключение/схема ---------------------------------------------------
    def _connect(self) -> sqlite3.Connection:
        import sqlite_vec
        con = sqlite3.connect(str(self.db_path), timeout=10)
        con.enable_load_extension(True)
        try:
            sqlite_vec.load(con)
        finally:
            con.enable_load_extension(False)
        con.execute("PRAGMA journal_mode=WAL")
        return con

    def _init_schema(self) -> None:
        con = self._con
        con.executescript(f"""
CREATE TABLE IF NOT EXISTS chunks (
    id TEXT PRIMARY KEY,
    path TEXT NOT NULL,
    book_slug TEXT NOT NULL DEFAULT '',
    chapter TEXT NOT NULL DEFAULT '',
    chunk_index INTEGER NOT NULL DEFAULT 0,
    content TEXT NOT NULL,
    stemmed_content TEXT NOT NULL DEFAULT '',
    tokens INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_chunks_path ON chunks(path);

CREATE VIRTUAL TABLE IF NOT EXISTS vec_chunks USING vec0(
    chunk_id TEXT PRIMARY KEY,
    embedding float[{self.dim}] distance_metric=cosine,
    path TEXT,
    book_slug TEXT,
    chapter TEXT,
    chunk_size=64
);

CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(
    stemmed_content, path, chapter, tokenize='unicode61'
);

CREATE TABLE IF NOT EXISTS index_meta (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);
""")
        for key, value in (("model", self.model),
                           ("dim", str(self.dim)),
                           ("stemmer", self.stemmer)):
            con.execute("INSERT OR IGNORE INTO index_meta(key, value) VALUES (?, ?)",
                        (key, value))
        con.commit()

    # --- запись ------------------------------------------------------------
    def upsert(self, chunks: list[Chunk]) -> None:
        if not chunks:
            return
        import sqlite_vec
        con = self._con
        now = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
        try:
            for ch in chunks:
                # идемпотентность: убираем прежнюю версию чанка с тем же id
                old = con.execute("SELECT rowid FROM chunks WHERE id = ?", (ch.id,)).fetchall()
                for (rid,) in old:
                    con.execute("DELETE FROM chunks_fts WHERE rowid = ?", (rid,))
                con.execute("DELETE FROM chunks WHERE id = ?", (ch.id,))
                con.execute("DELETE FROM vec_chunks WHERE chunk_id = ?", (ch.id,))

                cur = con.execute(
                    "INSERT INTO chunks(id, path, book_slug, chapter, chunk_index, "
                    "content, stemmed_content, tokens, created_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?)",
                    (ch.id, ch.path, ch.book_slug, ch.chapter, int(ch.chunk_index),
                     ch.content, ch.stemmed_content, int(ch.tokens), now),
                )
                con.execute(
                    "INSERT INTO chunks_fts(rowid, stemmed_content, path, chapter) "
                    "VALUES (?,?,?,?)",
                    (cur.lastrowid, ch.stemmed_content or ch.content.lower(),
                     ch.path, ch.chapter),
                )
                if ch.embedding is not None:
                    if len(ch.embedding) != self.dim:
                        raise VectorStoreError(
                            f"Чанк {ch.id}: размерность эмбеддинга {len(ch.embedding)} "
                            f"не совпадает с dim={self.dim}")
                    con.execute(
                        "INSERT INTO vec_chunks(chunk_id, embedding, path, book_slug, chapter) "
                        "VALUES (?,?,?,?,?)",
                        (ch.id, sqlite_vec.serialize_float32(list(ch.embedding)),
                         ch.path, ch.book_slug, ch.chapter),
                    )
            con.commit()
        except Exception:
            con.rollback()
            raise

    def delete_by_path(self, path: str) -> None:
        con = self._con
        try:
            rows = con.execute("SELECT rowid FROM chunks WHERE path = ?", (path,)).fetchall()
            for (rid,) in rows:
                con.execute("DELETE FROM chunks_fts WHERE rowid = ?", (rid,))
            con.execute("DELETE FROM vec_chunks WHERE path = ?", (path,))
            con.execute("DELETE FROM chunks WHERE path = ?", (path,))
            con.commit()
        except Exception:
            con.rollback()
            raise

    def clear(self) -> None:
        con = self._con
        try:
            con.execute("DELETE FROM chunks")
            con.execute("DELETE FROM chunks_fts")
            con.execute("DELETE FROM vec_chunks")
            con.commit()
        except Exception:
            con.rollback()
            raise

    # --- поиск --------------------------------------------------------------
    def search_fts(self, query: str, k: int = 5) -> list[Result]:
        if k <= 0:
            return []
        stemmed = _stem_query(query)
        tokens = [t for t in stemmed.split() if any(c.isalnum() for c in t)]
        if not tokens:
            return []
        match_expr = build_fts_match(tokens)
        rows = self._con.execute(
            """
            SELECT c.id, c.path, c.chapter, c.content, c.book_slug, sub.bm
            FROM (
                SELECT rowid AS rid, bm25(chunks_fts) AS bm
                FROM chunks_fts
                WHERE chunks_fts MATCH ?
                ORDER BY bm
                LIMIT ?
            ) sub
            JOIN chunks c ON c.rowid = sub.rid
            ORDER BY sub.bm
            """,
            (match_expr, int(k)),
        ).fetchall()
        return [
            Result(chunk_id=cid, path=path, chapter=chapter, content=content,
                   score=round(-float(bm), 6), source="fts", book_slug=book_slug)
            for cid, path, chapter, content, book_slug, bm in rows
        ]

    def search_vector(self, embedding: list[float], k: int = 5) -> list[Result]:
        if k <= 0:
            return []
        if len(embedding) != self.dim:
            raise VectorStoreError(
                f"размерность вектора запроса {len(embedding)} не совпадает с dim={self.dim}")
        import sqlite_vec
        q = sqlite_vec.serialize_float32(list(embedding))
        rows = self._con.execute(
            """
            SELECT c.id, c.path, c.chapter, c.content, c.book_slug, v.distance
            FROM (
                SELECT chunk_id, distance
                FROM vec_chunks
                WHERE embedding MATCH ? AND k = ?
            ) v
            JOIN chunks c ON c.id = v.chunk_id
            ORDER BY v.distance
            """,
            (q, int(k)),
        ).fetchall()
        return [
            Result(chunk_id=cid, path=path, chapter=chapter, content=content,
                   score=round(1.0 - float(dist), 6), source="vec", book_slug=book_slug)
            for cid, path, chapter, content, book_slug, dist in rows
        ]

    def search_hybrid(self, query: str, embedding: list[float] | None,
                      k: int = 5) -> list[Result]:
        if k <= 0:
            return []
        fts_res = self.search_fts(query, k)
        vec_res: list[Result] = []
        if embedding is not None:
            try:
                vec_count = self._con.execute(
                    "SELECT COUNT(*) FROM vec_chunks").fetchone()[0]
                if vec_count:
                    vec_res = self.search_vector(embedding, k)
            except Exception:  # noqa: BLE001 — FTS-only индекс / ошибка KNN → только FTS
                vec_res = []
        if not vec_res:
            return fts_res
        return rrf_fuse(fts_res, vec_res, k)

    # --- метаданные/статистика ---------------------------------------------
    def set_meta(self, **values: str | int | None) -> None:
        """Обновить значения index_meta (last_indexed, count, model, dim...)."""
        con = self._con
        for key, value in values.items():
            con.execute(
                "INSERT INTO index_meta(key, value) VALUES (?, ?) "
                "ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (str(key), "" if value is None else str(value)),
            )
        con.commit()

    def stats(self) -> dict:
        meta = dict(self._con.execute("SELECT key, value FROM index_meta").fetchall())
        # count — реальное число чанков в таблице, а не значение из index_meta
        count = int(self._con.execute("SELECT COUNT(*) FROM chunks").fetchone()[0])
        fts_count = int(self._con.execute("SELECT COUNT(*) FROM chunks_fts").fetchone()[0])
        vec_count = int(self._con.execute("SELECT COUNT(*) FROM vec_chunks").fetchone()[0])
        size = 0
        for suffix in ("", "-wal", "-shm"):
            p = Path(str(self.db_path) + suffix)
            if p.exists():
                size += p.stat().st_size
        try:
            dim = int(meta.get("dim", self.dim))
        except (TypeError, ValueError):
            dim = self.dim
        return {
            "count": count,
            "fts_count": fts_count,
            "vec_count": vec_count,
            "last_indexed": meta.get("last_indexed", ""),
            "model": meta.get("model", self.model),
            "dim": dim,
            "stemmer": meta.get("stemmer", self.stemmer),
            "size_mb": round(size / (1024 * 1024), 3),
        }

    def reopen(self) -> None:
        """Переоткрыть соединение с файлом БД (после атомарной подмены индекса)."""
        self.close()
        self._con = self._connect()
        self._init_schema()

    def close(self) -> None:
        try:
            self._con.close()
        except Exception:  # noqa: BLE001
            pass

    def __enter__(self) -> "SQLiteVecStore":
        return self

    def __exit__(self, exc_type, exc, tb) -> None:
        self.close()
