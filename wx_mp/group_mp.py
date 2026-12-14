#!/usr/bin/env python3
"""把微信读书书架中的公众号批量整理到指定分组（archive）。

配置：~/.wechat_crawler/conf/wx.yaml
  WEREAD_MP_GROUP: 公众号          目标分组名（需已存在）
  WEREAD_MP_GROUP_SCOPE: ungrouped ungrouped=仅移动所有分组外的号；
                                   outside=目标分组外的全部号（含其他分组）
  WEREAD_MP_AUTO_GROUP: 1         export_mp.sh 完成后是否自动整理
  WEREAD_MP_GROUP_CHUNK: 20       每批移动数量

用法：
  python3 wx_mp/group_mp.py                 # 按配置执行
  python3 wx_mp/group_mp.py --dry-run       # 只统计，不移动
  python3 wx_mp/group_mp.py --scope outside # 临时覆盖范围
  python3 wx_mp/group_mp.py --auto          # 供导出脚本调用；AUTO_GROUP=0 时跳过
  python3 wx_mp/group_mp.py --self-test     # 离线自测（不访问网络）
"""
import argparse
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from import_mp import WereadAppClient  # noqa: E402
from mp_blacklist_sync import load_conf  # noqa: E402

MP_PREFIX = "MP_WXS_"


class GroupError(RuntimeError):
    pass


def as_bool(value, default=True):
    if value is None:
        return default
    return str(value).strip().lower() in {"1", "true", "yes", "on"}


def mp_books(shelf):
    return {b["bookId"]: (b.get("title") or b["bookId"])
            for b in shelf.get("books", [])
            if str(b.get("bookId", "")).startswith(MP_PREFIX)}


def select_candidates(shelf, group_name, scope="ungrouped", only_ids=None):
    """返回 (目标分组, 待移动 [(book_id, title), ...])。

    only_ids 用于"刚确认的号"：不受 scope 限制，但仍只处理当前书架存在的号。
    """
    if scope not in {"ungrouped", "outside"}:
        raise GroupError(f"不支持的 WEREAD_MP_GROUP_SCOPE={scope}（可选 ungrouped/outside）")
    archives = shelf.get("archive", [])
    targets = [a for a in archives if a.get("name") == group_name]
    if not targets:
        raise GroupError(f"书架中不存在「{group_name}」分组，请先在微信读书中手动创建")
    if len(targets) > 1:
        ids = ", ".join(str(a.get("archiveId")) for a in targets)
        raise GroupError(f"存在多个同名「{group_name}」分组（{ids}），请先重命名只留一个")
    target = targets[0]
    target_ids = set(target.get("bookIds") or [])

    books = mp_books(shelf)
    other_membership = set()
    for arc in archives:
        if arc is target:
            continue
        other_membership.update(arc.get("bookIds") or [])

    wanted = set(only_ids) if only_ids is not None else set(books)
    candidates = []
    for bid, title in books.items():
        if bid not in wanted or bid in target_ids:
            continue
        if only_ids is None and scope == "ungrouped" and bid in other_membership:
            continue
        candidates.append((bid, title))
    candidates.sort(key=lambda item: item[1])
    return target, candidates


def group_ids(client, book_ids, group_name="公众号", dry=False, chunk=20,
              shelf=None):
    """只整理指定 bookId（用于刚确认订阅的号），返回 (已入组, 仍失败)。

    调用方传入的 shelf 可能是订阅前的快照；只要有 bookId 不在快照中，
    必须重新拉取书架，否则刚订阅成功的号会被遍历条件过滤掉。
    """
    wanted_ids = set(book_ids)
    if shelf is None or not wanted_ids <= set(mp_books(shelf)):
        shelf = client.shelf_sync()
    target, candidates = select_candidates(
        shelf, group_name, scope="outside", only_ids=book_ids)
    if not candidates:
        print(f"分组：待处理公众号均已在「{group_name}」分组")
        return [], []
    if dry:
        print(f"分组：将把 {len(candidates)} 个公众号移入「{group_name}」分组")
        return [], []
    ids = [bid for bid, _ in candidates]
    client.move_to_archive(ids, target["archiveId"], chunk=max(1, int(chunk)))
    final = client.shelf_sync()
    _, remaining = select_candidates(
        final, group_name, scope="outside", only_ids=ids)
    failed = [bid for bid, _ in remaining]
    moved = [bid for bid in ids if bid not in set(failed)]
    print(f"分组：移入「{group_name}」{len(moved)} 个，失败 {len(failed)} 个")
    return moved, failed


def group_all(client, group_name="公众号", scope="ungrouped", dry=False,
              chunk=20, pause=time.sleep):
    """执行最多两轮移动并实时复核，返回结果字典。"""
    shelf = client.shelf_sync()
    target, candidates = select_candidates(shelf, group_name, scope)
    books = mp_books(shelf)
    target_ids = set(target.get("bookIds") or [])
    print(f"书架公众号 {len(books)} 个；「{group_name}」已有 "
          f"{len(target_ids & set(books))} 个；范围 {scope}")

    if not candidates:
        print("没有需要移动的公众号")
        return {"group": group_name, "total": 0, "moved": 0,
                "remaining": 0, "failed": []}

    print(f"待移动 {len(candidates)} 个：" +
          "、".join(title for _, title in candidates[:20]) +
          ("…" if len(candidates) > 20 else ""))
    if dry:
        print(f"DRY-RUN：将移入「{group_name}」，不执行修改")
        return {"group": group_name, "total": len(candidates), "moved": 0,
                "remaining": len(candidates), "failed": [], "dry_run": True}

    initial = len(candidates)
    failed = []
    for round_no in (1, 2):
        ids = [bid for bid, _ in candidates]
        moved, failed = client.move_to_archive(
            ids, target["archiveId"], chunk=max(1, int(chunk)))
        print(f"第 {round_no} 轮接口受理 {len(moved)} 个，失败 {len(failed)} 个")
        pause(1.0)
        shelf = client.shelf_sync()
        _, candidates = select_candidates(shelf, group_name, scope)
        if not candidates:
            failed = []
            break
        print(f"刷新后仍有 {len(candidates)} 个未入组，准备重试" if round_no == 1
              else f"刷新后仍有 {len(candidates)} 个未入组")

    remaining = len(candidates)
    moved = initial - remaining
    # 以最终书架状态为准，避免接口返回 succ=1 但实际未生效
    failed = [bid for bid, _ in candidates] or failed
    print(f"结果：新入「{group_name}」{moved} 个，剩余 {remaining} 个")
    if candidates:
        print("未入组：" + "、".join(title for _, title in candidates[:30]))
    return {"group": group_name, "total": initial, "moved": moved,
            "remaining": remaining, "failed": failed}


def self_test():
    """离线验证筛选范围、幂等和复核逻辑。"""
    class FakeClient:
        def __init__(self):
            self.shelf = {
                "books": [
                    {"bookId": MP_PREFIX + "a", "title": "已在目标组"},
                    {"bookId": MP_PREFIX + "b", "title": "其他分组"},
                    {"bookId": MP_PREFIX + "c", "title": "未分组一"},
                    {"bookId": MP_PREFIX + "d", "title": "未分组二"},
                    {"bookId": "normal-book", "title": "普通书籍"},
                ],
                "archive": [
                    {"archiveId": 1, "name": "公众号", "bookIds": [MP_PREFIX + "a"]},
                    {"archiveId": 2, "name": "其他", "bookIds": [MP_PREFIX + "b"]},
                ],
            }
            self.calls = []

        def shelf_sync(self):
            return self.shelf

        def move_to_archive(self, ids, archive_id, chunk=20):
            self.calls.append(list(ids))
            arc = next(a for a in self.shelf["archive"]
                       if a["archiveId"] == archive_id)
            arc["bookIds"].extend(ids)
            return list(ids), []

    client = FakeClient()
    target, items = select_candidates(client.shelf, "公众号", "ungrouped")
    assert target["archiveId"] == 1
    assert [bid for bid, _ in items] == [MP_PREFIX + "c", MP_PREFIX + "d"]
    _, items = select_candidates(client.shelf, "公众号", "outside")
    assert [bid for bid, _ in items] == [
        MP_PREFIX + "b", MP_PREFIX + "c", MP_PREFIX + "d"]

    dry = group_all(client, scope="outside", dry=True, pause=lambda _: None)
    assert dry["remaining"] == 3 and client.calls == []
    result = group_all(client, scope="outside", pause=lambda _: None)
    assert result["moved"] == 3 and result["remaining"] == 0, result
    again = group_all(client, scope="outside", pause=lambda _: None)
    assert again["total"] == 0 and again["moved"] == 0

    # 订阅前快照不含新书时，group_ids 必须刷新而不是漏掉新订阅
    stale = {"books": [], "archive": [{"archiveId": 1, "name": "公众号",
                                      "bookIds": []}]}
    new_id = MP_PREFIX + "new"
    client.shelf["books"].append({"bookId": new_id, "title": "新订阅"})
    moved, failed = group_ids(client, [new_id], shelf=stale)
    assert moved == [new_id] and failed == [], (moved, failed)

    try:
        select_candidates(client.shelf, "不存在", "outside")
    except GroupError:
        pass
    else:
        raise AssertionError("缺少目标分组时应报错")
    try:
        select_candidates(client.shelf, "公众号", "bad-scope")
    except GroupError:
        pass
    else:
        raise AssertionError("非法 scope 应报错")
    assert as_bool("0") is False and as_bool("true") is True
    print("SELF-TEST OK：ungrouped/outside 筛选、dry-run、移动复核、幂等、"
          "订阅后刷新、缺失/非法配置")


def main():
    ap = argparse.ArgumentParser(description="整理微信读书公众号到指定分组")
    ap.add_argument("--dry-run", action="store_true", help="只统计不移动")
    ap.add_argument("--scope", choices=["ungrouped", "outside"],
                    help="ungrouped=仅未分组；outside=目标组外全部")
    ap.add_argument("--auto", action="store_true",
                    help="受 WEREAD_MP_AUTO_GROUP 开关控制（供导出脚本调用）")
    ap.add_argument("--self-test", action="store_true", help="运行离线自测")
    args = ap.parse_args()

    if args.self_test:
        self_test()
        return 0

    conf = load_conf()
    if args.auto and not as_bool(conf.get("WEREAD_MP_AUTO_GROUP"), True):
        print("自动归组已关闭（WEREAD_MP_AUTO_GROUP=0）")
        return 0
    group = conf.get("WEREAD_MP_GROUP") or "公众号"
    scope = args.scope or conf.get("WEREAD_MP_GROUP_SCOPE") or "ungrouped"
    try:
        chunk = int(conf.get("WEREAD_MP_GROUP_CHUNK") or 20)
    except ValueError:
        raise GroupError("WEREAD_MP_GROUP_CHUNK 必须是整数")

    client = WereadAppClient("default")
    result = group_all(client, group, scope, args.dry_run, chunk)
    return 0 if args.dry_run or result["remaining"] == 0 else 2


if __name__ == "__main__":
    try:
        sys.exit(main())
    except GroupError as exc:
        print(f"!! {exc}")
        sys.exit(2)
    except (SystemExit, KeyboardInterrupt):
        raise
    except Exception as exc:
        print(f"!! 归组失败：{type(exc).__name__}: {exc}")
        sys.exit(1)
