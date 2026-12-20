"""微信读书采集器的 MySQL 存储，表结构与 init.sql / Web 页面保持一致。"""

import time
from datetime import datetime

import pymysql
import pymysql.cursors

from . import config
from .api import strip_html
from .init_sql import SCHEMA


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

    def _classify_new_articles(self, cursor, items, existing_aids=None, existing_links=None):
        """入库后自动打标；标签失败不能影响采集主流程。"""
        try:
            from sub.labels import (
                ensure_schema,
                mark_decisions_pending,
                reclassify_article_ids,
            )

            existing_aids = set(existing_aids or set())
            existing_links = set(existing_links or set())
            aids = [item.get("review_id") for item in items if item.get("review_id")]
            links = [item.get("url") for item in items if item.get("url")]
            if not aids and not links:
                return

            where = []
            params = []
            if aids:
                where.append("aid IN ({})".format(",".join(["%s"] * len(aids))))
                params.extend(aids)
            if links:
                where.append("link IN ({})".format(",".join(["%s"] * len(links))))
                params.extend(links)

            cursor.execute(
                f"SELECT id, aid, link FROM article_info WHERE {' OR '.join(where)}",
                params,
            )
            new_ids = []
            for row in cursor.fetchall():
                aid = row.get("aid")
                link = row.get("link")
                if (aid and aid in existing_aids) or (link and link in existing_links):
                    continue
                new_ids.append(int(row["id"]))
            if not new_ids:
                return

            ensure_schema()
            reclassify_article_ids(cursor, new_ids, batch_id="crawl_auto")
            # 规则标签立即生效；本地大模型终审由独立 worker/CLI 异步补齐，
            # 不能让慢模型阻塞文章采集和入库事务。
            mark_decisions_pending(cursor, new_ids, batch_id="crawl_auto")
        except Exception as exc:
            print(f"[store] 自动标签处理失败，不影响文章入库: {exc}", flush=True)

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
            # 中断超过 24 小时视为陈旧轮次：否则几天前已爬的老号会一直
            # 被 last_crawl_at >= round_started_at 跳过，得不到增量检查。
            if started > 0 and now - started > 86400:
                print(f"[store] 上次同步轮次已陈旧（{now - started} 秒），"
                      "开始新一轮并重新检查所有公众号", flush=True)
                started = 0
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
        review_ids = [item.get("review_id") for item in items if item.get("review_id")]
        links = [item.get("url") for item in items if item.get("url")]
        existing_aids = self.has_articles(review_ids)
        existing_links = self.has_links(links)
        with self._cursor() as cursor:
            cursor.executemany(statement, rows)
            inserted = cursor.rowcount
            self._classify_new_articles(
                cursor,
                items,
                existing_aids=existing_aids,
                existing_links=existing_links,
            )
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
            created = cursor.rowcount > 0
            if created:
                self._classify_new_articles(cursor, [item])
            return created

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
            "create_time AS publish_time, cover, read_status, read_source, favorite, "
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
