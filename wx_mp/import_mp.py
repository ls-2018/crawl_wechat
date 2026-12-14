#!/usr/bin/env python3
"""批量把公众号导入微信读书书架（订阅）。

复用 weread-omni（E-Ink 客户端协议）的登录凭据：
  ~/.config/weread/accounts/<账号>/clients/eink.json
若未安装/未登录，先执行：npm i -g weread-omni && weread-omni login

用法：
  python3 wx_mp/import_mp.py names.txt              # 按清单逐行导入
  python3 wx_mp/import_mp.py --add "美团技术团队" ...  # 直接指定名称
  python3 wx_mp/import_mp.py --dry-run names.txt    # 只搜索匹配，不订阅
  python3 wx_mp/import_mp.py --account default names.txt

清单文件：每行一个公众号名称，# 开头为注释，空行忽略。
匹配规则：搜索结果中优先精确同名；无同名时仅当第一条标题包含
关键词才采用（避免订错号），否则记为"未匹配"跳过。
新订阅的公众号会被爬虫下一轮同步自动发现，无需其他操作。
"""
import argparse
import hashlib
import json
import os
import random
import sys
import time
from pathlib import Path

import requests

BASE = "https://i.weread.qq.com"
UA = ("WeRead/2.1.2 WRBrand/Onyx wr_eink Dalvik/2.1.0 "
      "(Linux; U; Android 11; BOOX Build/onyx)")
VER_HEADERS = {
    "baseapi": "30",
    "appver": "2.1.2.10245900",
    "basever": "2.1.2.10245900",
    "osver": "11",
    "channelId": "900",
    "User-Agent": UA,
}


class WereadAppClient:
    """E-Ink 客户端最小实现：token 续期、搜索公众号、加书架。"""

    def __init__(self, account="default"):
        cred_path = Path(
            os.path.expanduser(f"~/.config/weread/accounts/{account}/clients/eink.json")
        )
        if not cred_path.exists():
            sys.exit(f"未找到登录凭据 {cred_path}\n"
                     "请先安装 weread-omni 并执行 weread-omni login 扫码登录")
        data = json.load(open(cred_path))
        self.cred = data.get("eink", data)
        self.cred_path = cred_path
        self.vid = str(self.cred["vid"])
        self.token = self.cred.get("accessToken", "")

    def _headers(self):
        h = dict(VER_HEADERS)
        h["vid"] = self.vid
        h["accessToken"] = self.token
        return h

    def refresh(self):
        ts = int(time.time() * 1000)
        rnd = random.randint(1, 1000)
        device_id = self.cred["deviceId"]
        sig = hashlib.sha256(f"{ts}{device_id}{rnd}".encode()).hexdigest()
        body = {
            "deviceId": device_id,
            "deviceName": "BOOX",
            "inBackground": 0,
            "kickType": 1,
            "random": rnd,
            "refreshToken": self.cred["refreshToken"],
            "signature": sig,
            "timestamp": ts,
            "trackId": "",
            "deviceType": 3,
        }
        r = requests.post(BASE + "/login", json=body, headers=VER_HEADERS, timeout=15)
        d = r.json()
        if not d.get("accessToken"):
            sys.exit(f"token 续期失败：{d}，请重新 weread-omni login")
        self.cred.update({k: v for k, v in d.items()
                          if k in ("vid", "accessToken", "refreshToken")})
        self.vid = str(self.cred["vid"])
        self.token = self.cred["accessToken"]
        # 回写凭据，避免下次再刷新
        data = json.load(open(self.cred_path))
        key = "eink" if "eink" in data else None
        if key:
            data[key].update(self.cred)
        else:
            data.update(self.cred)
        tmp = self.cred_path.with_suffix(".tmp")
        json.dump(data, open(tmp, "w"))
        os.replace(tmp, self.cred_path)
        os.chmod(self.cred_path, 0o600)

    def call(self, method, path, **kw):
        if not self.token:
            self.refresh()
        r = requests.request(method, BASE + path, headers=self._headers(),
                             timeout=20, **kw)
        if r.status_code == 401:
            self.refresh()
            r = requests.request(method, BASE + path, headers=self._headers(),
                                 timeout=20, **kw)
        d = r.json()
        if d.get("errcode") in (-2012, 2012):
            self.refresh()
            r = requests.request(method, BASE + path, headers=self._headers(),
                                 timeout=20, **kw)
            d = r.json()
        return r.status_code, d

    def shelf_sync(self):
        _, d = self.call("GET", "/shelf/sync")
        return d

    def shelf_mp_ids(self):
        d = self.shelf_sync()
        return {b["bookId"] for b in d.get("books", [])
                if str(b.get("bookId", "")).startswith("MP_WXS_")}

    def move_to_archive(self, book_ids, archive_id, chunk=20):
        """把书移入指定分组（archive）。返回 (成功列表, 失败列表)。"""
        ids = list(dict.fromkeys(book_ids))
        moved, failed = [], []
        for start in range(0, len(ids), chunk):
            batch = ids[start:start + chunk]
            try:
                st, d = self.call("POST", "/shelf/archive", json={
                    "bookIds": batch, "albumIds": [],
                    "archiveId": archive_id, "removed": 0})
            except Exception as exc:
                print(f"分组异常：{exc}")
                failed.extend(batch)
                continue
            if st == 200 and d.get("succ") == 1:
                moved.extend(batch)
            else:
                print(f"分组失败 HTTP {st} {str(d)[:120]}")
                failed.extend(batch)
            if start + chunk < len(ids):
                time.sleep(random.uniform(0.8, 1.5))
        return moved, failed

    def search_mp(self, keyword):
        _, d = self.call("GET", "/store/search",
                         params={"keyword": keyword, "scope": 2,
                                 "count": 10, "maxIdx": 0})
        out = []
        for item in d.get("books", []):
            info = item.get("bookInfo") or {}
            if str(info.get("bookId", "")).startswith("MP_WXS_"):
                out.append({"bookId": info["bookId"],
                            "title": info.get("title") or "",
                            "intro": (info.get("intro") or "")[:40]})
        return out

    def subscribe(self, book_id):
        return self.call("POST", "/shelf/add", json={
            "albumIds": [], "archiveIds": [], "bookIds": [book_id]})


def group_mp_books(client, book_ids, shelf_data, dry=False):
    """把刚确认的 bookId 移入 wx.yaml 指定分组（统一走 group_mp）。"""
    from group_mp import group_ids
    from mp_blacklist_sync import load_conf

    conf = load_conf()
    return group_ids(
        client, book_ids,
        group_name=conf.get("WEREAD_MP_GROUP") or "公众号",
        dry=dry,
        chunk=int(conf.get("WEREAD_MP_GROUP_CHUNK") or 20),
        shelf=shelf_data,
    )


def pick_match(name, results):
    """精确同名优先；否则首条标题包含关键词才采用。"""
    for r in results:
        if r["title"] == name:
            return r, "exact"
    if results and (name in results[0]["title"] or results[0]["title"] in name):
        return results[0], "fuzzy"
    return None, "none"


def main():
    ap = argparse.ArgumentParser(description="批量导入公众号到微信读书书架")
    ap.add_argument("names_file", nargs="?", help="公众号名称清单（每行一个）")
    ap.add_argument("--add", nargs="+", default=[], help="直接指定名称")
    ap.add_argument("--account", default="default", help="weread-omni 账号名")
    ap.add_argument("--dry-run", action="store_true", help="只搜索匹配不订阅")
    args = ap.parse_args()

    names = list(args.add)
    if args.names_file:
        for line in Path(args.names_file).read_text(encoding="utf-8").splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                names.append(line)
    if not names:
        ap.error("没有待导入的名称（文件或用 --add 指定）")

    client = WereadAppClient(args.account)
    shelf_data = client.shelf_sync()
    shelf = {b["bookId"] for b in shelf_data.get("books", [])
             if str(b.get("bookId", "")).startswith("MP_WXS_")}
    group_ids = []
    print(f"当前书架公众号：{len(shelf)} 个；待处理 {len(names)} 个名称\n")

    stats = {"subscribed": 0, "already": 0, "unmatched": 0, "failed": 0,
             "grouped": 0}
    unmatched = []
    for i, name in enumerate(names, 1):
        try:
            results = client.search_mp(name)
        except Exception as exc:
            print(f"[{i}/{len(names)}] {name}: 搜索异常 {exc}")
            stats["failed"] += 1
            continue
        match, how = pick_match(name, results)
        if not match:
            got = ", ".join(r["title"] for r in results[:3]) or "无结果"
            print(f"[{i}/{len(names)}] {name}: 未匹配（候选：{got}）")
            stats["unmatched"] += 1
            unmatched.append(name)
            time.sleep(1.2)
            continue
        if match["bookId"] in shelf:
            print(f"[{i}/{len(names)}] {name}: 已订阅（{match['bookId']}）")
            stats["already"] += 1
            group_ids.append(match["bookId"])
            time.sleep(1.2)
            continue
        if args.dry_run:
            print(f"[{i}/{len(names)}] {name}: 将订阅 {match['title']} "
                  f"[{how}] {match['bookId']}")
            group_ids.append(match["bookId"])
            continue
        st, d = client.subscribe(match["bookId"])
        ok = st == 200 and not d.get("errcode")
        if ok:
            shelf.add(match["bookId"])
            group_ids.append(match["bookId"])
            stats["subscribed"] += 1
            print(f"[{i}/{len(names)}] {name}: 订阅成功 {match['title']} [{how}]")
        else:
            stats["failed"] += 1
            print(f"[{i}/{len(names)}] {name}: 订阅失败 HTTP {st} {str(d)[:120]}")
        time.sleep(random.uniform(1.5, 2.5))

    if group_ids:
        moved, failed = group_mp_books(client, group_ids, shelf_data, args.dry_run)
        stats["grouped"] = len(moved)
        stats["failed"] += len(failed)

    print(f"\n完成：新订阅 {stats['subscribed']}，已存在 {stats['already']}，"
          f"未匹配 {stats['unmatched']}，失败 {stats['failed']}，"
          f"新入「公众号」分组 {stats['grouped']}")
    if unmatched:
        print("未匹配清单（请人工核对全名后重试）：")
        for n in unmatched:
            print("  ", n)


if __name__ == "__main__":
    main()
