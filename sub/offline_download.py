# -*- coding: utf-8 -*-
"""已有文章离线下载：逐篇抓取公众号原文，保存为本地 HTML 并把图片落到账号 images/ 目录。

复用爬虫的落盘模板与文件名规则，产物与 ~/.wechat_crawler/context 完全一致，
「清理已读缓存」无需改动即可识别。任务支持断点续跑：启动时扫描并跳过本地已存在的 HTML。
"""
from __future__ import annotations

import os
import re
import shutil
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

import requests

from sub.context_cleanup import _sanitize_name
from sub.db import mysql
from weread_crawler import config as wr_config
from weread_crawler.api import extract_content, strip_html
from weread_crawler.crawler import Crawler

SCAN_BATCH = 1000
FETCH_BATCH = 200
ESTIMATED_BYTES_PER_ARTICLE = int(1.1 * 1024 * 1024)
DEFAULT_WORKERS = 2
DEFAULT_INTERVAL = 1.5

_BLOCK_MARKERS = (
    "环境异常", "访问过于频繁", "操作频繁", "请完成验证", "完成验证后",
    "请先验证", "安全验证",
)
_DELETED_MARKERS = (
    "该内容已被发布者删除", "此内容因违规无法查看", "内容已被删除",
    "该公众号已迁移", "该公众号已注销", "此内容发送失败无法查看",
    "链接已过期", "参数错误",
)


def _resolve_root(context_dir: Any = None) -> Path:
    raw = context_dir if context_dir is not None else wr_config.CONTEXT_DIR
    return Path(raw).expanduser()


def _free_bytes(path: Path) -> int:
    probe = path
    while not probe.exists() and probe != probe.parent:
        probe = probe.parent
    try:
        return int(shutil.disk_usage(probe).free)
    except OSError:
        return 0


def _min_free_bytes() -> int:
    try:
        gb = float(os.getenv("WEREAD_OFFLINE_MIN_FREE_GB", "2") or "2")
    except ValueError:
        gb = 2.0
    return max(0, int(gb * 1024 ** 3))


def expected_html_path(root: Path, row: dict[str, Any]) -> Path | None:
    """与 context_cleanup / Crawler._save_context 保持一致的精确落盘路径。"""
    created_at = row.get("create_time")
    if isinstance(created_at, str):
        try:
            created_at = datetime.strptime(created_at[:19], "%Y-%m-%d %H:%M:%S")
        except ValueError:
            return None
    if not created_at:
        return None
    stamp = created_at.strftime("%Y%m%d-%H%M%S")
    account_dir = root / _sanitize_name(row.get("account_name"), 60)
    return account_dir / f"{_sanitize_name(row.get('title'), 80)}_{stamp}.html"


def _scan_pending(root: Path, progress_callback: Callable[[dict], None] | None = None) -> dict[str, Any]:
    """按 id 倒序扫描「未读或已收藏」文章，返回本地尚无 HTML 的文章 id 列表。"""
    dir_cache: dict[Path, set[str]] = {}
    pending: list[int] = []
    total = existing = unsupported = 0
    last_id = None
    with mysql() as cursor:
        while True:
            if last_id is None:
                cursor.execute(
                    f"SELECT id, account_name, title, create_time FROM article_info "
                    f"WHERE (read_status = 0 OR favorite = 1) "
                    f"ORDER BY id DESC LIMIT {SCAN_BATCH}"
                )
            else:
                cursor.execute(
                    f"SELECT id, account_name, title, create_time FROM article_info "
                    f"WHERE (read_status = 0 OR favorite = 1) AND id < %s "
                    f"ORDER BY id DESC LIMIT {SCAN_BATCH}",
                    (last_id,),
                )
            rows = cursor.fetchall() or []
            if not rows:
                break
            for row in rows:
                total += 1
                path = expected_html_path(root, row)
                if path is None:
                    unsupported += 1
                    continue
                names = dir_cache.get(path.parent)
                if names is None:
                    try:
                        names = set(os.listdir(path.parent)) if path.parent.is_dir() else set()
                    except OSError:
                        names = set()
                    dir_cache[path.parent] = names
                if path.name in names:
                    existing += 1
                else:
                    pending.append(int(row["id"]))
            last_id = int(rows[-1]["id"])
            if progress_callback:
                try:
                    progress_callback({
                        "scanned": total,
                        "pending": len(pending),
                        "existing": existing,
                    })
                except Exception:
                    pass
            if len(rows) < SCAN_BATCH:
                break
    return {
        "pending_ids": pending,
        "total_articles": total,
        "existing_html": existing,
        "unsupported": unsupported,
    }


def preview(context_dir: Any = None) -> dict[str, Any]:
    started = time.time()
    root = _resolve_root(context_dir)
    scan = _scan_pending(root)
    pending = len(scan["pending_ids"])
    return {
        "context_dir": str(root),
        "context_exists": root.exists() and root.is_dir(),
        "total_articles": scan["total_articles"],
        "existing_html": scan["existing_html"],
        "pending_articles": pending,
        "unsupported": scan["unsupported"],
        "free_bytes": _free_bytes(root),
        "min_free_bytes": _min_free_bytes(),
        "estimated_bytes": pending * ESTIMATED_BYTES_PER_ARTICLE,
        "estimated_bytes_per_article": ESTIMATED_BYTES_PER_ARTICLE,
        "elapsed_ms": int((time.time() - started) * 1000),
    }


class _Control:
    """全局请求限速、风控暂停与停止控制。"""

    def __init__(self, interval: float, stop_event: threading.Event):
        self.interval = max(0.0, float(interval or 0))
        self.stop_event = stop_event
        self.stop_reason = ""
        self._lock = threading.Lock()
        self._next_at = 0.0
        self._pause_until = 0.0
        self._blocks = 0

    def acquire(self) -> bool:
        while not self.stop_event.is_set():
            now = time.time()
            with self._lock:
                wait = max(self._next_at, self._pause_until) - now
                if wait <= 0:
                    self._next_at = now + self.interval
                    return True
            self.stop_event.wait(min(0.5, max(0.05, wait)))
        return False

    def note_success(self) -> None:
        with self._lock:
            self._blocks = 0

    def note_block(self, reason: str) -> None:
        with self._lock:
            self._blocks += 1
            delay = min(120.0, 30.0 * (2 ** min(self._blocks - 1, 3)))
            self._pause_until = max(self._pause_until, time.time() + delay)
            if self._blocks >= 3 and not self.stop_event.is_set():
                self.stop_reason = (
                    f"微信侧访问受限（{reason}），任务已停止，稍后可重新启动续传")
                self.stop_event.set()


def _decode_page(resp: requests.Response) -> str:
    encoding = "utf-8"
    match = re.search(rb'charset=["\']?([a-zA-Z0-9_-]+)', resp.content[:4096], re.I)
    if match:
        encoding = match.group(1).decode("ascii", "ignore") or "utf-8"
    if encoding.lower() in ("gbk", "gb2312"):
        encoding = "gb18030"
    try:
        return resp.content.decode(encoding, "ignore")
    except LookupError:
        return resp.content.decode("utf-8", "ignore")


def _download_one(row: dict[str, Any], root: Path, control: _Control, thread_local) -> tuple[str, Any]:
    if control.stop_event.is_set():
        return "stopped", ""
    path = expected_html_path(root, row)
    if path is None:
        return "failed", "缺少发布时间，无法匹配缓存文件名"
    if path.exists():
        return "skipped", ""
    link = str(row.get("link") or "").strip()
    if not link.lower().startswith(("http://", "https://")):
        return "failed", "缺少文章链接"
    if not control.acquire():
        return "stopped", ""

    session = getattr(thread_local, "session", None)
    if session is None:
        session = requests.Session()
        session.headers.update({
            "User-Agent": wr_config.USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9",
        })
        thread_local.session = session

    last_error = ""
    for attempt in range(1, 4):
        if control.stop_event.is_set():
            return "stopped", ""
        try:
            resp = session.get(link, timeout=(10, 45))
        except requests.RequestException as exc:
            last_error = f"网络错误: {exc}"
            if attempt < 3 and not control.stop_event.wait(min(15, 5 * attempt)):
                continue
            return "failed", last_error
        status = resp.status_code
        if status in (403, 429) or status >= 500:
            reason = f"HTTP {status}"
            control.note_block(reason)
            return "failed", reason
        if status != 200:
            return "failed", f"HTTP {status}"

        text = _decode_page(resp)
        content_html = extract_content(text)
        if content_html and len(strip_html(content_html).strip()) >= 5:
            control.note_success()
            publish_time = None
            created_at = row.get("create_time")
            if isinstance(created_at, datetime):
                publish_time = int(created_at.timestamp())
            item = {
                "review_id": row.get("aid") or "",
                "title": row.get("title") or "",
                "publish_time": publish_time,
                "url": link,
            }
            Crawler._save_context(
                row.get("account_name") or "", item, content_html, context_dir=root)
            if path.exists():
                try:
                    return "downloaded", int(path.stat().st_size)
                except OSError:
                    return "downloaded", 0
            return "failed", "写入离线文件失败"

        if any(marker in text for marker in _BLOCK_MARKERS):
            control.note_block("环境验证")
            return "failed", "触发微信环境验证"
        if any(marker in text for marker in _DELETED_MARKERS):
            return "failed", "原文章已删除或不可查看"
        return "failed", "未找到正文内容"
    return "failed", last_error or "抓取失败"


def _fetch_rows(ids: list[int]) -> list[dict[str, Any]]:
    if not ids:
        return []
    placeholders = ",".join(["%s"] * len(ids))
    with mysql() as cursor:
        cursor.execute(
            f"SELECT id, aid, account_name, title, create_time, link "
            f"FROM article_info WHERE id IN ({placeholders})",
            ids,
        )
        by_id = {int(row["id"]): row for row in cursor.fetchall() or []}
    return [by_id[i] for i in ids if i in by_id]


def run_download(
    context_dir: Any = None,
    workers: int | None = None,
    interval: float | None = None,
    progress_callback: Callable[[dict], None] | None = None,
    cancel_event: threading.Event | None = None,
) -> dict[str, Any]:
    started = time.time()
    root = _resolve_root(context_dir)
    root.mkdir(parents=True, exist_ok=True)
    workers = max(1, int(workers if workers is not None
                        else os.getenv("WEREAD_OFFLINE_WORKERS", DEFAULT_WORKERS)))
    if interval is None:
        try:
            interval = float(os.getenv("WEREAD_OFFLINE_INTERVAL", "") or DEFAULT_INTERVAL)
        except ValueError:
            interval = DEFAULT_INTERVAL
    stop_event = cancel_event or threading.Event()
    min_free_bytes = _min_free_bytes()

    def emit(**payload: Any) -> None:
        if progress_callback:
            try:
                progress_callback(payload)
            except Exception:
                pass

    emit(phase="scanning", scanned=0, pending=0, existing=0, total=0, done=0,
         downloaded=0, skipped=0, failed=0, current="")
    scan = _scan_pending(root, progress_callback=lambda p: emit(
        phase="scanning", total=p.get("scanned", 0),
        scanned=p.get("scanned", 0), pending=p.get("pending", 0),
        existing=p.get("existing", 0), done=0, downloaded=0, skipped=0,
        failed=0, current="",
    ))
    pending_ids = scan["pending_ids"]
    planned = len(pending_ids)

    downloaded = skipped = failed = processed = 0
    html_bytes = 0
    failed_samples: list[dict[str, Any]] = []
    control = _Control(interval, stop_event)
    thread_local = threading.local()
    free_bytes = _free_bytes(root)

    emit(phase="downloading", total=planned, done=0, downloaded=0, skipped=0,
         failed=0, existing=scan["existing_html"], current="",
         free_bytes=free_bytes)

    if planned and free_bytes < min_free_bytes:
        control.stop_reason = (
            f"磁盘剩余空间不足（{free_bytes / 1024 ** 3:.1f} GB），任务已停止")
        stop_event.set()

    if planned and not stop_event.is_set():
        pool = ThreadPoolExecutor(max_workers=workers)
        try:
            for chunk_start in range(0, planned, FETCH_BATCH):
                if stop_event.is_set():
                    break
                rows = _fetch_rows(pending_ids[chunk_start:chunk_start + FETCH_BATCH])
                for batch_start in range(0, len(rows), workers):
                    if stop_event.is_set():
                        break
                    batch = rows[batch_start:batch_start + workers]
                    futures = [
                        pool.submit(_download_one, row, root, control, thread_local)
                        for row in batch
                    ]
                    for row, future in zip(batch, futures):
                        try:
                            kind, detail = future.result()
                        except Exception as exc:
                            kind, detail = "failed", f"{type(exc).__name__}: {exc}"
                        processed += 1
                        if kind == "downloaded":
                            downloaded += 1
                            html_bytes += int(detail or 0)
                        elif kind == "skipped":
                            skipped += 1
                        elif kind == "failed":
                            failed += 1
                            if len(failed_samples) < 30:
                                failed_samples.append({
                                    "id": int(row.get("id") or 0),
                                    "account": row.get("account_name") or "",
                                    "title": row.get("title") or "",
                                    "reason": str(detail or "")[:200],
                                })
                        current = (
                            f"[{row.get('account_name') or ''}] "
                            f"{(row.get('title') or '')[:60]}"
                        )
                        if processed % 10 == 0 or processed == planned:
                            free_bytes = _free_bytes(root)
                        emit(
                            phase="downloading", total=planned, done=processed,
                            downloaded=downloaded, skipped=skipped, failed=failed,
                            current=current, free_bytes=free_bytes,
                        )
                        if free_bytes < min_free_bytes:
                            control.stop_reason = (
                                f"磁盘剩余空间不足（{free_bytes / 1024 ** 3:.1f} GB），"
                                "任务已停止")
                            stop_event.set()
                            break
        finally:
            pool.shutdown(wait=True, cancel_futures=True)

    cancelled = bool(
        cancel_event is not None and cancel_event.is_set() and not control.stop_reason)
    elapsed_ms = int((time.time() - started) * 1000)
    result = {
        "context_dir": str(root),
        "total_articles": scan["total_articles"],
        "existing_html_before": scan["existing_html"],
        "unsupported": scan["unsupported"],
        "planned": planned,
        "done": processed,
        "downloaded": downloaded,
        "skipped": skipped,
        "failed": failed,
        "html_bytes": html_bytes,
        "failed_samples": failed_samples,
        "stop_reason": control.stop_reason,
        "cancelled": cancelled,
        "completed": processed >= planned and not control.stop_reason and not cancelled,
        "free_bytes": free_bytes,
        "elapsed_ms": elapsed_ms,
    }
    emit(
        phase="finished", total=planned, done=processed,
        downloaded=downloaded, skipped=skipped, failed=failed,
        current="", free_bytes=free_bytes,
    )
    return result
