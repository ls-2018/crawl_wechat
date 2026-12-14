#!/usr/bin/env python3
"""黑名单入库 + 生成待确认清单。

存储后端以 ~/.wechat_crawler/conf/wx.yaml 的 WEREAD_STORE 为准：
  mysql  -> pymysql 连 DB_HOST:DB_PORT/QUERY_DB，书架表 weread_accounts
  sqlite -> ~/.wechat_crawler/data/weread.db（可用 WEREAD_CRAWLER_DB 覆盖），
            书架表 accounts

1. 将 delete.txt 全量插入 mp_blacklist 表（不再爬取的公众号名单，
   能匹配到 mp_exact_full.tsv 的写入精确 gh_id）
2. 输出 需要确认的公众号列表.txt：
   精确采集(mp_exact) - 黑名单 - 书架已有

用法：python3 wx_mp/mp_blacklist_sync.py [delete.txt]
"""
import os
import re
import sqlite3
import sys
from pathlib import Path

CONF = os.path.expanduser("~/.wechat_crawler/conf/wx.yaml")


def load_conf():
    d = {"DB_HOST": "127.0.0.1", "DB_PORT": "37189", "DB_USER": "root",
         "DB_PASSWORD": "wechat123", "QUERY_DB": "wechat_query",
         "WEREAD_STORE": "mysql", "WEREAD_CRAWLER_DB": "",
         "WEREAD_CRAWLER_DATA_DIR": "",
         "WEREAD_MP_GROUP": "公众号",
         "WEREAD_MP_GROUP_SCOPE": "ungrouped",
         "WEREAD_MP_AUTO_GROUP": "1",
         "WEREAD_MP_GROUP_CHUNK": "20"}
    if os.path.exists(CONF):
        for line in open(CONF, encoding="utf-8"):
            line = line.strip()
            if ":" in line and not line.startswith("#"):
                k, _, v = line.partition(":")
                k = k.strip()
                v = v.split(" #", 1)[0].strip().strip("'\"")
                if k in d and v:
                    d[k] = v
    for k in d:
        d[k] = os.environ.get(k, d[k])
    return d


def sqlite_path(c):
    if c["WEREAD_CRAWLER_DB"]:
        return Path(os.path.expanduser(c["WEREAD_CRAWLER_DB"]))
    data = c["WEREAD_CRAWLER_DATA_DIR"] or "~/.wechat_crawler/data"
    return Path(os.path.expanduser(data)) / "weread.db"


class Store:
    """屏蔽 mysql/sqlite 差异的最小封装（仅本脚本用到的操作）。"""

    def __init__(self, c):
        self.kind = c["WEREAD_STORE"].lower()
        self.ph = "%s" if self.kind == "mysql" else "?"
        if self.kind == "mysql":
            import pymysql
            self.conn = pymysql.connect(host=c["DB_HOST"], port=int(c["DB_PORT"]),
                                        user=c["DB_USER"], password=c["DB_PASSWORD"],
                                        database=c["QUERY_DB"], charset="utf8mb4",
                                        autocommit=True)
        else:
            p = sqlite_path(c)
            if not p.exists():
                sys.exit(f"sqlite 库不存在：{p}（检查 wx.yaml 的 WEREAD_STORE/路径）")
            self.conn = sqlite3.connect(str(p))

    def q(self, sql, args=()):
        cur = self.conn.cursor()
        cur.execute(sql, args)
        rows = cur.fetchall()
        cur.close()
        return rows

    def exec(self, sql, args=()):
        cur = self.conn.cursor()
        cur.execute(sql, args)
        cur.close()
        if self.kind != "mysql":
            self.conn.commit()

    def ensure_blacklist(self):
        if self.kind == "mysql":
            self.exec("CREATE TABLE IF NOT EXISTS mp_blacklist ("
                      " name VARCHAR(64) PRIMARY KEY,"
                      " gh_id VARCHAR(64) NOT NULL DEFAULT '',"
                      " reason VARCHAR(64) NOT NULL DEFAULT '无用',"
                      " created_at TIMESTAMP NOT NULL DEFAULT CURRENT_TIMESTAMP)"
                      " ENGINE=InnoDB DEFAULT CHARSET=utf8mb4")
            cols = [r[0] for r in self.q("DESCRIBE mp_blacklist")]
            if "gh_id" not in cols:
                self.exec("ALTER TABLE mp_blacklist ADD COLUMN gh_id "
                          "VARCHAR(64) NOT NULL DEFAULT '' AFTER name")
        else:
            self.exec("CREATE TABLE IF NOT EXISTS mp_blacklist("
                      " name TEXT PRIMARY KEY, gh_id TEXT NOT NULL DEFAULT '',"
                      " reason TEXT NOT NULL DEFAULT '无用',"
                      " created_at TEXT NOT NULL DEFAULT (datetime('now')))")

    def insert_blacklist(self, name, gh):
        if self.kind == "mysql":
            self.exec("INSERT INTO mp_blacklist (name, gh_id) VALUES (%s, %s) "
                      "ON DUPLICATE KEY UPDATE gh_id = IF(VALUES(gh_id) <> '', "
                      "VALUES(gh_id), gh_id)", (name, gh))
        else:
            self.exec("INSERT INTO mp_blacklist (name, gh_id) VALUES (?, ?) "
                      "ON CONFLICT(name) DO UPDATE SET gh_id = CASE WHEN "
                      "excluded.gh_id <> '' THEN excluded.gh_id "
                      "ELSE mp_blacklist.gh_id END", (name, gh))

    def count_blacklist(self):
        return self.q("SELECT COUNT(*) FROM mp_blacklist")[0][0]

    def count_blacklist_gh(self):
        return self.q("SELECT COUNT(*) FROM mp_blacklist WHERE gh_id <> ''")[0][0]

    def blacklist_names(self):
        return {r[0] for r in self.q("SELECT name FROM mp_blacklist")}

    def shelf_titles(self):
        table = "weread_accounts" if self.kind == "mysql" else "accounts"
        return {r[0] for r in self.q(f"SELECT title FROM {table}")}

    def close(self):
        self.conn.close()


def norm(s):
    return re.sub(r"\s+", "", s or "").lower()


def weread_shelf_titles():
    """实时读取微信读书书架中的公众号名称。

    爬虫库 weread_accounts 只在真正同步文章时更新；刚订阅的号在那之前
    不存在，若只用它排除，下一轮会把已订阅号重新放回待确认池。
    失败时返回 None，由调用方回退到爬虫库。
    """
    try:
        from import_mp import WereadAppClient
        client = WereadAppClient("default")
        data = client.shelf_sync()
        return {b.get("title") or "" for b in data.get("books", [])
                if str(b.get("bookId", "")).startswith("MP_WXS_")}
    except (Exception, SystemExit) as exc:
        print(f"!! 读取微信读书实时书架失败，回退爬虫库：{exc}")
        return None


def main():
    c = load_conf()
    wxdir = Path(os.path.expanduser("~/.wechat_crawler/wx"))
    # 黑名单源文件已废弃（历史数据早已入表），仅在显式传参时导入
    del_file = Path(sys.argv[1]) if len(sys.argv) > 1 else None
    if del_file and not del_file.exists():
        del_file = None
    names = ([l.strip() for l in del_file.read_text(encoding="utf-8").splitlines()
              if l.strip()] if del_file else [])
    # 精确采集结果：name -> [gh_id...]（同名可能多个号）。解密脚本的中间产物，
    # 位于临时目录，用完即清，不作为持久文件保留
    exact_file = Path("/private/tmp/wx_decrypt/mp_exact_full.tsv")
    if not exact_file.exists():
        sys.exit("找不到解密中间产物 mp_exact_full.tsv，请通过 ./export_mp.sh 运行")
    exact = {}
    for line in exact_file.read_text(encoding="utf-8").splitlines():
        parts = line.split("\t")
        if len(parts) >= 2:
            exact.setdefault(parts[1].strip(), []).append(parts[0])

    store = Store(c)
    store.ensure_blacklist()
    before_cnt = store.count_blacklist()
    for n in names:
        gh = ",".join(exact.get(n, []))[:64]
        store.insert_blacklist(n, gh)
    total = store.count_blacklist()
    with_gh = store.count_blacklist_gh()
    bl_names = store.blacklist_names()
    db_shelf = store.shelf_titles()
    store.close()
    live_shelf = weread_shelf_titles()
    if live_shelf is not None:
        shelf = live_shelf
        shelf_source = "微信读书实时书架"
    else:
        shelf = db_shelf
        shelf_source = "爬虫库书架表（回退）"

    bl_norm = {norm(b) for b in bl_names}
    shelf_norm = {norm(s) for s in shelf}
    pending = []
    for name, ids in exact.items():
        if norm(name) in bl_norm or norm(name) in shelf_norm:
            continue
        pending.append((name, ids))
    pending.sort(key=lambda x: x[0])
    out = wxdir / "需要确认的公众号列表.txt"
    if out.exists() and out.read_text(encoding="utf-8").strip():
        bak = out.with_name("需要确认的公众号列表.bak.txt")
        bak.write_text(out.read_text(encoding="utf-8"), encoding="utf-8")
        print(f"旧池已备份 -> {bak.name}")
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text("\n".join(f"{n}\t{','.join(i)}" for n, i in pending) + "\n",
                   encoding="utf-8")
    # 分流文件始终存在（apply 处理后会被清空，这里补回空模板方便直接编辑）
    for tpl in ("删除的公众号列表.txt", "确认的公众号列表.txt"):
        f = wxdir / tpl
        if not f.exists():
            f.touch()

    print(f"存储后端：{c['WEREAD_STORE']}")
    print(f"黑名单表：{before_cnt} -> {total} 条（本次新增 {total - before_cnt}，"
          f"含 gh_id {with_gh} 条）")
    print(f"精确采集 {len(exact)} 个名称；书架已有 {len(shelf)}"
          f"（{shelf_source}，爬虫库 {len(db_shelf)}）；"
          f"待确认 {len(pending)} -> {out.name}")


if __name__ == "__main__":
    main()
