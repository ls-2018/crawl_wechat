"""微信读书采集器的 MySQL 存储，表结构与 init.sql / Web 页面保持一致。"""

import time
from datetime import datetime

import pymysql
import pymysql.cursors

from . import config
from .api import strip_html

SCHEMA = """
CREATE TABLE IF NOT EXISTS `article_info` (
    `id`            BIGINT UNSIGNED NOT NULL AUTO_INCREMENT,
    `aid`           VARCHAR(255)    DEFAULT NULL,
    `fakeid`        VARCHAR(255)    DEFAULT NULL,
    `account_name`  VARCHAR(255)    DEFAULT NULL,
    `author_name`   VARCHAR(255)    DEFAULT NULL,
    `title`         TEXT,
    `create_time`   DATETIME        DEFAULT NULL,
    `link`          VARCHAR(1024)   DEFAULT NULL,
    `cover`         TEXT,
    `digest`        TEXT,
    `read_status`   TINYINT         NOT NULL DEFAULT 0,
    `favorite`      TINYINT         NOT NULL DEFAULT 0,
    `content_html`  LONGTEXT,
    `content_text`  LONGTEXT,
    `created_at`    DATETIME       DEFAULT NULL,
    PRIMARY KEY (`id`),
    UNIQUE KEY `uk_aid` (`aid`),
    UNIQUE KEY `uk_link` (`link`(512)),
    KEY `idx_account` (`account_name`),
    KEY `idx_create_time` (`create_time`),
    KEY `idx_read_fav` (`read_status`, `favorite`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COLLATE = utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `weread_accounts` (
    `book_id`         VARCHAR(255) NOT NULL,
    `title`           VARCHAR(255) NOT NULL,
    `cover`           TEXT,
    `article_count`   INT          NOT NULL DEFAULT 0,
    `last_review_id`  VARCHAR(255) DEFAULT NULL,
    `last_crawl_at`   BIGINT       DEFAULT NULL,
    `last_error`      TEXT,
    `backfilled`      TINYINT      NOT NULL DEFAULT 0,
    `backfill_offset` INT          NOT NULL DEFAULT 0,
    PRIMARY KEY (`book_id`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COLLATE = utf8mb4_unicode_ci;

CREATE TABLE IF NOT EXISTS `weread_sync_state` (
    `id`               TINYINT NOT NULL,
    `round_started_at` BIGINT  NOT NULL DEFAULT 0,
    PRIMARY KEY (`id`)
) ENGINE = InnoDB DEFAULT CHARSET = utf8mb4 COLLATE = utf8mb4_unicode_ci;
"""


class MySqlStore:
    def __init__(self, host=None, port=None, user=None, password=None, database=None):
        self.host = host or config.MYSQL_HOST
        self.port = int(port or config.MYSQL_PORT)
        self.user = user or config.MYSQL_USER
        self.password = config.MYSQL_PASSWORD if password is None else password
        self.database = database or config.MYSQL_DB
        self.db = None
        self._titles = {}
        self._connect()
        self._ensure_schema()

    def _connect(self):
        self.db = pymysql.connect(
            host=self.host,
            port=self.port,
            user=self.user,
            password=self.password,
            database=self.database,
            charset="utf8mb4",
            autocommit=True,
            cursorclass=pymysql.cursors.DictCursor,
            connect_timeout=10,
            read_timeout=60,
            write_timeout=60,
        )

    def _cursor(self):
        if self.db is None:
            self._connect()
        self.db.ping(reconnect=True)
        return self.db.cursor()

    def _ensure_schema(self):
        with self._cursor() as cursor:
            for statement in SCHEMA.split(";"):
                statement = statement.strip()
                if statement:
                    cursor.execute(statement)

    def close(self):
        if self.db is not None:
            self.db.close()
            self.db = None

    # ---------- 账号 ----------
    def ensure_account(self, book_id, title):
        with self._cursor() as cursor:
            cursor.execute(
                "INSERT IGNORE INTO weread_accounts(book_id, title) VALUES(%s, %s)",
                (book_id, title),
            )
        self._titles.setdefault(book_id, title)

    def upsert_account(self, book_id, title, cover=""):
        with self._cursor() as cursor:
            cursor.execute(
                """
                INSERT INTO weread_accounts(book_id, title, cover) VALUES(%s, %s, %s)
                ON DUPLICATE KEY UPDATE title=VALUES(title), cover=VALUES(cover)
                """,
                (book_id, title, cover),
            )
        self._titles[book_id] = title

    def accounts(self):
        with self._cursor() as cursor:
            cursor.execute("SELECT * FROM weread_accounts ORDER BY title")
            return [dict(row) for row in cursor.fetchall()]

    def mark_account(self, book_id, count, last_review_id=None, error=None):
        with self._cursor() as cursor:
            cursor.execute(
                "UPDATE weread_accounts SET article_count=%s, "
                "last_review_id=COALESCE(%s, last_review_id), last_crawl_at=%s, "
                "last_error=%s WHERE book_id=%s",
                (count, last_review_id, int(time.time()), error, book_id),
            )

    def set_backfill_offset(self, book_id, offset):
        with self._cursor() as cursor:
            cursor.execute(
                "UPDATE weread_accounts SET backfill_offset=%s WHERE book_id=%s",
                (int(offset), book_id),
            )

    def mark_backfilled(self, book_id):
        with self._cursor() as cursor:
            cursor.execute(
                "UPDATE weread_accounts SET backfilled=1, backfill_offset=0 WHERE book_id=%s",
                (book_id,),
            )

    def backfill_state(self, book_id):
        with self._cursor() as cursor:
            cursor.execute(
                "SELECT backfilled, backfill_offset FROM weread_accounts WHERE book_id=%s",
                (book_id,),
            )
            row = cursor.fetchone() or {}
            return int(row.get("backfilled") or 0), int(row.get("backfill_offset") or 0)

    def pending_backfill(self):
        """历史未补完的公众号数量（0 = 全部补完，同步转入每小时全量轮扫）。"""
        with self._cursor() as cursor:
            cursor.execute(
                "SELECT COUNT(*) AS n FROM weread_accounts WHERE backfilled=0"
            )
            row = cursor.fetchone()
        return int(row["n"]) if row else 0

    # ---------- 同步轮次 ----------
    def begin_round(self):
        """返回本轮同步的起始时间；若上次中断则沿用，便于续传。"""
        now = int(time.time())
        with self._cursor() as cursor:
            cursor.execute(
                "INSERT IGNORE INTO weread_sync_state(id, round_started_at) VALUES(1, 0)"
            )
            cursor.execute(
                "SELECT round_started_at FROM weread_sync_state WHERE id=1"
            )
            row = cursor.fetchone() or {}
            started = int(row.get("round_started_at") or 0)
            if started <= 0:
                started = now
                cursor.execute(
                    "UPDATE weread_sync_state SET round_started_at=%s WHERE id=1",
                    (started,),
                )
        return started

    def end_round(self):
        with self._cursor() as cursor:
            cursor.execute(
                "UPDATE weread_sync_state SET round_started_at=0 WHERE id=1"
            )

    # ---------- 文章 ----------
    def bad_link_articles(self, limit=200):
        with self._cursor() as cursor:
            cursor.execute(
                "SELECT aid FROM article_info WHERE aid IS NOT NULL "
                "AND (link IS NULL OR link = '' "
                "OR link LIKE 'https://mp.weixin.qq.com/s/WR%%') "
                "ORDER BY id DESC LIMIT %s",
                (int(limit),),
            )
            return [row["aid"] for row in cursor.fetchall()]

    def set_article_link(self, aid, link):
        with self._cursor() as cursor:
            cursor.execute(
                "UPDATE article_info SET link=%s WHERE aid=%s", (link, aid)
            )

    def has_article(self, review_id):
        with self._cursor() as cursor:
            cursor.execute("SELECT 1 FROM article_info WHERE aid=%s LIMIT 1", (review_id,))
            return cursor.fetchone() is not None

    def has_articles(self, review_ids):
        """一次 IN 查询返回已存在的 aid 集合，用于整页去重。"""
        ids = [r for r in review_ids if r]
        if not ids:
            return set()
        placeholders = ",".join(["%s"] * len(ids))
        with self._cursor() as cursor:
            cursor.execute(
                f"SELECT aid FROM article_info WHERE aid IN ({placeholders})", ids
            )
            return {row["aid"] for row in cursor.fetchall()}

    def has_links(self, links):
        """一次 IN 查询返回库中已存在的 link 集合（uk_link 唯一键去重用）。"""
        values = [l for l in links if l]
        if not values:
            return set()
        placeholders = ",".join(["%s"] * len(values))
        with self._cursor() as cursor:
            cursor.execute(
                f"SELECT link FROM article_info WHERE link IN ({placeholders})",
                values,
            )
            return {row["link"] for row in cursor.fetchall()}

    def add_articles_batch(self, account_id, items):
        """executemany 批量写一页文章，一次提交，返回实际新增条数。"""
        if not items:
            return 0
        account_name = self._titles.get(account_id) or account_id
        rows = [
            (
                item.get("review_id") or None,
                account_id,
                item.get("mp_name") or account_name,
                item.get("author") or "",
                item.get("title") or "",
                int(item.get("publish_time") or 0) and datetime.fromtimestamp(int(item["publish_time"])) or None,
                item.get("url") or None,
                item.get("cover") or "",
                item.get("digest") or "",
                item.get("content_html") or "",
                strip_html(item["content_html"]) if item.get("content_html") else "",
                datetime.now(),
            )
            for item in items
        ]
        statement = """
            INSERT IGNORE INTO article_info
                (aid, fakeid, account_name, author_name, title, create_time,
                 link, cover, digest, content_html, content_text, created_at)
            VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)
        """
        before = self.article_count(account_id)
        with self._cursor() as cursor:
            cursor.executemany(statement, rows)
            inserted = cursor.rowcount
        if inserted is None or inserted < 0:
            inserted = self.article_count(account_id) - before
        return int(inserted)

    def add_article(self, account_id, item, content_html=""):
        account_name = (
            item.get("mp_name") or self._titles.get(account_id) or account_id
        )
        content_text = strip_html(content_html) if content_html else ""
        with self._cursor() as cursor:
            cursor.execute(
                """
                INSERT IGNORE INTO article_info
                    (aid, fakeid, account_name, author_name, title, create_time,
                     link, cover, digest, read_status, favorite,
                     content_html, content_text, created_at)
                VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, 0, 0, %s, %s, %s)
                """,
                (
                    item.get("review_id") or None,
                    account_id,
                    account_name,
                    item.get("author") or "",
                    item.get("title") or "",
                    int(item.get("publish_time") or 0) and datetime.fromtimestamp(int(item["publish_time"])) or None,
                    item.get("url") or None,
                    item.get("cover") or "",
                    item.get("digest") or "",
                    content_html or "",
                    content_text,
                    datetime.now(),
                ),
            )
            return cursor.rowcount > 0

    def article_count(self, account_id=None):
        with self._cursor() as cursor:
            if account_id:
                cursor.execute(
                    "SELECT COUNT(*) AS count FROM article_info WHERE fakeid=%s",
                    (account_id,),
                )
            else:
                cursor.execute("SELECT COUNT(*) AS count FROM article_info")
            return int(cursor.fetchone()["count"])

    def articles(self, account_id=None, with_content=True, limit=None):
        columns = (
            "id, fakeid AS account_id, title, link AS url, digest, "
            "create_time AS publish_time, cover, read_status, favorite, "
            + ("content_html, content_text" if with_content else "'' AS content_html, '' AS content_text")
        )
        sql = f"SELECT {columns} FROM article_info"
        params = []
        if account_id:
            sql += " WHERE fakeid=%s"
            params.append(account_id)
        sql += " ORDER BY create_time DESC, id DESC"
        if limit:
            sql += " LIMIT %s"
            params.append(int(limit))
        with self._cursor() as cursor:
            cursor.execute(sql, params)
            for row in cursor.fetchall():
                yield dict(row)
