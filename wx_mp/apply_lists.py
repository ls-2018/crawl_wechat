#!/usr/bin/env python3
"""三清单流转：待确认 -> 删除/确认，分别落库与订阅。

清单与中间数据目录：~/.wechat_crawler/wx/（格式：名称<TAB>gh_id，每行一个）：
  需要确认的公众号列表.txt   待处理池（从中删行或剪切到下面两个文件）
  删除的公众号列表.txt       移到这里 = 不再爬取 -> 插入 mp_blacklist
  确认的公众号列表.txt       移到这里 = 微信读书关注 -> 搜索同名并订阅
  处理记录_YYYYmmdd_HHMMSS.txt  每轮处理结果归档

用法：
  python3 wx_mp/apply_lists.py            # 处理 2、3 中有数据的项，处理后从待确认池移除
  python3 wx_mp/apply_lists.py --dry-run  # 只看将做什么，不写库不订阅
"""
import argparse
import os
import re
import sys
import time
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from mp_blacklist_sync import Store, load_conf  # noqa: E402

BASE = Path(os.path.expanduser("~/.wechat_crawler/wx"))
PENDING = BASE / "需要确认的公众号列表.txt"
DELETE = BASE / "删除的公众号列表.txt"
CONFIRM = BASE / "确认的公众号列表.txt"


def apply_deletes(items, dry):
    """删除清单 -> mp_blacklist（存储后端以 wx.yaml 的 WEREAD_STORE 为准）"""
    store = Store(load_conf())
    store.ensure_blacklist()
    n = 0
    for name, gh in items:
        if dry:
            print(f"[删除] {name}\t{gh} -> mp_blacklist")
        else:
            store.insert_blacklist(name, gh[:64])
        n += 1
    store.close()
    return n


def read_list(path):
    items = []
    if not path.exists():
        return items
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split("\t")
        items.append((parts[0].strip(), parts[1].strip() if len(parts) > 1 else ""))
    return items


def norm(s):
    return re.sub(r"\s+", "", s or "").lower()


def apply_confirms(items, dry):
    """确认清单 -> 微信读书订阅（名称精确，只接受完全同名匹配）-> 归入公众号分组"""
    from import_mp import WereadAppClient, group_mp_books
    client = WereadAppClient("default")
    shelf_data = client.shelf_sync()
    shelf = {b["bookId"] for b in shelf_data.get("books", [])
             if str(b.get("bookId", "")).startswith("MP_WXS_")}
    group_ids = []
    group_sources = {}
    ok = skip = miss = 0
    for name, gh in items:
        try:
            results = client.search_mp(name)
        except Exception as exc:
            print(f"[确认] {name}: 搜索异常 {exc}")
            miss += 1
            continue
        match = next((r for r in results if r["title"] == name), None)
        if not match:
            print(f"[确认] {name}: 无完全同名（候选："
                  f"{', '.join(r['title'] for r in results[:3]) or '无'}）——跳过，请人工核对")
            miss += 1
            time.sleep(1.0)
            continue
        if match["bookId"] in shelf:
            print(f"[确认] {name}: 书架已有")
            skip += 1
            group_ids.append(match["bookId"])
            group_sources[match["bookId"]] = (name, gh)
            time.sleep(1.0)
            continue
        if dry:
            print(f"[确认] {name}: 将订阅 {match['bookId']}")
            group_ids.append(match["bookId"])
            group_sources[match["bookId"]] = (name, gh)
            ok += 1
            continue
        st, d = client.subscribe(match["bookId"])
        if st == 200 and not d.get("errcode"):
            shelf.add(match["bookId"])
            group_ids.append(match["bookId"])
            group_sources[match["bookId"]] = (name, gh)
            print(f"[确认] {name}: 订阅成功")
            ok += 1
        else:
            print(f"[确认] {name}: 订阅失败 HTTP {st} {str(d)[:100]}")
            miss += 1
        time.sleep(1.5)
    # 新订阅与"书架已有"的都确保进入「公众号」分组，与既有公众号保持一致
    grouped = 0
    failed_items = []
    if group_ids:
        moved, failed = group_mp_books(client, group_ids, shelf_data, dry)
        grouped = len(moved)
        failed_items = [group_sources[b] for b in failed if b in group_sources]
        miss += len(failed)
    return ok, skip, miss, grouped, failed_items


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--dry-run", action="store_true")
    args = ap.parse_args()

    dels = read_list(DELETE)
    confs = read_list(CONFIRM)
    if not dels and not confs:
        print(f"删除清单 {len(dels)} 条、确认清单 {len(confs)} 条，均无数据。")
        print(f"待确认池: {len(read_list(PENDING))} 条")
        return
    print(f"处理：删除 {len(dels)} 条，确认 {len(confs)} 条"
          f"{'（dry-run）' if args.dry_run else ''}")

    del_n = 0
    if dels:
        del_n = apply_deletes(dels, args.dry_run)
        print(f"mp_blacklist: 提交 {del_n} 条")
    sub_ok = sub_skip = sub_miss = sub_grouped = 0
    group_failed = []
    if confs:
        (sub_ok, sub_skip, sub_miss,
         sub_grouped, group_failed) = apply_confirms(confs, args.dry_run)
        print(f"订阅：成功 {sub_ok}，已存在 {sub_skip}，未处理 {sub_miss}；"
              f"新归入「公众号」分组 {sub_grouped}")

    if args.dry_run:
        return
    # 处理记录归档到中间数据目录
    arch = BASE / f"处理记录_{datetime.now():%Y%m%d_%H%M%S}.txt"
    with open(arch, "w", encoding="utf-8") as f:
        f.write(f"# {datetime.now():%F %T} 黑名单 +{del_n}；"
                f"订阅成功 {sub_ok} / 已存在 {sub_skip} / 未处理 {sub_miss}"
                f" / 新入分组 {sub_grouped}\n")
        for nm, gh in dels:
            f.write(f"DEL\t{nm}\t{gh}\n")
        for nm, gh in confs:
            f.write(f"CONF\t{nm}\t{gh}\n")
    print(f"处理记录 -> {arch}")

    if args.dry_run:
        return
    # 已处理项从待确认池移除；删除清单清空。分组失败的确认项留在确认清单，
    # 下次运行自动重试（订阅本身已成功，重试时会走"书架已有"）。
    retry = {norm(nm) for nm, _ in group_failed}
    done = {norm(nm) for nm, _ in dels + confs if norm(nm) not in retry}
    if PENDING.exists():
        left = [l for l in PENDING.read_text(encoding="utf-8").splitlines()
                if l.strip() and norm(l.split("\t")[0]) not in done]
        PENDING.write_text("\n".join(left) + ("\n" if left else ""),
                           encoding="utf-8")
        print(f"待确认池剩余 {len(left)} 条")
    DELETE.write_text("", encoding="utf-8")
    CONFIRM.write_text(
        "".join(f"{nm}\t{gh}\n" for nm, gh in group_failed), encoding="utf-8")
    if group_failed:
        print(f"分组失败 {len(group_failed)} 条，已保留在确认清单，下次自动重试")


if __name__ == "__main__":
    main()
