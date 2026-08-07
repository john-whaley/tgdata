import json
import random
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

SCHEMA_VERSION = 1
DEFAULT_LIBRARY_ID = "default"


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


class Database:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(self.path, timeout=5, check_same_thread=False)
        self.conn.row_factory = sqlite3.Row
        self.conn.execute("PRAGMA journal_mode=WAL")
        self.conn.execute("PRAGMA foreign_keys=ON")

    def close(self) -> None:
        self.conn.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        try:
            self.conn.execute("BEGIN IMMEDIATE")
            yield self.conn
            self.conn.commit()
        except Exception:
            self.conn.rollback()
            raise

    def migrate(self) -> None:
        self.conn.execute(
            """
            CREATE TABLE IF NOT EXISTS schema_migrations (
                version INTEGER PRIMARY KEY,
                applied_at TEXT NOT NULL
            )
            """
        )
        applied = {
            int(row["version"])
            for row in self.conn.execute("SELECT version FROM schema_migrations")
        }
        if 1 not in applied:
            self._apply_v1()
            self.conn.execute(
                "INSERT INTO schema_migrations(version, applied_at) VALUES (?, ?)",
                (1, utc_now()),
            )
        self.conn.commit()

    def _apply_v1(self) -> None:
        self.conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS text_libraries (
                id TEXT PRIMARY KEY,
                name TEXT NOT NULL,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS text_items (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                library_id TEXT NOT NULL,
                text TEXT NOT NULL,
                used_count INTEGER NOT NULL DEFAULT 0,
                enabled INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                last_used_at TEXT,
                UNIQUE(library_id, text),
                FOREIGN KEY(library_id) REFERENCES text_libraries(id) ON DELETE CASCADE
            );

            CREATE INDEX IF NOT EXISTS idx_text_items_library_usage
            ON text_items(library_id, enabled, used_count, id);

            CREATE TABLE IF NOT EXISTS text_leases (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                library_id TEXT NOT NULL,
                client_id TEXT,
                task_id TEXT,
                requested_count INTEGER NOT NULL,
                returned_count INTEGER NOT NULL,
                repeated INTEGER NOT NULL DEFAULT 0,
                item_ids TEXT NOT NULL,
                created_at TEXT NOT NULL,
                FOREIGN KEY(library_id) REFERENCES text_libraries(id) ON DELETE CASCADE
            );
            """
        )
        now = utc_now()
        self.conn.execute(
            """
            INSERT OR IGNORE INTO text_libraries(id, name, created_at, updated_at)
            VALUES (?, ?, ?, ?)
            """,
            (DEFAULT_LIBRARY_ID, "Default", now, now),
        )

    def ensure_library(self, library_id: str, name: str | None = None) -> None:
        library_id = clean_library_id(library_id)
        now = utc_now()
        self.conn.execute(
            """
            INSERT INTO text_libraries(id, name, created_at, updated_at)
            VALUES (?, ?, ?, ?)
            ON CONFLICT(id) DO UPDATE SET
                name = COALESCE(excluded.name, text_libraries.name),
                updated_at = excluded.updated_at
            """,
            (library_id, name or library_id, now, now),
        )
        self.conn.commit()

    def list_libraries(self) -> list[dict[str, Any]]:
        rows = self.conn.execute(
            """
            SELECT l.id, l.name, l.created_at, l.updated_at,
                   COUNT(i.id) AS total,
                   COALESCE(SUM(CASE WHEN i.enabled = 1 THEN 1 ELSE 0 END), 0) AS enabled_count,
                   COALESCE(SUM(i.used_count), 0) AS usage_count
            FROM text_libraries l
            LEFT JOIN text_items i ON i.library_id = l.id
            GROUP BY l.id
            ORDER BY l.updated_at DESC, l.id ASC
            """
        ).fetchall()
        return [dict(row) for row in rows]

    def get_library(self, library_id: str) -> dict[str, Any] | None:
        row = self.conn.execute(
            """
            SELECT l.id, l.name, l.created_at, l.updated_at,
                   COUNT(i.id) AS total,
                   COALESCE(SUM(CASE WHEN i.enabled = 1 THEN 1 ELSE 0 END), 0) AS enabled_count,
                   COALESCE(SUM(i.used_count), 0) AS usage_count
            FROM text_libraries l
            LEFT JOIN text_items i ON i.library_id = l.id
            WHERE l.id = ?
            GROUP BY l.id
            """,
            (clean_library_id(library_id),),
        ).fetchone()
        return dict(row) if row else None

    def upsert_texts(self, library_id: str, texts: list[str]) -> dict[str, int]:
        library_id = clean_library_id(library_id)
        normalized = unique_texts(texts)
        self.ensure_library(library_id)
        inserted = 0
        duplicated = 0
        now = utc_now()
        with self.transaction() as conn:
            for text in normalized:
                cur = conn.execute(
                    """
                    INSERT OR IGNORE INTO text_items(
                        library_id, text, used_count, enabled, created_at, updated_at
                    ) VALUES (?, ?, 0, 1, ?, ?)
                    """,
                    (library_id, text, now, now),
                )
                if cur.rowcount:
                    inserted += 1
                else:
                    duplicated += 1
            conn.execute(
                "UPDATE text_libraries SET updated_at = ? WHERE id = ?",
                (now, library_id),
            )
        total = self.count_items(library_id)
        return {"received": len(texts), "normalized": len(normalized), "inserted": inserted, "duplicated": duplicated, "total": total}

    def replace_texts(self, library_id: str, texts: list[str]) -> dict[str, int]:
        library_id = clean_library_id(library_id)
        normalized = unique_texts(texts)
        self.ensure_library(library_id)
        now = utc_now()
        with self.transaction() as conn:
            conn.execute("DELETE FROM text_items WHERE library_id = ?", (library_id,))
            for text in normalized:
                conn.execute(
                    """
                    INSERT INTO text_items(library_id, text, used_count, enabled, created_at, updated_at)
                    VALUES (?, ?, 0, 1, ?, ?)
                    """,
                    (library_id, text, now, now),
                )
            conn.execute(
                "UPDATE text_libraries SET updated_at = ? WHERE id = ?",
                (now, library_id),
            )
        return {"received": len(texts), "normalized": len(normalized), "inserted": len(normalized), "duplicated": 0, "total": len(normalized)}

    def list_items(
        self,
        library_id: str,
        q: str = "",
        limit: int = 200,
        offset: int = 0,
        sort: str = "used_count",
        direction: str = "asc",
    ) -> list[dict[str, Any]]:
        library_id = clean_library_id(library_id)
        limit = min(max(int(limit), 1), 1000)
        offset = max(int(offset), 0)
        order_by = item_order_by(sort, direction)
        params: list[Any] = [library_id]
        where = "library_id = ?"
        if q.strip():
            where += " AND text LIKE ?"
            params.append(f"%{q.strip()}%")
        params.extend([limit, offset])
        rows = self.conn.execute(
            f"""
            SELECT id, library_id, text, used_count, enabled, created_at, updated_at, last_used_at
            FROM text_items
            WHERE {where}
            ORDER BY {order_by}
            LIMIT ? OFFSET ?
            """,
            params,
        ).fetchall()
        return [dict(row) for row in rows]

    def count_items(self, library_id: str, enabled_only: bool = False) -> int:
        library_id = clean_library_id(library_id)
        sql = "SELECT COUNT(*) AS n FROM text_items WHERE library_id = ?"
        params: list[Any] = [library_id]
        if enabled_only:
            sql += " AND enabled = 1"
        row = self.conn.execute(sql, params).fetchone()
        return int(row["n"])

    def count_list_items(self, library_id: str, q: str = "") -> int:
        library_id = clean_library_id(library_id)
        params: list[Any] = [library_id]
        where = "library_id = ?"
        if q.strip():
            where += " AND text LIKE ?"
            params.append(f"%{q.strip()}%")
        row = self.conn.execute(f"SELECT COUNT(*) AS n FROM text_items WHERE {where}", params).fetchone()
        return int(row["n"])

    def set_item_enabled(self, item_id: int, enabled: bool) -> None:
        self.conn.execute(
            "UPDATE text_items SET enabled = ?, updated_at = ? WHERE id = ?",
            (1 if enabled else 0, utc_now(), int(item_id)),
        )
        self.conn.commit()

    def delete_item(self, item_id: int) -> None:
        self.conn.execute("DELETE FROM text_items WHERE id = ?", (int(item_id),))
        self.conn.commit()

    def lease_texts(
        self,
        library_id: str,
        count: int,
        client_id: str | None = None,
        task_id: str | None = None,
    ) -> dict[str, Any]:
        library_id = clean_library_id(library_id)
        count = int(count)
        if count <= 0:
            raise ValueError("count must be greater than 0")

        with self.transaction() as conn:
            rows = conn.execute(
                """
                SELECT id, text, used_count
                FROM text_items
                WHERE library_id = ? AND enabled = 1
                ORDER BY used_count ASC, id ASC
                """,
                (library_id,),
            ).fetchall()
            if not rows:
                raise ValueError(f"library {library_id} has no enabled texts")

            pool = [dict(row) for row in rows]
            selected = select_low_usage(pool, count)
            now = utc_now()
            item_ids = [int(item["id"]) for item in selected]
            for item_id in item_ids:
                conn.execute(
                    """
                    UPDATE text_items
                    SET used_count = used_count + 1,
                        last_used_at = ?,
                        updated_at = ?
                    WHERE id = ?
                    """,
                    (now, now, item_id),
                )
            repeated = 1 if count > len(pool) or len(set(item_ids)) < len(item_ids) else 0
            cur = conn.execute(
                """
                INSERT INTO text_leases(
                    library_id, client_id, task_id, requested_count, returned_count,
                    repeated, item_ids, created_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (library_id, client_id, task_id, count, len(selected), repeated, json.dumps(item_ids), now),
            )
            conn.execute("UPDATE text_libraries SET updated_at = ? WHERE id = ?", (now, library_id))

        return {
            "lease_id": int(cur.lastrowid),
            "library_id": library_id,
            "requested_count": count,
            "returned_count": len(selected),
            "available_count": len(pool),
            "repeated": bool(repeated),
            "texts": [str(item["text"]) for item in selected],
        }

    def recent_leases(
        self,
        limit: int = 50,
        offset: int = 0,
        sort: str = "created_at",
        direction: str = "desc",
    ) -> list[dict[str, Any]]:
        order_by = lease_order_by(sort, direction)
        rows = self.conn.execute(
            f"""
            SELECT id, library_id, client_id, task_id, requested_count, returned_count,
                   repeated, item_ids, created_at
            FROM text_leases
            ORDER BY {order_by}
            LIMIT ? OFFSET ?
            """,
            (min(max(int(limit), 1), 200), max(int(offset), 0)),
        ).fetchall()
        return [dict(row) for row in rows]

    def count_leases(self) -> int:
        row = self.conn.execute("SELECT COUNT(*) AS n FROM text_leases").fetchone()
        return int(row["n"])


def clean_library_id(value: str | None) -> str:
    text = str(value or DEFAULT_LIBRARY_ID).strip()
    if not text:
        return DEFAULT_LIBRARY_ID
    return text


def unique_texts(texts: list[str]) -> list[str]:
    seen = set()
    result = []
    for item in texts:
        text = str(item).strip()
        if not text or text in seen:
            continue
        seen.add(text)
        result.append(text)
    return result


def item_order_by(sort: str, direction: str) -> str:
    columns = {
        "used_count": "used_count",
        "enabled": "enabled",
        "last_used_at": "last_used_at",
    }
    column = columns.get(sort, "used_count")
    sql_direction = "DESC" if direction == "desc" else "ASC"
    if column == "last_used_at":
        return f"last_used_at IS NULL ASC, last_used_at {sql_direction}, id DESC"
    return f"{column} {sql_direction}, id DESC"


def lease_order_by(sort: str, direction: str) -> str:
    columns = {
        "requested_count": "requested_count",
        "returned_count": "returned_count",
        "repeated": "repeated",
        "created_at": "created_at",
    }
    column = columns.get(sort, "created_at")
    sql_direction = "ASC" if direction == "asc" else "DESC"
    return f"{column} {sql_direction}, id DESC"


def select_low_usage(pool: list[dict[str, Any]], count: int) -> list[dict[str, Any]]:
    working = [dict(item) for item in pool]
    selected: list[dict[str, Any]] = []
    for _ in range(count):
        min_used = min(int(item["used_count"]) for item in working)
        candidates = [item for item in working if int(item["used_count"]) == min_used]
        choice = random.choice(candidates)
        selected.append(dict(choice))
        choice["used_count"] = int(choice["used_count"]) + 1
    random.shuffle(selected)
    return selected
