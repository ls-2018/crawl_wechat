import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib.parse import quote, urlparse

import requests

try:
    # curl_cffi 能完整模拟 Chrome 的 TLS/HTTP2 指纹（JA3），
    # 是 requests 做不到的反风控关键能力；缺失时自动退回 requests
    from curl_cffi import requests as impersonate_requests
    from curl_cffi.const import CurlOpt
except ImportError:
    impersonate_requests = None
    CurlOpt = None

from . import config, errors
from .errors import AuthExpired, WeReadError, raise_for_payload

# 与 Chrome 131 UA 配套的客户端提示头（真实浏览器每个请求都会带）
SECURITY_HEADERS = {
    "sec-ch-ua": '"Chromium";v="131", "Not_A Brand";v="24"',
    "sec-ch-ua-mobile": "?0",
    "sec-ch-ua-platform": '"macOS"',
    "Sec-Fetch-Site": "same-origin",
}

# DNS 解析挂起防护：网络不稳时 macOS 的 getaddrinfo 可能冻结几十分钟
# （2026-12-13 两次实测：15 分钟 / 63 分钟），期间 curl_cffi 的 perform
# 占着 GIL，工作线程看门狗和整个进程一起卡死。对策：用可超时 kill 的
# 子进程预先解析出 IP，经 CURLOPT_RESOLVE 注入，让 libcurl 完全跳过
# getaddrinfo；后续 connect/read 都由 socket 事件驱动，TIMEOUT_MS 生效。
RESOLVE_REFRESH = 600
RESOLVE_RETRY = 60


def _lookup_ipv4(host):
    """独立子进程解析 IPv4，主进程 DNS 卡死时也不受牵连，超时即杀。"""
    script = (
        "import json,socket;"
        f"ai=socket.getaddrinfo({host!r},443,type=socket.SOCK_STREAM);"
        "print(json.dumps(sorted({a[4][0] for a in ai if ':' not in a[4][0]})))"
    )
    try:
        out = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True, text=True, timeout=5,
        )
        if out.returncode == 0 and out.stdout.strip():
            return json.loads(out.stdout)
    except Exception:
        pass
    return []


class WeReadSession:
    """微信读书 Web 登录态：扫码登录、持久化、自动续期。

    微信读书的 Web 会话只要 wr_rt 还有效，访问任意页面（如 /web/shelf）
    服务端就会通过 Set-Cookie 下发新的 wr_skey，因此无需额外的续期接口。
    """

    def __init__(self, config_dir: Path = None):
        self.config_dir = Path(config_dir or config.CONFIG_DIR)
        self.config_dir.mkdir(parents=True, exist_ok=True)
        self.session_path = self.config_dir / "session.json"
        self.qr_path = self.config_dir / "login_qr.svg"
        if impersonate_requests is not None:
            self.http = impersonate_requests.Session(impersonate="chrome")
        else:
            self.http = requests.Session()
        self.http.headers.update(
            {
                "User-Agent": config.USER_AGENT,
                "Accept": "application/json, text/plain, */*",
                "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
                "Referer": config.WEREAD_WEB_BASE + "/",
                "Sec-Fetch-Dest": "empty",
                "Sec-Fetch-Mode": "cors",
                **SECURITY_HEADERS,
            }
        )
        self.vid = ""
        self.cookies = {}
        self._resolve_updated = 0.0
        self._load()

    # ---------- 持久化 ----------
    def _load(self):
        if not self.session_path.exists():
            return
        try:
            data = json.loads(self.session_path.read_text("utf-8"))
        except (OSError, ValueError):
            return
        self.vid = str(data.get("vid") or "")
        self.cookies = dict(data.get("cookies") or {})
        self._apply_cookies()

    def _apply_cookies(self):
        self.http.cookies.clear()
        for name, value in self.cookies.items():
            if value:
                self.http.cookies.set(name, value, domain=".weread.qq.com", path="/")

    def save(self):
        payload = {"vid": self.vid, "cookies": self.cookies, "updated_at": int(time.time())}
        # 临时文件按线程命名：并发线程同时保存时互不干扰，避免 replace 竞争报 ENOENT
        tmp = self.config_dir / f"session.{threading.get_ident()}.tmp"
        try:
            self.config_dir.mkdir(parents=True, exist_ok=True)
            tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), "utf-8")
            os.chmod(tmp, 0o600)
            tmp.replace(self.session_path)
            os.chmod(self.session_path, 0o600)
        except OSError as exc:
            print(f"登录态保存失败（{exc}），本次仍可继续使用。", flush=True)

    def reload(self):
        self.cookies = {}
        self.vid = ""
        self._load()

    def set_cookies(self, cookies, vid=""):
        self.cookies = {k: v for k, v in dict(cookies).items() if v}
        if vid:
            self.vid = str(vid)
        if self.vid:
            self.cookies.setdefault("wr_vid", self.vid)
        self._apply_cookies()
        self.save()

    def _sync_cookies(self):
        """把服务端 Set-Cookie 刷新的 wr_skey/wr_rt 同步回本地。"""
        # requests 与 curl_cffi 的 CookieJar 都支持 items()（name, value 对）
        jar = {name: value for name, value in self.http.cookies.items() if value}
        changed = False
        for name, value in jar.items():
            if self.cookies.get(name) != value:
                self.cookies[name] = value
                changed = True
        if changed and self.cookies:
            self.save()

    # ---------- 请求 ----------
    # curl_cffi 的 timeout 对慢速涓流响应不生效（LOW_SPEED 只在 <1B/s 时中断），
    # 实测有 900s+ 挂起。用工作线程 + join 做墙钟硬超时兜底。
    HARD_TIMEOUT = 60

    def _ensure_resolve(self):
        """定期把 weread 域名解析结果钉进 CURLOPT_RESOLVE，绕开 getaddrinfo。"""
        if impersonate_requests is None or CurlOpt is None:
            return
        opts = getattr(self.http, "curl_options", None)
        if opts is None:
            return
        pinned = CurlOpt.RESOLVE in opts
        interval = RESOLVE_REFRESH if pinned else RESOLVE_RETRY
        now = time.time()
        if now - self._resolve_updated < interval:
            return
        self._resolve_updated = now
        host = urlparse(config.WEREAD_WEB_BASE).hostname
        ips = _lookup_ipv4(host)
        if ips:
            opts[CurlOpt.RESOLVE] = [f"{host}:443:{ip}" for ip in ips]

    def request(self, method, url, **kwargs):
        self._ensure_resolve()
        kwargs.setdefault("timeout", 30)
        box = {}

        def _run():
            try:
                box["resp"] = self.http.request(method, url, **kwargs)
            except BaseException as exc:  # noqa: BLE001 - 原样抛回主线程
                box["err"] = exc

        worker = threading.Thread(target=_run, daemon=True)
        worker.start()
        worker.join(self.HARD_TIMEOUT)
        if worker.is_alive():
            raise requests.RequestException(
                f"请求超过硬超时 {self.HARD_TIMEOUT}s：{url}")
        if "err" in box:
            raise box["err"]
        response = box["resp"]
        self._sync_cookies()
        return response

    # 服务端瞬时错误码（如网关 3s 超时），可原地重试
    TRANSIENT_CODES = errors.TRANSIENT_CODES
    TRANSIENT_RETRIES = 3

    def get_json(self, url, **kwargs):
        for attempt in range(self.TRANSIENT_RETRIES + 1):
            response = self.request("GET", url, **kwargs)
            try:
                payload = response.json()
            except ValueError:
                raise WeReadError(f"接口返回非 JSON：{url} (HTTP {response.status_code})")
            try:
                raise_for_payload(payload, where=url)
            except WeReadError as exc:
                if (exc.code in self.TRANSIENT_CODES
                        and attempt < self.TRANSIENT_RETRIES):
                    delay = 2 ** (attempt + 1)
                    print(f"[session] 接口瞬时超时 {exc.code}，{delay}s 后重试"
                          f"（{attempt + 1}/{self.TRANSIENT_RETRIES}）", flush=True)
                    time.sleep(delay)
                    continue
                raise
            return payload

    def user_info(self):
        """请求 /api/userInfo；成功时顺带刷新并保存 Cookie。"""
        try:
            response = self.request("GET", config.WEREAD_WEB_BASE + "/api/userInfo")
        except requests.RequestException:
            return None
        if response.status_code != 200:
            return None
        try:
            payload = response.json()
        except ValueError:
            return None
        try:
            raise_for_payload(payload, where="/api/userInfo")
        except AuthExpired:
            return None
        if not payload.get("userVid"):
            return None
        self.vid = str(payload["userVid"])
        self.save()
        return payload

    def verify(self):
        return self.user_info()

    def renew(self):
        """访问一次 Web 页面，让服务端重新下发 wr_skey。"""
        # 页面导航请求用浏览器的导航头（Accept/Sec-Fetch 与 XHR 不同）
        nav_headers = {
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
                      "image/avif,image/webp,image/apng,*/*;q=0.8,"
                      "application/signed-exchange;v=b3;q=0.7",
            "Sec-Fetch-Dest": "document",
            "Sec-Fetch-Mode": "navigate",
            "Sec-Fetch-User": "?1",
            "Upgrade-Insecure-Requests": "1",
        }
        try:
            self.request("GET", config.WEREAD_WEB_BASE + "/web/shelf",
                         headers=nav_headers)
        except requests.RequestException:
            return None
        return self.user_info()

    # ---------- 扫码登录 ----------
    def login(self, timeout=240):
        uid_resp = self.get_json(config.WEREAD_WEB_BASE + "/api/auth/getLoginUid")
        uid = str(uid_resp.get("uid") or (uid_resp.get("data") or {}).get("uid") or "")
        if not uid:
            raise WeReadError(f"获取登录 UID 失败：{uid_resp}")
        confirm_url = f"{config.WEREAD_WEB_BASE}/web/confirm?uid={uid}"
        try:
            return self._login_with_window(uid, confirm_url, timeout)
        except ImportError:
            pass

        # Tkinter 不可用时退回浏览器展示二维码。
        self._render_qr(confirm_url)
        cookies = self._wait_for_login(uid, timeout)
        print(f"登录态已保存：{self.session_path}", flush=True)
        return cookies

    def _login_with_window(self, uid, confirm_url, timeout):
        from .qr_window import QRWindow

        try:
            window = QRWindow(confirm_url)
        except Exception as exc:
            raise ImportError(f"无法创建登录窗口：{exc}")

        cancel = threading.Event()
        scanned = threading.Event()
        result = {}

        def worker():
            try:
                result["cookies"] = self._wait_for_login(
                    uid, timeout, cancel=cancel, scanned=scanned
                )
            except Exception as exc:
                result["error"] = exc

        thread = threading.Thread(target=worker, daemon=True)
        thread.start()
        deadline = time.time() + timeout + 5
        showed_scanned = False
        while thread.is_alive() and not window.cancelled and time.time() < deadline:
            window.pump()
            if scanned.is_set() and not showed_scanned:
                window.set_status("已扫码，正在完成登录…")
                showed_scanned = True
            time.sleep(0.05)
        if window.cancelled:
            cancel.set()
            window.close()
            raise WeReadError("已取消登录")
        window.close()
        thread.join(timeout=2)
        if "error" in result:
            raise result["error"]
        if "cookies" in result:
            print(f"扫码成功：vid={self.vid}", flush=True)
            print(f"登录态已保存：{self.session_path}", flush=True)
            return result["cookies"]
        raise WeReadError(f"扫码登录超时（{timeout}s）")

    def _wait_for_login(self, uid, timeout, cancel=None, scanned=None):
        deadline = time.time() + timeout
        while time.time() < deadline:
            if cancel is not None and cancel.is_set():
                raise WeReadError("已取消登录")
            try:
                response = self.http.get(
                    config.WEREAD_WEB_BASE + "/api/auth/getLoginInfo",
                    params={"uid": uid, "otp": ""},
                    timeout=(10, 65),
                )
            except requests.RequestException as exc:
                raise WeReadError(f"轮询扫码状态失败：{exc}")
            if response.status_code != 200:
                time.sleep(2)
                continue
            try:
                payload = response.json()
            except ValueError:
                time.sleep(2)
                continue
            inner = payload.get("data") or {}
            succeed = payload.get("succeed") or inner.get("succeed")
            if not succeed:
                logic = payload.get("logicCode") or inner.get("logicCode")
                if logic == "NEED_OTP":
                    raise WeReadError("扫码登录需要验证码，请稍后重试")
                continue
            vid = str(
                payload.get("webLoginVid")
                or payload.get("vid")
                or payload.get("userVid")
                or inner.get("webLoginVid")
                or inner.get("vid")
                or inner.get("userVid")
                or ""
            )
            if cancel is not None and cancel.is_set():
                raise WeReadError("已取消登录")
            # curl_cffi 的 cookies 直接迭代得到的是名字字符串而非 Cookie 对象，
            # 统一用 items() 取 (name, value) 对，requests/curl_cffi 都兼容
            cookies = dict(self.http.cookies.items())
            if vid:
                cookies.setdefault("wr_vid", vid)
            self.set_cookies(cookies, vid=vid)
            if scanned is not None:
                scanned.set()
            if self.user_info() is not None:
                return self.cookies
            raise WeReadError("扫码成功但登录态校验失败，请重试 login")
        raise WeReadError(f"扫码登录超时（{timeout}s）")

    def _render_qr(self, content):
        print(f"请用微信扫描二维码登录微信读书：{content}", flush=True)
        try:
            import qrcode
            import qrcode.image.svg

            image = qrcode.make(content, image_factory=qrcode.image.svg.SvgPathImage)
            image.save(str(self.qr_path))
            print(f"二维码已保存：{self.qr_path}", flush=True)
            subprocess.Popen(["open", str(self.qr_path)])
        except Exception as exc:
            print(f"无法生成二维码图片（{exc}），请手动打开上面的链接。", flush=True)

    # ---------- 对外入口 ----------
    def ensure(self, interactive=False):
        """返回可用的 Cookie；必要时自动续期，interactive=True 时允许扫码。"""
        if self.cookies and self.verify() is not None:
            return self.cookies
        if self.cookies:
            print("登录态已失效，尝试自动续期…", flush=True)
            if self.renew() is not None:
                print("续期成功", flush=True)
                return self.cookies
        if not interactive:
            raise AuthExpired("尚未登录或登录态已过期，请先执行：python3 -m weread_crawler login")
        print("未找到有效登录态，开始扫码登录…", flush=True)
        return self.login()
