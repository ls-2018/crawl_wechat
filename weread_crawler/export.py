import csv
import json
import time
from pathlib import Path

from . import config
from .api import strip_html


def export(store, formats=("json", "csv", "md"), out_dir=None, with_content=True, account_id=None):
    out_dir = Path(out_dir or config.EXPORT_DIR)
    out_dir.mkdir(parents=True, exist_ok=True)
    rows = list(store.articles(account_id=account_id, with_content=with_content))
    stamp = time.strftime("%Y%m%d-%H%M%S")
    written = []

    if "json" in formats:
        path = out_dir / f"weread-articles-{stamp}.json"
        path.write_text(json.dumps(rows, ensure_ascii=False, indent=2), "utf-8")
        written.append(path)

    if "csv" in formats:
        path = out_dir / f"weread-articles-{stamp}.csv"
        with path.open("w", newline="", encoding="utf-8-sig") as handle:
            writer = csv.writer(handle)
            writer.writerow(["account_id", "title", "url", "publish_time", "digest", "content_text"])
            for row in rows:
                writer.writerow([
                    row.get("account_id", ""),
                    row.get("title", ""),
                    row.get("url", ""),
                    row.get("publish_time", ""),
                    row.get("digest", ""),
                    strip_html(row.get("content_html") or ""),
                ])
        written.append(path)

    if "md" in formats:
        path = out_dir / f"weread-articles-{stamp}.md"
        lines = ["# 微信读书公众号文章导出", ""]
        for row in rows:
            lines.append(f"## {row.get('title') or '(无标题)'}")
            lines.append("")
            lines.append(f"- 公众号：{row.get('account_id')}")
            lines.append(f"- 原文：{row.get('url')}")
            lines.append("")
            text = strip_html(row.get("content_html") or "") if with_content else ""
            if text:
                lines.append(text)
                lines.append("")
        path.write_text("\n".join(lines), "utf-8")
        written.append(path)

    return written
