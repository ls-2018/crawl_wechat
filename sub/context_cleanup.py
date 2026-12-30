from __future__ import annotations

import csv
import os
import re
import shutil
import time
import urllib.parse
import uuid
from collections import defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any, Callable

from sub.db import mysql
from weread_crawler.config import DATA_DIR

PROJECT_ROOT = Path(__file__).resolve().parent.parent
DEFAULT_CONTEXT_DIR = Path.home() / ".wechat_crawler" / "context"
CONTEXT_DIR = Path(
    os.environ.get("WEREAD_CONTEXT_DIR") or str(DEFAULT_CONTEXT_DIR)
).expanduser()
AUDIT_ROOT = DATA_DIR / "context_cleanup"
TRASH_ROOT = Path.home() / ".Trash"

CLEANUP_FIELDS = [
    "批次", "文件类型", "文章ID", "关联文章IDs", "公众号", "标题",
    "原路径", "回收站路径", "字节", "状态", "错误",
]


def _sanitize_name(value: Any, limit: int) -> str:
    # 必须与 weread_crawler.crawler.Crawler._save_context 的文件名规则保持一致。
    text = re.sub(r'[\\/:*?"<>|\s]+', "_", str(value or "")).strip("_")
    return (text[:limit] or "unknown")


def format_bytes(size: int | float | None) -> str:
    value = float(size or 0)
    units = ["B", "KB", "MB", "GB", "TB"]
    for unit in units:
        if value < 1024 or unit == units[-1]:
            if unit == "B":
                return f"{int(value)} {unit}"
            return f"{value:.1f} {unit}"
        value /= 1024
    return f"{value:.1f} TB"


def _is_safe_file(path: Path, root: Path) -> bool:
    try:
        if path.is_symlink() or not path.is_file():
            return False
        path.resolve().relative_to(root.resolve())
        return True
    except (OSError, ValueError):
        return False


def _expected_html_path(root: Path, row: dict[str, Any]) -> Path | None:
    created_at = row.get("create_time")
    if not created_at:
        return None
    stamp = created_at.strftime("%Y%m%d-%H%M%S")
    account_dir = root / _sanitize_name(row.get("account_name"), 60)
    return account_dir / f"{_sanitize_name(row.get('title'), 80)}_{stamp}.html"


def resolve_article_html(root: Path, row: dict[str, Any]) -> Path | None:
    """只接受爬虫命名规则生成的精确文件路径。

    不能按时间戳模糊回退：同一公众号批量入库时，不同文章可能共享同一秒级时间戳，
    模糊匹配会把另一篇文章的 HTML 误判为待清理文件。
    """
    expected = _expected_html_path(root, row)
    if expected is not None and _is_safe_file(expected, root):
        return expected.resolve()
    return None


def _candidate_rows(cursor) -> list[dict[str, Any]]:
    cursor.execute(
        """
        SELECT id, account_name, title, create_time, link
        FROM article_info
        WHERE read_status = 1 AND favorite = 0
        ORDER BY id
        """
    )
    return list(cursor.fetchall() or [])


def _local_image_refs(html_path: Path, account_dir: Path, root: Path) -> set[Path]:
    """提取 HTML 中由爬虫本地化到 images/ 目录的图片路径。"""
    refs: set[Path] = set()
    try:
        text = html_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return refs

    for raw in re.findall(r'(?:\bsrc|\bhref)\s*=\s*["\']([^"\']+)["\']', text, flags=re.I):
        parsed = urllib.parse.urlparse(raw)
        if parsed.scheme or parsed.netloc or parsed.path.startswith("/"):
            continue
        rel_path = urllib.parse.unquote(parsed.path)
        try:
            candidate = (account_dir / rel_path).resolve()
            rel = candidate.relative_to(account_dir.resolve())
        except (OSError, ValueError):
            continue
        parts = rel.parts
        if len(parts) >= 2 and parts[0] == "images":
            try:
                candidate.relative_to(root.resolve())
            except ValueError:
                continue
            refs.add(candidate)
    return refs


def _image_plan_for_html_items(
    html_items: list[dict[str, Any]],
    root: Path,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
) -> tuple[list[dict[str, Any]], int]:
    """只返回未被同账号目录下任何保留 HTML 引用的图片。"""
    items_by_account: dict[Path, list[dict[str, Any]]] = defaultdict(list)
    for item in html_items:
        items_by_account[Path(item["path"]).parent].append(item)

    image_items: list[dict[str, Any]] = []
    protected_count = 0

    total_accounts = len(items_by_account)
    for account_index, (account_dir, account_items) in enumerate(items_by_account.items(), start=1):
        if progress_callback:
            try:
                progress_callback({
                    "phase": "scan_images",
                    "accounts_done": account_index - 1,
                    "accounts_total": total_accounts,
                })
            except Exception:
                pass
        candidate_paths = {Path(item["path"]).resolve() for item in account_items}
        all_html = [
            path for path in account_dir.glob("*.html")
            if _is_safe_file(path, root)
        ]
        protected_refs: set[Path] = set()
        for html_path in all_html:
            if html_path.resolve() in candidate_paths:
                continue
            protected_refs.update(_local_image_refs(html_path, account_dir, root))

        image_to_articles: dict[Path, set[int]] = defaultdict(set)
        for item in account_items:
            html_path = Path(item["path"])
            for image_path in _local_image_refs(html_path, account_dir, root):
                if image_path in protected_refs:
                    protected_count += 1
                    continue
                if _is_safe_file(image_path, root):
                    image_to_articles[image_path].add(int(item["article_id"]))

        for image_path, article_ids in image_to_articles.items():
            try:
                size = image_path.stat().st_size
            except OSError:
                continue
            image_items.append({
                "path": str(image_path),
                "relative_path": str(image_path.relative_to(root)),
                "bytes": int(size),
                "article_ids": sorted(article_ids),
            })

    image_items.sort(key=lambda x: x["relative_path"])
    return image_items, protected_count


def build_plan(
    include_images: bool = True,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    root = CONTEXT_DIR.resolve()
    started = time.time()

    def emit(**payload: Any) -> None:
        if progress_callback:
            try:
                progress_callback(payload)
            except Exception:
                pass

    base: dict[str, Any] = {
        "context_dir": str(root),
        "context_exists": root.exists() and root.is_dir(),
        "include_images": bool(include_images),
        "db_candidate_articles": 0,
        "matched_html_files": 0,
        "missing_context_files": 0,
        "html_bytes": 0,
        "image_files": 0,
        "image_bytes": 0,
        "protected_shared_image_refs": 0,
        "total_files": 0,
        "total_bytes": 0,
        "elapsed_ms": 0,
        "html_samples": [],
        "image_samples": [],
    }
    if not base["context_exists"]:
        base["elapsed_ms"] = int((time.time() - started) * 1000)
        return base

    with mysql() as cursor:
        rows = _candidate_rows(cursor)

    html_items: list[dict[str, Any]] = []
    for row in rows:
        html_path = resolve_article_html(root, row)
        if html_path is None:
            base["missing_context_files"] += 1
            continue
        try:
            size = html_path.stat().st_size
        except OSError:
            base["missing_context_files"] += 1
            continue
        html_items.append({
            "article_id": int(row["id"]),
            "account_name": row.get("account_name") or "",
            "title": row.get("title") or "",
            "path": str(html_path),
            "relative_path": str(html_path.relative_to(root)),
            "bytes": int(size),
        })

    base["db_candidate_articles"] = len(rows)
    base["matched_html_files"] = len(html_items)
    base["html_bytes"] = sum(int(x["bytes"]) for x in html_items)
    base["html_samples"] = [
        {k: x[k] for k in ("article_id", "account_name", "title", "relative_path", "bytes")}
        for x in html_items[:30]
    ]
    emit(phase="scan_html", matched_html=len(html_items), missing=base["missing_context_files"])

    image_items: list[dict[str, Any]] = []
    if include_images:
        image_items, protected_count = _image_plan_for_html_items(
            html_items,
            root,
            progress_callback=progress_callback,
        )
        base["protected_shared_image_refs"] = protected_count
        base["image_files"] = len(image_items)
        base["image_bytes"] = sum(int(x["bytes"]) for x in image_items)
        base["image_samples"] = [
            {
                "relative_path": x["relative_path"],
                "bytes": x["bytes"],
                "article_ids": x["article_ids"][:10],
            }
            for x in image_items[:30]
        ]
        emit(phase="scan_images", image_files=len(image_items), image_bytes=base["image_bytes"])

    base["total_files"] = len(html_items) + len(image_items)
    base["total_bytes"] = base["html_bytes"] + base["image_bytes"]
    base["elapsed_ms"] = int((time.time() - started) * 1000)
    base["html_items"] = html_items
    base["image_items"] = image_items
    return base


def public_plan(plan: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in plan.items() if k not in ("html_items", "image_items")}


def preview_cleanup(include_images: bool = True) -> dict[str, Any]:
    return public_plan(build_plan(include_images=include_images))


def _write_audit_row(writer, row: list[Any]) -> None:
    writer.writerow(row)


def execute_cleanup(
    include_images: bool = True,
    progress_callback: Callable[[dict[str, Any]], None] | None = None,
) -> dict[str, Any]:
    started = time.time()
    batch_id = datetime.now().strftime("%Y%m%d_%H%M%S")
    audit_dir = AUDIT_ROOT / batch_id
    audit_dir.mkdir(parents=True, exist_ok=True)
    audit_csv = audit_dir / f"context清理清单_{batch_id}.csv"
    trash_dir = TRASH_ROOT / f"crawl_wechat_context_{batch_id}"
    trash_dir.mkdir(parents=True, exist_ok=True)

    def emit(**payload: Any) -> None:
        if progress_callback:
            try:
                progress_callback(payload)
            except Exception:
                pass

    plan = build_plan(include_images=include_images, progress_callback=progress_callback)
    root = Path(plan["context_dir"]).resolve()

    # 删除前再查一次状态，缩小“预览后文章被改回未读/收藏”的竞态窗口。
    with mysql() as cursor:
        current_rows = _candidate_rows(cursor)
    current_by_id = {int(row["id"]): row for row in current_rows}
    allowed_html_items: list[dict[str, Any]] = []
    for item in plan.get("html_items", []):
        row = current_by_id.get(int(item["article_id"]))
        current_path = resolve_article_html(root, row) if row else None
        source = Path(item["path"])
        if row and current_path and source.resolve() == current_path and _is_safe_file(source, root):
            allowed_html_items.append(item)

    if len(allowed_html_items) != len(plan.get("html_items", [])):
        # 状态发生变化时，以最终允许删除的 HTML 重新计算共享图片保护。
        image_items, _ = _image_plan_for_html_items(
            allowed_html_items,
            root,
            progress_callback=progress_callback,
        )
    else:
        image_items = plan.get("image_items", []) if include_images else []

    files: list[tuple[str, dict[str, Any]]] = [
        ("html", item) for item in allowed_html_items
    ] + [
        ("image", item) for item in image_items
    ]

    moved_files = 0
    failed_files = 0
    moved_bytes = 0
    affected_account_dirs: set[Path] = set()

    with audit_csv.open("w", encoding="utf-8-sig", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(CLEANUP_FIELDS)

        for index, (kind, item) in enumerate(files, start=1):
            source = Path(item["path"])
            article_id = item.get("article_id", "")
            article_ids = ",".join(str(x) for x in item.get("article_ids", []))
            account = item.get("account_name", "")
            title = item.get("title", "")
            original = str(source)
            try:
                if not _is_safe_file(source, root):
                    raise FileNotFoundError("文件不存在、是符号链接或已超出 context 目录")
                relative = source.resolve().relative_to(root)
                destination = trash_dir / relative
                destination.parent.mkdir(parents=True, exist_ok=True)
                if destination.exists():
                    destination = destination.with_name(
                        f"{destination.stem}_{uuid.uuid4().hex[:8]}{destination.suffix}"
                    )
                size = int(item.get("bytes") or source.stat().st_size)
                shutil.move(str(source), str(destination))
                moved_files += 1
                moved_bytes += size
                if kind == "html":
                    affected_account_dirs.add(source.parent)
                _write_audit_row(writer, [
                    batch_id, kind, article_id, article_ids, account, title,
                    original, str(destination), size, "moved_to_trash", "",
                ])
            except Exception as exc:
                failed_files += 1
                _write_audit_row(writer, [
                    batch_id, kind, article_id, article_ids, account, title,
                    original, "", int(item.get("bytes") or 0), "failed",
                    f"{type(exc).__name__}: {exc}"[:500],
                ])
            if index % 25 == 0 or index == len(files):
                emit(
                    phase="moving",
                    done=index,
                    total=len(files),
                    moved_files=moved_files,
                    failed_files=failed_files,
                    moved_bytes=moved_bytes,
                )

    removed_empty_dirs: list[str] = []
    for account_dir in affected_account_dirs:
        images_dir = account_dir / "images"
        for directory in (images_dir, account_dir):
            try:
                directory.rmdir()
                removed_empty_dirs.append(str(directory))
            except OSError:
                pass

    result = public_plan(plan)
    result.update({
        "batch_id": batch_id,
        "audit_csv": str(audit_csv),
        "audit_dir": str(audit_dir),
        "trash_dir": str(trash_dir),
        "deleted_candidate_html": len(allowed_html_items),
        "planned_candidate_html": len(plan.get("html_items", [])),
        "deleted_image_files": moved_files - len(allowed_html_items),
        "moved_files": moved_files,
        "failed_files": failed_files,
        "moved_bytes": moved_bytes,
        "removed_empty_dirs": removed_empty_dirs,
        "elapsed_ms": int((time.time() - started) * 1000),
    })
    return result
