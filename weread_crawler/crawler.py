import fcntl
import hashlib
import os
import random
import re
import subprocess
import sys
import threading
import time
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from pathlib import Path

from . import config
from .api import WeReadClient
from .errors import AuthExpired, RiskControl
from .session import WeReadSession
from .store import open_store


def _log(message):
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def _log_dead_account(title, book_id):
    """失效账号单独记账：追加到 ~/.wechat_crawler/logs/dead_accounts.log。

    只记账号，一行一条，格式：账号名\tbook_id；每个账号只记一次。
    """
    path = Path.home() / ".wechat_crawler" / "logs" / "dead_accounts.log"
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists() and book_id in path.read_text(encoding="utf-8"):
            return
        with open(path, "a", encoding="utf-8") as f:
            f.write(f"{title}\t{book_id}\n")
    except OSError:
        pass


class _LinkFetcher:
    """并发获取文章真实链接；全局限速，风控时立即停止整批。"""

    def __init__(self, workers=4, min_interval=1.5):
        self.workers = max(1, int(workers))
        self.min_interval = max(0.0, float(min_interval or 0))
        self._local = threading.local()
        self._rate_lock = threading.Lock()
        self._next_request_at = 0.0
        self._risk = None

    def _throttle(self):
        if self.min_interval <= 0:
            return
        with self._rate_lock:
            now = time.monotonic()
            wait = max(0.0, self._next_request_at - now)
            self._next_request_at = max(now, self._next_request_at) + self.min_interval
        if wait > 0:
            time.sleep(wait)

    def _record_risk(self, exc):
        code = getattr(exc, "code", None)
        if code in (-2014, -2041):
            with self._rate_lock:
                if self._risk is None:
                    self._risk = exc
            return True
        return False

    def _client(self):
        client = getattr(self._local, "client", None)
        if client is None:
            session = WeReadSession()
            session.ensure(interactive=False)
            client = WeReadClient(session)
            self._local.client = client
        return client

    def fetch(self, review_id):
        """单篇取链接；普通失败留空，风控必须抛给主流程暂停所有请求。"""
        if self._risk is not None:
            return ""
        self._throttle()
        if self._risk is not None:
            return ""
        try:
            return self._client().article_link(review_id)
        except Exception as exc:
            if self._record_risk(exc):
                raise
            _log(f"    链接获取失败 {review_id}: {exc}")
            return ""

    def fetch_many(self, review_ids):
        """并发取一批链接；遇到风控不再启动队列中的剩余任务。"""
        review_ids = list(review_ids)
        if not review_ids:
            return []
        if self.workers <= 1:
            results = []
            for rid in review_ids:
                if self._risk is not None:
                    break
                results.append(self.fetch(rid))
            results.extend([""] * (len(review_ids) - len(results)))
            if self._risk is not None:
                raise self._risk
            return results
        results = [""] * len(review_ids)
        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            futures = {}
            for index, rid in enumerate(review_ids):
                if self._risk is not None:
                    break
                futures[pool.submit(self.fetch, rid)] = index
            for future, index in futures.items():
                try:
                    results[index] = future.result()
                except Exception as exc:
                    # 取消尚未开始的任务，避免继续并发撞风控。
                    for pending in futures:
                        pending.cancel()
                    raise
        if self._risk is not None:
            raise self._risk
        return results


class _ContentFetcher:
    """并发获取文章详情；全局限速，遇到风控立即停止整批。"""

    def __init__(self, workers=2, min_interval=1.0):
        self.workers = max(1, int(workers))
        self.min_interval = max(0.0, float(min_interval or 0))
        self._local = threading.local()
        self._rate_lock = threading.Lock()
        self._next_request_at = 0.0
        self._risk = None

    def _throttle(self):
        if self.min_interval <= 0:
            return
        with self._rate_lock:
            now = time.monotonic()
            wait = max(0.0, self._next_request_at - now)
            self._next_request_at = max(now, self._next_request_at) + self.min_interval
        if wait > 0:
            time.sleep(wait)

    def _record_risk(self, exc):
        code = getattr(exc, "code", None)
        if code in (-2014, -2041):
            with self._rate_lock:
                if self._risk is None:
                    self._risk = exc
            return True
        return False

    def _client(self):
        client = getattr(self._local, "client", None)
        if client is None:
            session = WeReadSession()
            session.ensure(interactive=False)
            client = WeReadClient(session)
            self._local.client = client
        return client

    def _enrich(self, item, title, pos, with_content, save_context, saver):
        if self._risk is not None:
            raise self._risk
        review_id = item.get("review_id")
        self._throttle()
        if self._risk is not None:
            raise self._risk
        try:
            content_html, link = self._client().article_content_with_link(review_id)
        except RiskControl as exc:
            self._record_risk(exc)
            raise
        except Exception as exc:
            _log(f"{pos}  正文抓取失败 {review_id}: {exc}")
            return
        if with_content and content_html:
            item["content_html"] = content_html
        # ↓ ContentFetcher 顺带拿的 link 只在 item 还没 url 时才填
        # （LinkFetcher 是轻量并发，可能先跑完并已填好）
        if link and not item.get("url"):
            item["url"] = link
        if save_context and config.SAVE_CONTEXT and content_html and callable(saver):
            try:
                saver(title, item, content_html)
            except Exception as exc:
                _log(f"{pos}  文章详情落盘失败 {review_id}: {exc}")

    def fetch_many(self, items, title, pos="", with_content=False, saver=None):
        items = list(items or [])
        if not items:
            return items
        save_context = bool(config.SAVE_CONTEXT)
        if self.workers <= 1:
            for item in items:
                self._enrich(
                    item, title, pos, with_content, save_context, saver)
            return items

        with ThreadPoolExecutor(max_workers=self.workers) as pool:
            futures = {}
            for item in items:
                if self._risk is not None:
                    break
                future = pool.submit(
                    self._enrich, item, title, pos,
                    with_content, save_context, saver,
                )
                futures[future] = item
            for future in as_completed(futures):
                try:
                    future.result()
                except RiskControl:
                    for pending in futures:
                        pending.cancel()
                    raise
        if self._risk is not None:
            raise self._risk
        return items


class Crawler:
    def __init__(self, session, store=None, page_interval=None, content_interval=None,
                 account_interval=None):
        self.session = session
        self.client = WeReadClient(session)
        self.store = store or open_store()
        self.page_interval = config.DEFAULT_PAGE_INTERVAL if page_interval is None else page_interval
        configured_content_interval = (
            config.DEFAULT_CONTENT_INTERVAL if content_interval is None
            else content_interval
        )
        # SAVE_CONTEXT 会在“正文：关”时仍逐篇请求正文；0 间隔曾造成
        # 每分钟数十次 content 请求并触发 -2014。默认至少 2 秒。
        self.content_interval = max(
            2.0, float(configured_content_interval or 0))
        self.account_interval = (
            config.DEFAULT_ACCOUNT_INTERVAL if account_interval is None else account_interval
        )
        # 链接预取曾使用 20 线程且没有全局间隔，正文接口容易触发 -2014。
        # 0 为关闭（链接留空，交给补链接任务）。
        self.link_workers = int(os.getenv("WEREAD_LINK_WORKERS", "2"))
        self.link_min_interval = float(
            os.getenv("WEREAD_LINK_MIN_INTERVAL", "1.5") or "1.5")
        # 文章详情并发只作用于同一页新文章；默认 3 线程，并保留全局限速。
        self.content_workers = max(
            1, int(os.getenv("WEREAD_CONTENT_WORKERS", "2") or "2"))
        raw_content_min_interval = os.getenv("WEREAD_CONTENT_MIN_INTERVAL")
        if raw_content_min_interval is None or not str(raw_content_min_interval).strip():
            # 旧配置只有每篇正文间隔：并发时把它平滑成全局请求起跑间隔，
            # 同时设置 1.2s 下限，避免多线程把请求打成瞬时突发。
            self.content_min_interval = max(
                1.2, min(3.0, self.content_interval / self.content_workers))
        else:
            self.content_min_interval = max(0.0, float(raw_content_min_interval or 0))
        # 当前正在爬的公众号名，触发风控时供自动导航搜索定位
        self.current_account = None
        self._link_fetcher = None
        self._content_fetcher = None
        self._on_article = None
        # 长历史采集的真实进度心跳；sub app 注入，CLI 为空操作。
        self.on_activity = None
        self._art_position = ""
        self._art_added = 0

    _CONTEXT_TMPL = """<!DOCTYPE html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<meta name="referrer" content="no-referrer">
<title>{title}</title>
<style>
  body {{ margin:0; background:#f6f7f9; color:#262626;
    font-family:-apple-system,BlinkMacSystemFont,"Helvetica Neue","PingFang SC","Microsoft YaHei",sans-serif; }}
  .wrap {{ max-width:720px; margin:0 auto; padding:28px 16px 72px; }}
  .card {{ background:#fff; border-radius:14px; padding:30px 28px 40px;
    box-shadow:0 1px 4px rgba(0,0,0,.07); }}
  h1 {{ font-size:22px; line-height:1.55; margin:0 0 12px; }}
  .meta {{ font-size:13px; color:#8a8a8a; margin-bottom:24px;
    padding-bottom:16px; border-bottom:1px solid #f0f0f0; }}
  .meta span + span::before {{ content:"·"; margin:0 6px; color:#c9c9c9; }}
  .meta a {{ color:#576b95; text-decoration:none; }}
  .meta a:hover {{ text-decoration:underline; }}
  .content {{ font-size:16px; line-height:1.8; overflow-wrap:break-word; }}
  .content img {{ max-width:100%; height:auto; border-radius:6px; }}
  .content p {{ margin:.85em 0; }}
  .content pre,.content code {{ background:#f5f6f7; border-radius:6px; }}
  .content pre {{ padding:12px 14px; overflow-x:auto; }}
  .content blockquote {{ margin:1em 0; padding:.4em 1em;
    border-left:3px solid #d9dbe0; background:#fafbfc; color:#5a5a5a; }}
  @media (prefers-color-scheme: dark) {{ body {{ background:#17181a; }} }}
</style>
</head>
<body><div class="wrap"><div class="card">
<h1>{title}</h1>
<div class="meta"><span>{account}</span><span>{date}</span>{link_html}</div>
<div class="content">
{body}
</div>
</div></div></body></html>
"""

    @staticmethod
    def _localize_images(account_dir, html):
        """把正文里的远程图片下载到 <账号>/images/，HTML 改为相对路径引用；
        下载失败保留原远程地址。"""
        def repl(m):
            url = m.group(2)
            if not url.startswith("http"):
                return m.group(0)
            try:
                fmt = re.search(r"wx_fmt=(\w+)", url)
                ext = (fmt.group(1).lower() if fmt else "")
                if ext not in ("png", "jpg", "jpeg", "gif", "webp", "svg"):
                    pm = re.search(r"\.(png|jpe?g|gif|webp)", url, re.I)
                    ext = pm.group(1).lower() if pm else "jpg"
                rel = f"images/{hashlib.md5(url.encode()).hexdigest()[:16]}.{ext}"
                dst = account_dir / rel
                if not dst.exists():
                    dst.parent.mkdir(parents=True, exist_ok=True)
                    req = urllib.request.Request(url, headers={
                        "User-Agent": config.USER_AGENT})
                    data = urllib.request.urlopen(req, timeout=20).read()
                    if data:
                        # 多线程可能同时命中同一图片哈希：先写线程唯一临时文件，
                        # 再原子替换，避免另一个线程读到写了一半的图片。
                        tmp = dst.with_name(
                            f".{dst.name}.{threading.get_ident()}.tmp")
                        try:
                            tmp.write_bytes(data)
                            os.replace(tmp, dst)
                        finally:
                            try:
                                tmp.unlink()
                            except OSError:
                                pass
                if dst.exists():
                    return m.group(1) + rel + m.group(3)
            except Exception:
                pass
            return m.group(0)
        return re.sub(r'(<img[^>]*\bsrc=")([^"]+)(")', repl, html)

    @classmethod
    def _save_context(cls, account_title, item, content_html, context_dir=None):
        """文章详情落盘：CONTEXT_DIR/<账号>/<日期>_<review_id>.html（美观模板），已存在则跳过。"""
        try:
            safe = re.sub(r'[\\/:*?"<>|\s]+', "_", account_title or "unknown").strip("_")[:60]
            d = (Path(context_dir) if context_dir else config.CONTEXT_DIR) / (safe or "unknown")
            d.mkdir(parents=True, exist_ok=True)
            pt = item.get("publish_time")
            date = time.strftime("%Y-%m-%d", time.localtime(pt)) if pt else ""
            stamp = time.strftime("%Y%m%d-%H%M%S", time.localtime(pt)) if pt \
                else time.strftime("%Y%m%d-%H%M%S")
            safe_title = re.sub(r'[\\/:*?"<>|\s]+', "_",
                                (item.get("title") or "untitled")).strip("_")[:80] or "untitled"
            fn = d / f"{safe_title}_{stamp}.html"
            if fn.exists():
                return
            esc = lambda s: (s or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
            url = item.get("url") or ""
            link_html = (
                f'<span><a href="{esc(url)}" target="_blank">阅读原文</a></span>'
                if url.startswith("http") else "")
            # 微信正文图片是懒加载 data-src，本地打开需转成 src 才能显示
            body_html = re.sub(r"\bdata-src=", "src=", content_html)
            body_html = cls._localize_images(d, body_html)
            html_text = cls._CONTEXT_TMPL.format(
                title=esc(item.get("title") or "(未取到标题)"),
                account=esc(account_title), date=date,
                link_html=link_html, body=body_html)
            tmp_fn = fn.with_name(f".{fn.name}.{threading.get_ident()}.tmp")
            try:
                tmp_fn.write_text(html_text, encoding="utf-8")
                os.replace(tmp_fn, fn)
            finally:
                try:
                    tmp_fn.unlink()
                except OSError:
                    pass
        except Exception as exc:
            _log(f"    文章详情落盘失败 {item.get('review_id')}: {exc}")

    def _human_touch(self):
        """偶发干扰行为：像人切换页面一样访问一次书架页，
        稀释「纯接口裸奔」的请求特征。"""
        try:
            self.session.request("GET", config.WEREAD_WEB_BASE + "/web/shelf")
            _log("    干扰行为：访问书架页（模拟人切换页面）")
        except Exception:
            pass

    @staticmethod
    def _sleep(seconds, label="缓冲"):
        """模拟人类节奏的随机等待：中位数≈基础间隔，多数偏短、偶发长停顿。"""
        if not seconds or seconds <= 0:
            return
        # 配置 2 秒下的随机因子可能低于 1，实际等待会偏短；保留下限，
        # 避免“最小间隔”名存实亡。
        if label == "正文缓冲":
            seconds = max(2.0, seconds)
        # 对数正态分布：比均匀分布更像人的行为——大部分偏快，偶尔拖长
        actual = seconds * random.lognormvariate(0, 0.45)
        # 偶尔像人一样停下来看一会儿内容（~12% 概率的长停顿）
        if random.random() < 0.12:
            actual = max(actual, seconds * random.uniform(2.0, 3.0))
        actual = min(actual, seconds * 3.0)
        if label == "正文缓冲":
            actual = max(2.0, actual)
        _log(f"    {label} {actual:.1f}s")
        time.sleep(actual)

    def sync(self, account_filter=None, max_pages=None, with_content=True, full=False,
             interactive=False, max_new_articles=None, on_progress=None,
             defer_check=None, on_article=None):
        max_pages = config.DEFAULT_MAX_PAGES if max_pages is None else max_pages
        self._on_article = on_article
        budget = {
            "remaining": max_new_articles or 0,
            "limited": bool(max_new_articles),
            "batch_total": 0,
        }
        self.session.ensure(interactive=interactive)
        rows = self.store.accounts()
        known = {
            row["book_id"]: row["title"]
            for row in rows
            if row.get("title") and row["title"] != row["book_id"]
        }
        accounts = self.client.subscriptions(titles=known, resolve=True)
        if not accounts:
            _log("书架「公众号」分组为空。请先在微信读书里订阅公众号。")
            return {"accounts": 0, "new_articles": 0, "cap_hit": False}
        selected = accounts
        resumable = account_filter is None
        if account_filter:
            keyword = str(account_filter).strip().lower()

            def matches(items):
                return [
                    a for a in items
                    if keyword in str(a["title"]).lower() or keyword == a["book_id"].lower()
                ]

            selected = matches(accounts)
            if not selected:
                _log("已知名称里没有匹配项，正在获取公众号名称…")
                accounts = self.client.subscriptions(titles=known, resolve=True)
                selected = matches(accounts)
            if not selected:
                _log(f"没有匹配的公众号：{account_filter}")
                return {"accounts": 0, "new_articles": 0, "cap_hit": False}

        total_accounts = len(selected)
        base_index = 0
        skipped = 0
        if resumable:
            round_started = self.store.begin_round()
            # 只跳过「本轮已爬过且历史已补完」的账号；
            # 补历史中断的账号（backfilled=0）不跳过，下轮从断点自动续爬
            done_ids = {
                row["book_id"] for row in rows
                if int(row.get("last_crawl_at") or 0) >= round_started
                and int(row.get("backfilled") or 0) == 1
            }
            skipped = sum(1 for a in selected if a["book_id"] in done_ids)
            if skipped:
                selected = [a for a in selected if a["book_id"] not in done_ids]
                base_index = skipped
                _log(f"续传上次中断进度，跳过已完成 {skipped} 个公众号")
                if not selected:
                    self.store.end_round()
                    _log("上次进度已全部完成")
                    return {
                        "accounts": skipped,
                        "new_articles": 0,
                        "cap_hit": False,
                    }

        for account in selected:
            if account["title"] and account["title"] != account["book_id"]:
                self.store.upsert_account(account["book_id"], account["title"], account["cover"])

        _log(f"开始同步 {len(selected)} 个公众号"
             f"（{'全量' if full else '增量'}，正文：{'开' if with_content else '关'}）")
        if with_content or config.SAVE_CONTEXT:
            if self.content_workers > 1:
                _log(f"文章详情并发：{self.content_workers} 线程，"
                     f"全局请求间隔≥{self.content_min_interval:.1f}s")
            else:
                _log(f"文章详情串行：每篇缓冲≥{self.content_interval:.1f}s")

        def report(index, added, title=""):
            if on_progress is None:
                return
            try:
                on_progress(index, total_accounts, added, title)
            except Exception:
                pass

        total_new = 0
        cap_hit = False
        deferred = 0
        relogins = 0
        consecutive_account_errors = 0
        # 书架里失效公众号的占位条目：公众号迁移/注销/冻结后旧条目变成
        # 这种名字，爬不到任何文章，自动导航去搜索它也永远搜不到
        dead_marks = ("已迁移", "已注销", "已冻结")
        for index, account in enumerate(selected):
            position = f"{base_index + index + 1}/{total_accounts}"
            if any(m in (account["title"] or "") for m in dead_marks):
                _log(f"[{position}] 跳过失效条目「{account['title']}」"
                     "（公众号已迁移/注销/冻结：请在微信读书里搜索并关注"
                     "新账号，旧条目可取关）")
                _log_dead_account(account["title"], account["book_id"])
                continue
            self.current_account = account["title"]
            if defer_check is not None:
                try:
                    retry_after = float(defer_check(account["title"]) or 0)
                except Exception:
                    retry_after = 0
                if retry_after > 0:
                    deferred += 1
                    _log(f"[{position}] 临时延后「{account['title']}」，"
                         f"{retry_after/60:.0f} 分钟后再试，先处理后续公众号")
                    continue
            _log(f"[{position}] 正在爬取 {account['title']}")
            report(base_index + index + 1, total_new, account["title"])

            def account_progress(new_count, title=account["title"]):
                report(base_index + index + 1, total_new + new_count, title)

            account_ok = False
            while True:
                try:
                    total_new += self._crawl_account(
                        account, max_pages, with_content, full, budget,
                        position=position,
                        progress=account_progress,
                    )
                    account_ok = True
                    break
                except AuthExpired:
                    relogins += 1
                    if not interactive or relogins > 3:
                        raise
                    _log(f"登录态中途失效，启动独立登录（{relogins}/3）…")
                    self._relogin_subprocess()
                    time.sleep(5)
                except RiskControl:
                    raise
                except Exception as exc:
                    # 单个账号的偶发异常（名称解析、单页结构、DB 抖动等）
                    # 不能中断整轮，否则后面的公众号永远轮不到。
                    # 未 mark_account，下轮/下次启动会自动重试该账号。
                    consecutive_account_errors += 1
                    _log(f"{position}[{account['title']}] 账号处理失败，"
                         f"跳过并稍后重试（连续 {consecutive_account_errors} 个失败）："
                         f"{type(exc).__name__}: {exc}")
                    if consecutive_account_errors >= 5:
                        raise RuntimeError(
                            f"连续 {consecutive_account_errors} 个公众号处理失败，"
                            "疑似全局故障，结束本轮等待下次重试"
                        ) from exc
                    break
            if account_ok:
                consecutive_account_errors = 0
                if defer_check is not None:
                    try:
                        defer_check(account["title"], success=True)
                    except Exception:
                        pass
            report(base_index + index + 1, total_new, account["title"])
            if budget["limited"] and budget["remaining"] <= 0:
                cap_hit = True
                _log(f"达到单次新增上限 {max_new_articles} 篇，剩余公众号稍后继续")
                break
            if index < len(selected) - 1:
                self._sleep(self.account_interval, "公众号间隔")
        if not cap_hit and deferred == 0:
            self.store.end_round()
        if deferred:
            _log(f"本轮有 {deferred} 个公众号处于临时延后，"
                 "保留轮次，到期后自动重试")
        _log(f"同步完成，本次新增 {total_new} 篇，本地共 {self.store.article_count()} 篇")
        return {
            "accounts": len(selected), "new_articles": total_new,
            "cap_hit": cap_hit, "deferred": deferred,
        }

    def _relogin_subprocess(self):
        """独立进程里完成扫码，避免 Tk 窗口异常把监听进程带崩。"""
        try:
            subprocess.run(
                [sys.executable, "-m", "weread_crawler", "login"],
                cwd=str(config.PROJECT_ROOT),
                timeout=300,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise AuthExpired("独立登录进程超时")
        self.session.reload()
        self.session.ensure(interactive=False)

    def _enrich_contents(self, new_items, title, pos, with_content):
        """抓取本页新文章详情；并发时限速并在风控时整体中止。"""
        if not new_items or not (with_content or config.SAVE_CONTEXT):
            return
        if self.content_workers <= 1:
            for item in new_items:
                try:
                    content_html, link = self.client.article_content_with_link(
                        item["review_id"]
                    )
                    if with_content:
                        item["content_html"] = content_html
                    if link:
                        item["url"] = link
                    if config.SAVE_CONTEXT and content_html:
                        self._save_context(title, item, content_html)
                except RiskControl:
                    raise
                except Exception as exc:
                    _log(f"{pos}  正文抓取失败 {item['review_id']}: {exc}")
                self._sleep(self.content_interval, "正文缓冲")
            return

        if self._content_fetcher is None:
            self._content_fetcher = _ContentFetcher(
                self.content_workers, self.content_min_interval)
        self._content_fetcher.fetch_many(
            new_items,
            title,
            pos=pos,
            with_content=with_content,
            saver=self._save_context,
        )

    def _crawl_account(self, account, max_pages, with_content, full, budget=None,
                       position="", progress=None):
        """单个公众号的两遍调度，兼容中断续爬与增量抓新：

        - Pass 1（增量）：永远从 offset=0 往回翻，抓最新发布的文章，
          整页都已入库即停。补历史期间也能第一时间抓到新文章。
        - Pass 2（补历史）：仅当历史未补完（backfilled=0）时执行，
          从落盘的 backfill_offset 断点继续往更早翻，重启后不丢进度。
        """
        budget = budget or {"remaining": 0, "limited": False}
        pos = f"[{position}] " if position else ""
        book_id = account["book_id"]
        title = account["title"]
        self.store.ensure_account(book_id, title)
        backfilled, backfill_offset = self.store.backfill_state(book_id)
        account_new = {"count": 0}
        last_review_id = None
        self._art_position = position
        self._art_added = 0

        def on_pass_new(n, last_id=None):
            account_new["count"] += n
            self._art_added = account_new["count"]
            nonlocal last_review_id
            if last_id and not last_review_id:
                last_review_id = last_id
            if progress is not None:
                try:
                    progress(account_new["count"])
                except Exception:
                    pass
            return account_new["count"]

        # Pass 1：增量抓新。仅当历史已补完（backfilled=1）或历史有断点
        # （offset>0）时执行；全新公众号从 0 开始补历史时天然覆盖最新页，
        # 跳过 Pass1 避免整段历史重复请求。
        new1 = 0
        if backfilled or backfill_offset > 0:
            new1, _ = self._crawl_pass(
                book_id, title, 0, is_backfill=False,
                max_pages=max_pages, with_content=with_content, budget=budget,
                pos=pos, on_page_new=on_pass_new,
            )
        # Pass 2：补历史（从断点继续）
        if full and not backfilled:
            if backfill_offset:
                _log(f"{pos}[{title}] 历史未补完，从 offset={backfill_offset} 继续往更早补")
            new2, _ = self._crawl_pass(
                book_id, title, backfill_offset, is_backfill=True,
                max_pages=max_pages, with_content=with_content, budget=budget,
                pos=pos, on_page_new=on_pass_new,
            )
        else:
            new2 = 0

        total = self.store.article_count(book_id)
        self.store.mark_account(book_id, total, last_review_id, None)
        _log(f"{title} ({position}) 新增 {account_new['count']} 篇")
        return account_new["count"]

    def _crawl_pass(self, book_id, title, start_offset, is_backfill,
                    max_pages, with_content, budget, pos="", on_page_new=None):
        """一遍翻页抓取。

        is_backfill=False：增量模式，从最新往回翻，整页已入库即停，
            不推进历史断点；
        is_backfill=True ：补历史模式，从 start_offset 往更早翻，
            每页落盘断点，翻到最早（groups==0）标记 backfilled=1。
        返回 (本遍新增数, 首篇文章 review_id)。
        """
        label = "补历史" if is_backfill else "增量"
        offset = start_offset
        new_count = 0
        first_review_id = None
        pages = 0
        try:
            while max_pages <= 0 or pages < max_pages:
                if budget["limited"] and budget["remaining"] <= 0:
                    break
                if self.on_activity is not None:
                    self.on_activity("articles-request", account=self.current_account,
                                     page=pages + 1, offset=offset)
                articles, groups = self.client.articles_page(book_id, offset=offset)
                if self.on_activity is not None:
                    self.on_activity("page", account=self.current_account,
                                     page=pages + 1, groups=groups)
                if groups == 0:
                    if is_backfill:
                        self.store.mark_backfilled(book_id)
                        _log(f"{pos}[{title}] 已翻到最早一页，历史补抓完成")
                    break
                pages += 1
                times = [a["publish_time"] for a in articles if a.get("publish_time")]
                span = ""
                if times:
                    newest = time.strftime("%Y-%m-%d", time.localtime(max(times)))
                    oldest = time.strftime("%Y-%m-%d", time.localtime(min(times)))
                    span = f"，{newest} ~ {oldest}"
                _log(f"{pos}  [{label}] 第 {pages} 页：{groups} 组 / {len(articles)} 篇"
                     f"（offset={offset}{span}）")
                mp_name = next((a.get("mp_name") for a in articles if a.get("mp_name")), "")
                if mp_name and mp_name != title:
                    avatar = next((a.get("mp_avatar") for a in articles if a.get("mp_avatar")), "")
                    self.store.upsert_account(book_id, mp_name, avatar)
                    title = mp_name
                # 整页去重 + 批量入库：一次 IN 查询判断已存在，一次 executemany 写入
                existing = self.store.has_articles([a["review_id"] for a in articles])
                new_items = []
                for item in articles:
                    if budget["limited"] and budget["remaining"] <= 0:
                        break
                    first_review_id = first_review_id or item["review_id"]
                    if item["review_id"] in existing:
                        continue
                    if self._on_article is not None:
                        try:
                            # 新增数实时化：整页批量入库前先算上本页已收集待入库的
                            self._on_article(title, item.get("title") or "",
                                             self._art_position,
                                             self._art_added + len(new_items))
                        except Exception:
                            pass
                    new_items.append(item)
                # 整页新文章先完成去重收集，再抓详情/链接；DB 写入仍在主线程。
                # ── LinkFetcher 和 ContentFetcher 真并发：独立跑，互不排斥 ──
                # LinkFetcher 轻（只读 og:url 头部，~128KB）→ 先跑，10+ 线程快速填 url
                # ContentFetcher 重（整篇正文，几 KB~MB）→ 后跑，2-3 线程稳妥拿 content
                # ContentFetcher 里 if link and not item.get("url") 守卫确保 LinkFetcher 先到先用
                if new_items and self.link_workers > 0:
                    if self._link_fetcher is None:
                        self._link_fetcher = _LinkFetcher(
                            self.link_workers, self.link_min_interval)
                    links = self._link_fetcher.fetch_many(
                        [i["review_id"] for i in new_items])
                    for item, link in zip(new_items, links):
                        if link:
                            item["url"] = link
                self._enrich_contents(new_items, title, pos, with_content)
                # 按 link 再去重：同一文章可能以不同 review_id 跨页重复出现，
                # 只按 aid 过滤会让已入库条目再次打印，编号回绕不递增
                # （uk_link 唯一键会静默丢弃，实际入库数 < 打印数）。
                if new_items and hasattr(self.store, "has_links"):
                    known = self.store.has_links(
                        [i.get("url") or "" for i in new_items]
                    )
                    seen_links = set()
                    kept = []
                    for item in new_items:
                        link = item.get("url") or ""
                        if link:
                            if link in known or link in seen_links:
                                continue
                            seen_links.add(link)
                        kept.append(item)
                    new_items = kept
                new_in_page = self.store.add_articles_batch(book_id, new_items) if new_items else 0
                new_count += new_in_page
                budget["batch_total"] = budget.get("batch_total", 0) + new_in_page
                if budget["limited"]:
                    budget["remaining"] = max(0, budget["remaining"] - new_in_page)
                current_total = None
                if on_page_new is not None and new_in_page:
                    current_total = on_page_new(new_in_page, first_review_id)
                if new_items:
                    # 每篇文章的编号递增：基础值是入库前该公众号的累计新增
                    base = (current_total if current_total is not None else new_count) - new_in_page
                    for idx, item in enumerate(new_items, 1):
                        line = f"{pos}[{title}]  [{base + idx}]  {item.get('title') or '(未取到标题)'}"
                        if item.get("url"):
                            line = f"{line}  {item['url']}"
                        _log(line)
                if budget["limited"] and budget["remaining"] <= 0:
                    break
                # 增量模式：整页都已入库，说明更新的文章已抓完，结束本遍
                if not is_backfill and new_in_page == 0:
                    break
                offset += groups
                # 补历史：每页落盘断点，中断/重启后可从该位置继续
                if is_backfill:
                    self.store.set_backfill_offset(book_id, offset)
                if max_pages <= 0 or pages < max_pages:
                    if random.random() < 0.10:
                        self._human_touch()
                        time.sleep(random.uniform(0.5, 2.0))
                    self._sleep(self.page_interval, "翻页缓冲")
        except (RiskControl, AuthExpired):
            raise
        except Exception as exc:
            _log(f"{pos}[{title}] {label}抓取中断：{exc}（下次从 offset={offset} 继续）")
        return new_count, first_review_id


class FileLock:
    def __init__(self, path=None):
        self.path = path or config.LOCK_PATH

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.handle = open(self.path, "w")
        try:
            fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            self.handle.close()
            raise RuntimeError("已有抓取任务在运行")
        return self

    def __exit__(self, exc_type, exc, tb):
        fcntl.flock(self.handle, fcntl.LOCK_UN)
        self.handle.close()
