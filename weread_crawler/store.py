import sqlite3
import time
from pathlib import Path

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    book_id       TEXT PRIMARY KEY,
    title         TEXT NOT NULL,
    cover         TEXT,
    article_count INTEGER NOT NULL DEFAULT 0,
    last_review_id TEXT,
    last_crawl_at INTEGER,
    last_error    TEXT,
    backfilled    INTEGER NOT NULL DEFAULT 0,
    backfill_offset INTEGER NOT NULL DEFAULT 0
);
CREATE TABLE IF NOT EXISTS articles (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    account_id    TEXT NOT NULL,
    review_id     TEXT NOT NULL UNIQUE,
    title         TEXT,
    url           TEXT,
    digest        TEXT,
    cover         TEXT,
    publish_time  INTEGER,
    content_html  TEXT,
    content_text  TEXT,
    created_at    INTEGER NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_articles_account ON articles(account_id, publish_time DESC);
CREATE TABLE IF NOT EXISTS sync_state (
    id INTEGER PRIMARY KEY,
    round_started_at INTEGER NOT NULL DEFAULT 0
);
"""


def open_store():
    """按配置返回存储实例：默认 MySQL，也可用 WEREAD_STORE=sqlite 切回本地库。"""
    if config.STORE_BACKEND == "mysql":
        from .mysql_store import MySqlStore

        return MySqlStore()
    return Store()


class Store:
    def __init__(self, path=None):
        self.path = Path(path or config.DB_PATH)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(str(self.path), timeout=30)
        self.db.row_factory = sqlite3.Row
        self.db.execute("PRAGMA journal_mode=WAL")
        self.db.executescript(SCHEMA)
        cols = {row[1] for row in self.db.execute("PRAGMA table_info(accounts)")}
        if "backfilled" not in cols:
            self.db.execute("ALTER TABLE accounts ADD COLUMN backfilled INTEGER NOT NULL DEFAULT 0")
        if "backfill_offset" not in cols:
            self.db.execute("ALTER TABLE accounts ADD COLUMN backfill_offset INTEGER NOT NULL DEFAULT 0")
        self.db.commit()

    def close(self):
        self.db.close()

    # ---------- 账号 ----------
    def upsert_account(self, book_id, title, cover=""):
        self.db.execute(
            """
            INSERT INTO accounts(book_id, title, cover) VALUES(?, ?, ?)
            ON CONFLICT(book_id) DO UPDATE SET title=excluded.title, cover=excluded.cover
            """,
            (book_id, title, cover),
        )
        self.db.commit()

    def ensure_account(self, book_id, title):
        self.db.execute(
            "INSERT INTO accounts(book_id, title) VALUES(?, ?) ON CONFLICT(book_id) DO NOTHING",
            (book_id, title),
        )
        self.db.commit()

    def accounts(self):
        return [dict(row) for row in self.db.execute("SELECT * FROM accounts ORDER BY title")]

    def set_backfill_offset(self, book_id, offset):
        self.db.execute(
            "UPDATE accounts SET backfill_offset=? WHERE book_id=?", (int(offset), book_id)
        )
        self.db.commit()

    def mark_backfilled(self, book_id):
        self.db.execute(
            "UPDATE accounts SET backfilled=1, backfill_offset=0 WHERE book_id=?", (book_id,)
        )
        self.db.commit()

    def backfill_state(self, book_id):
        row = self.db.execute(
            "SELECT backfilled, backfill_offset FROM accounts WHERE book_id=?", (book_id,)
        ).fetchone()
        if row is None:
            return 0, 0
        return int(row["backfilled"] or 0), int(row["backfill_offset"] or 0)

    def mark_account(self, book_id, count, last_review_id=None, error=None):
        self.db.execute(
            "UPDATE accounts SET article_count=?, last_review_id=COALESCE(?, last_review_id), "
            "last_crawl_at=?, last_error=? WHERE book_id=?",
            (count, last_review_id, int(time.time()), error, book_id),
        )
        self.db.commit()

    # ---------- 同步轮次 ----------
    def begin_round(self):
        now = int(time.time())
        self.db.execute(
            "INSERT OR IGNORE INTO sync_state(id, round_started_at) VALUES(1, 0)"
        )
        row = self.db.execute(
            "SELECT round_started_at FROM sync_state WHERE id=1"
        ).fetchone()
        started = int(row["round_started_at"] or 0) if row else 0
        # 与 MySQL 后端一致：超过 24h 的中断轮次不再用于跳过老号增量。
        if started > 0 and now - started > 86400:
            print(f"[store] 上次同步轮次已陈旧（{now - started} 秒），"
                  "开始新一轮并重新检查所有公众号", flush=True)
            started = 0
        if started <= 0:
            started = now
            self.db.execute(
                "UPDATE sync_state SET round_started_at=? WHERE id=1", (started,)
            )
        self.db.commit()
        return started

    def end_round(self):
        self.db.execute("UPDATE sync_state SET round_started_at=0 WHERE id=1")
        self.db.commit()

    # ---------- 文章 ----------
    def bad_link_articles(self, limit=200):
        rows = self.db.execute(
            "SELECT review_id FROM articles WHERE review_id IS NOT NULL "
            "AND (url IS NULL OR url = '' "
            "OR url LIKE 'https://mp.weixin.qq.com/s/WR%') "
            "ORDER BY id DESC LIMIT ?",
            (int(limit),),
        )
        return [row["review_id"] for row in rows]

    def set_article_link(self, review_id, link):
        self.db.execute(
            "UPDATE articles SET url=? WHERE review_id=?", (link, review_id)
        )
        self.db.commit()

    def has_article(self, review_id):
        row = self.db.execute("SELECT 1 FROM articles WHERE review_id=?", (review_id,)).fetchone()
        return row is not None

    def has_articles(self, review_ids):
        """一次 IN 查询返回已存在的 review_id 集合，用于整页去重。"""
        ids = [r for r in review_ids if r]
        if not ids:
            return set()
        placeholders = ",".join("?" * len(ids))
        rows = self.db.execute(
            f"SELECT review_id FROM articles WHERE review_id IN ({placeholders})",
            ids,
        ).fetchall()
        return {row["review_id"] for row in rows}

    def add_articles_batch(self, account_id, items):
        """executemany 批量写一页文章，一次提交，返回实际新增条数。"""
        if not items:
            return 0
        rows = [
            (
                account_id,
                item.get("review_id"),
                item.get("title") or "",
                item.get("url") or "",
                item.get("digest") or "",
                item.get("cover") or "",
                int(item.get("publish_time") or 0),
                item.get("content_html") or "",
                "",
                int(time.time()),
            )
            for item in items
        ]
        before = self.article_count(account_id)
        self.db.executemany(
            """
            INSERT OR IGNORE INTO articles(account_id, review_id, title, url, digest, cover,
                                           publish_time, content_html, content_text, created_at)
            VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            rows,
        )
        self.db.commit()
        return self.article_count(account_id) - before

    def add_article(self, account_id, item, content_html=""):
        try:
            self.db.execute(
                """
                INSERT INTO articles(account_id, review_id, title, url, digest, cover,
                                     publish_time, content_html, content_text, created_at)
                VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    account_id,
                    item["review_id"],
                    item.get("title") or "",
                    item.get("url") or "",
                    item.get("digest") or "",
                    item.get("cover") or "",
                    int(item.get("publish_time") or 0),
                    content_html or "",
                    "",
                    int(time.time()),
                ),
            )
            self.db.commit()
            return True
        except sqlite3.IntegrityError:
            return False

    def article_count(self, account_id=None):
        if account_id:
            row = self.db.execute("SELECT COUNT(*) FROM articles WHERE account_id=?", (account_id,)).fetchone()
        else:
            row = self.db.execute("SELECT COUNT(*) FROM articles").fetchone()
        return int(row[0])

    def articles(self, account_id=None, with_content=True, limit=None):
        sql = "SELECT * FROM articles"
        params = []
        if account_id:
            sql += " WHERE account_id=?"
            params.append(account_id)
        sql += " ORDER BY publish_time DESC, id DESC"
        if limit:
            sql += " LIMIT ?"
            params.append(int(limit))
        for row in self.db.execute(sql, params):
            item = dict(row)
            if not with_content:
                item.pop("content_html", None)
            yield item
