import html as html_lib
import json
import os
import random
import re
import time

import requests
from html import unescape
from html.parser import HTMLParser
from urllib.parse import urlsplit

from . import config, errors
from .errors import AuthExpired, RiskControl, WeReadError, raise_for_payload

MP_PREFIX = "MP_WXS_"


def _log(message):
    print(f"[{time.strftime('%H:%M:%S')}] {message}", flush=True)


def _short_url(url):
    # 要求打印完整 URL（含 scheme/host/参数），不再截断
    return url


_OG_URL_RE = re.compile(
    r'<meta\s+property="og:url"\s+content="([^"]+)"', re.I
)


def extract_link(markup):
    """从公众号页面 HTML 的 og:url 提取真实文章链接。"""
    match = _OG_URL_RE.search(markup or "")
    if not match:
        return ""
    return unescape(match.group(1)).strip()


class _ContentParser(HTMLParser):
    """提取 id=js_content 元素的内部 HTML（支持嵌套 div）。"""

    def __init__(self):
        super().__init__(convert_charrefs=False)
        self.depth = 0
        self.parts = []
        self.found = False

    def handle_starttag(self, tag, attrs):
        attrs = dict(attrs)
        if self.depth == 0 and not self.found:
            if attrs.get("id") == "js_content" or "rich_media_content" in (attrs.get("class") or ""):
                self.found = True
                self.depth = 1
                return
        if self.found:
            self.depth += 1
            self.parts.append(self.get_starttag_text() or "")

    def handle_startendtag(self, tag, attrs):
        if self.found:
            self.parts.append(self.get_starttag_text() or "")

    def handle_endtag(self, tag):
        if not self.found:
            return
        self.depth -= 1
        if self.depth <= 0:
            self.found = False
            return
        self.parts.append(f"</{tag}>")

    def handle_data(self, data):
        if self.found:
            self.parts.append(data)

    def handle_entityref(self, name):
        if self.found:
            self.parts.append(f"&{name};")

    def handle_charref(self, name):
        if self.found:
            self.parts.append(f"&#{name};")

    def result(self):
        return "".join(self.parts).strip()


def _extract_js_single_quoted(text, marker):
    index = text.find(marker)
    if index < 0:
        return ""
    index += len(marker)
    out = []
    cursor = index
    while cursor < len(text):
        char = text[cursor]
        if char == "\\":
            out.append(text[cursor:cursor + 2])
            cursor += 2
            continue
        if char == "'":
            break
        out.append(char)
        cursor += 1
    return "".join(out)


def _js_unescape(value):
    out = []
    index = 0
    mapping = {"n": "\n", "t": "\t", "r": "\r", "'": "'", '"': '"', "\\": "\\"}
    while index < len(value):
        char = value[index]
        if char == "\\" and index + 1 < len(value):
            nxt = value[index + 1]
            if nxt == "x" and index + 3 < len(value):
                try:
                    out.append(chr(int(value[index + 2:index + 4], 16)))
                    index += 4
                    continue
                except ValueError:
                    pass
            out.append(mapping.get(nxt, nxt))
            index += 2
        else:
            out.append(char)
            index += 1
    return "".join(out)


def _fallback_content(page):
    raw = _extract_js_single_quoted(page, "content_noencode: '")
    if not raw:
        raw = _extract_js_single_quoted(page, "content_noencode:'")
    if not raw:
        return ""
    text = _js_unescape(raw).strip()
    if not text:
        return ""
    paragraphs = [html_lib.escape(p.strip()) for p in text.split("\n") if p.strip()]
    return "".join(f"<p>{p}</p>" for p in paragraphs)


def extract_content(page):
    parser = _ContentParser()
    try:
        parser.feed(page or "")
    except Exception:
        parser.parts = []
    content = parser.result()
    if content:
        return content
    fallback = _fallback_content(page or "")
    if fallback:
        return fallback
    return ""


def strip_html(value):
    text = re.sub(r"(?is)<(script|style)[^>]*>.*?</\1>", "", value or "")
    text = re.sub(r"(?i)<br\s*/?>", "\n", text)
    text = re.sub(r"(?i)</p>", "\n", text)
    text = re.sub(r"<[^>]+>", "", text)
    return html_lib.unescape(text).strip()


class WeReadClient:
    def __init__(self, session):
        self.session = session

    MAX_ATTEMPTS = 4

    def _call(self, method, url, **kwargs):
        """网络错误/5xx/429 自动退避重试，登录态失效时续期后重试。"""
        auth_retried = False
        for attempt in range(1, self.MAX_ATTEMPTS + 1):
            try:
                return self._request(method, url, **kwargs)
            except AuthExpired:
                if auth_retried or self.session.renew() is None:
                    raise
                auth_retried = True
            except RiskControl:
                raise
            except (requests.RequestException, WeReadError) as exc:
                retriable = getattr(exc, "retriable", True)
                if not retriable or attempt >= self.MAX_ATTEMPTS:
                    raise
                delay = min(30.0, 2 ** (attempt - 1)) + random.uniform(0, 0.5)
                _log(f"    {method} {_short_url(url)} 失败，{delay:.1f}s 后重试"
                     f"（{attempt}/{self.MAX_ATTEMPTS}）：{exc}")
                time.sleep(delay)
        raise WeReadError(f"请求失败：{url}")

    def _request(self, method, url, **kwargs):
        started = time.perf_counter()
        try:
            response = self.session.request(method, url, **kwargs)
        except Exception:
            elapsed = (time.perf_counter() - started) * 1000
            _log(f"    {method} {_short_url(url)} 失败 {elapsed:.0f} ms")
            raise
        elapsed = (time.perf_counter() - started) * 1000
        _log(f"    {method} {_short_url(url)} {response.status_code} {elapsed:.0f} ms")
        if response.status_code == 401:
            raise AuthExpired(f"HTTP 401 {url}")
        if response.status_code == 429:
            # HTTP 429 说明微信网关已在限流，直接升级成 RiskControl
            # 让上层全局暂停，而不是让 _call 原地重试继续撞墙。
            retry_after = response.headers.get("Retry-After", "2")
            try:
                wait_s = min(30.0, max(1.0, float(retry_after)))
            except ValueError:
                wait_s = 2.0
            body = response.text[:200] if hasattr(response, "text") else ""
            _log(f"    HTTP 429 限流，冷却 {wait_s:.0f}s 后升级 RiskControl：{url}")
            time.sleep(wait_s)
            raise RiskControl(
                f"HTTP 429 Too Many Requests：{url}（Retry-After={wait_s:.0f}s, body={body[:100]}）",
                code=-429, retriable=False,
            )
        if response.status_code != 200:
            retriable = response.status_code >= 500
            raise WeReadError(f"HTTP {response.status_code}：{url}", retriable=retriable)
        return response

    def _json(self, method, url, **kwargs):
        for attempt in range(1, 4):
            response = self._call(method, url, **kwargs)
            try:
                payload = response.json()
            except ValueError:
                if attempt >= 3:
                    raise WeReadError(f"接口返回非 JSON：{url}")
                delay = 2 * attempt + random.uniform(0, 0.5)
                _log(f"    返回非 JSON，{delay:.1f}s 后重试…")
                time.sleep(delay)
                continue
            try:
                raise_for_payload(payload, where=url)
            except WeReadError as exc:
                if exc.code in errors.TRANSIENT_CODES and attempt < 3:
                    delay = 2 * attempt + random.uniform(0.5, 1.5)
                    _log(f"    接口瞬时超时 {exc.code}，{delay:.1f}s 后重试…")
                    time.sleep(delay)
                    continue
                raise
            return payload
        raise WeReadError(f"接口返回非 JSON：{url}")

    @staticmethod
    def _initial_state(page):
        marker = "window.__INITIAL_STATE__="
        index = page.find(marker)
        if index < 0:
            return {}
        try:
            data, _ = json.JSONDecoder().raw_decode(page[index + len(marker):])
        except ValueError:
            return {}
        return data if isinstance(data, dict) else {}

    @staticmethod
    def _collect_mp_ids(node):
        found = []
        pattern = re.compile(rf"^{MP_PREFIX}\d+$")
        if isinstance(node, dict):
            for value in node.values():
                found.extend(WeReadClient._collect_mp_ids(value))
        elif isinstance(node, list):
            for value in node:
                found.extend(WeReadClient._collect_mp_ids(value))
        elif isinstance(node, str) and pattern.match(node):
            found.append(node)
        return found

    def latest_cover(self, book_id):
        payload = self._json(
            "GET",
            config.WEREAD_WEB_BASE + "/api/mp/cover",
            params={"bookId": book_id},
        )
        return {
            "title": payload.get("name") or "",
            "cover": payload.get("avatar") or payload.get("pic") or "",
        }

    def subscriptions(self, titles=None, resolve=False, interval=0.3):
        """读取 /web/shelf 页面里的「公众号」归档，得到订阅的 MP_WXS_* 列表。

        titles 为已知的 bookId -> 名称缓存；resolve=True 时对未知名称调用
        /api/mp/cover 逐个补全（会慢一些，但能显示公众号名称）。
        """
        response = self._call("GET", config.WEREAD_WEB_BASE + "/web/shelf")
        state = self._initial_state(response.text)
        shelf = state.get("shelf") or {}
        book_ids = []
        for book_id in self._collect_mp_ids(shelf):
            if book_id not in book_ids:
                book_ids.append(book_id)
        titles = dict(titles or {})
        accounts = []
        unknown = [b for b in book_ids if not titles.get(b)]
        total_unknown = len(unknown)
        if resolve and total_unknown:
            _log(f"补全 {total_unknown} 个公众号名称…")
        resolved = 0
        for book_id in book_ids:
            title = titles.get(book_id) or ""
            cover = ""
            if resolve and not title:
                try:
                    info = self.latest_cover(book_id)
                    title = info["title"]
                    cover = info["cover"]
                except (WeReadError, AuthExpired):
                    pass
                if interval:
                    time.sleep(interval)
                resolved += 1
                label = title or book_id
                _log(f"    名称解析 [{resolved}/{total_unknown}] {label}")
            accounts.append({"book_id": book_id, "title": title or book_id, "cover": cover})
        return accounts

    @classmethod
    def _parse_articles_payload(cls, payload, book_id=""):
        groups = payload.get("reviews") or []
        articles = []
        for group in groups:
            group_time = group.get("createTime") or 0
            for sub in group.get("subReviews") or []:
                review = sub.get("review") or {}
                mp_info = review.get("mpInfo") or {}
                review_id = review.get("reviewId") or sub.get("reviewId")
                if not review_id:
                    continue
                articles.append(
                    {
                        "review_id": review_id,
                        "title": mp_info.get("title") or "",
                        # 列表接口没有可用链接，originalId 拼阅读器链接实测 404，
                        # 真实微信文章链接由补录任务从正文页 og:url 提取回填
                        "url": "",
                        "cover": mp_info.get("pic_url") or "",
                        "digest": mp_info.get("content") or review.get("content") or "",
                        "publish_time": int(
                            mp_info.get("time") or review.get("createTime") or group_time or 0
                        ),
                        "mp_name": mp_info.get("mp_name") or "",
                        "mp_avatar": mp_info.get("avatar") or "",
                        "read_num": int(mp_info.get("readNum") or 0),
                        "like_num": int(mp_info.get("likeNum") or 0),
                    }
                )
        return articles, len(groups)

    def articles_page(self, book_id, offset=0):
        """默认走 Web 接口；WEREAD_USE_APP_API=1 时优先 App 接口并自动回退。

        实测：i.weread.qq.com 有独立鉴权，Web 登录态对其返回 -2012 登录超时，
        故 App 接口默认关闭。
        """
        if os.getenv("WEREAD_USE_APP_API", "0") in ("1", "true", "True"):
            try:
                return self._articles_page_app(book_id, offset)
            except (AuthExpired, WeReadError, requests.RequestException) as exc:
                _log(f"    应用接口不可用，回退到 Web 接口：{exc}")
        return self._articles_page_web(book_id, offset)

    def _articles_page_app(self, book_id, offset=0):
        payload = self._json(
            "GET",
            config.WEREAD_API_BASE + "/book/articles",
            params={
                "bookId": book_id,
                "count": 20,
                "offset": offset,
                "synckey": 0,
                "version": 2,
            },
        )
        return self._parse_articles_payload(payload, book_id)

    def _articles_page_web(self, book_id, offset=0):
        payload = self._json(
            "GET",
            config.WEREAD_WEB_BASE + "/web/mp/articles",
            params={"bookId": book_id, "offset": offset},
        )
        return self._parse_articles_payload(payload, book_id)

    def article_content(self, review_id):
        response = self._call(
            "GET",
            config.WEREAD_WEB_BASE + "/web/mp/content",
            params={"reviewId": review_id},
        )
        return extract_content(response.text)

    def article_content_with_link(self, review_id):
        response = self._call(
            "GET",
            config.WEREAD_WEB_BASE + "/web/mp/content",
            params={"reviewId": review_id},
        )
        markup = response.text
        return extract_content(markup), extract_link(markup)

    def article_link(self, review_id):
        """只读取正文页头部，提取原始公众号链接，不下载整篇正文。"""
        response = self._call(
            "GET",
            config.WEREAD_WEB_BASE + "/web/mp/content",
            params={"reviewId": review_id},
            stream=True,
        )
        buffer = b""
        try:
            for chunk in response.iter_content(8192):
                buffer += chunk
                if b"og:url" in buffer or len(buffer) > 131072:
                    break
        finally:
            response.close()
        return extract_link(buffer.decode("utf-8", "ignore"))
