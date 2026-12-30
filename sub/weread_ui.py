# -*- coding: utf-8 -*-
"""微信读书客户端自动导航：触发风控后自动点到会弹出人机校验的位置。

基于 macOS Accessibility API 实现，不依赖固定坐标：
  连点「返回按钮」回根 -> 确认「书架」标签 -> 搜索框粘贴当前中断的公众号名 ->
  回车 -> 点「公众号」分类 -> 点结果条目 -> 客户端自动弹出人机校验

搜索直达可以绕开书架「公众号」分组卡片（卡片不存在时也能用）。
无公众号名或 AX 失败时退回原坐标点击流程兜底。

注意：模拟点击需要给运行程序（终端/IDE）授予
「系统设置 -> 隐私与安全性 -> 辅助功能」权限。
"""
import os
import random
import re
import subprocess
import sys
import tempfile
import threading
import time

from AppKit import NSWorkspace
from ApplicationServices import (
    AXIsProcessTrusted,
    AXUIElementCopyActionNames,
    AXUIElementCopyAttributeValue,
    AXUIElementCreateApplication,
    AXUIElementPerformAction,
    AXUIElementSetAttributeValue,
    AXValueGetValue,
    kAXValueCGPointType,
    kAXValueCGSizeType,
)
from Quartz import (
    CGEventCreate,
    CGEventCreateKeyboardEvent,
    CGEventCreateMouseEvent,
    CGEventGetLocation,
    CGEventPost,
    CGEventPostToPid,
    CGEventSetFlags,
    CGWindowListCopyWindowInfo,
    kCGEventFlagMaskCommand,
    kCGEventLeftMouseDown,
    kCGEventLeftMouseUp,
    kCGEventMouseMoved,
    kCGHIDEventTap,
    kCGMouseButtonLeft,
    kCGNullWindowID,
    kCGWindowBounds,
    kCGWindowLayer,
    kCGWindowListOptionOnScreenOnly,
    kCGWindowNumber,
    kCGWindowOwnerName,
    kCGWindowOwnerPID,
)

# 后台模式：所有 UI 操作走 AXPress / 定向事件投递，
# 不移动真实鼠标、不激活窗口，用户可继续用电脑做别的事。
# 个别元素 AXPress 无效时设 WEREAD_UI_BACKGROUND=0 退回鼠标模式。
BACKGROUND_UI = os.getenv("WEREAD_UI_BACKGROUND", "1").strip().lower() not in {
    "0", "false", "off"
}

# AXIsProcessTrusted 结果缓存（None=未探测过）
_AX_TRUSTED = None

WEREAD_APP_NAMES = ("微信读书", "WeRead")

# macOS 键盘虚拟键码
KEY_V = 9        # Cmd+V 粘贴
KEY_RETURN = 36  # 回车

WINDOW_WAIT_TIMEOUT = 25.0
CAPTCHA_WAIT = 6.0
# 校验弹窗里相邻两次选图之间、选完图到点「确定」之间的停顿（秒），
# 留出能看清选中状态的时间
TILE_DELAY = float(os.getenv("WEREAD_CAPTCHA_TILE_DELAY", "2.0"))
CONFIRM_DELAY = float(os.getenv("WEREAD_CAPTCHA_CONFIRM_DELAY", "3.0"))
# AX 树就绪短等待：AX 在爬虫子进程内实测不可用（-25204），长等待无意义，
# 只给冷启动界面 10s 稳定窗口，超时走视觉定位导航
AX_READY_WAIT = 10

# 客户端重启进行中：重启期间窗口消失/截图失败属预期，其他线程（求解器
# 探测等）不再打印告警，避免误导性的“缺少权限”日志
_RESTARTING = threading.Event()

# 校验弹窗「确定」按钮 / 弹窗标题栏的蓝色（实测 RGB）
CONFIRM_BLUE = (52, 120, 246)
CONFIRM_BLUE_TOL = 30

# 坐标兜底（仅 AX 不可用时）：窗口宽高比例，基于 1030x1542 截图实测
FALLBACK_CLICK_STEPS = [
    ("书架「公众号」分组卡片", 0.124, 0.293, 2.0),
    ("公众号列表第一个", 0.127, 0.28, 2.5),
    ("文章页左下角☰按钮", 0.13, 0.97, 1.0),
]


def auto_navigate_enabled():
    return os.getenv("WEREAD_AUTO_NAVIGATE", "1").strip().lower() in {
        "1", "true", "yes", "on"
    }


def _notify(text):
    try:
        from sub import notifications

        notifications.notify(title="微信读书自动导航", message=text)
    except Exception:
        pass


def _weread_window_pid():
    """从 CG 窗口列表取微信读书主窗口 pid（包含最小化窗口）。"""
    wins = CGWindowListCopyWindowInfo(0, kCGNullWindowID)
    for info in wins or []:
        if info.get(kCGWindowOwnerName, "") not in WEREAD_APP_NAMES:
            continue
        if info.get(kCGWindowLayer) != 0:
            continue
        bounds = info.get(kCGWindowBounds)
        if not bounds:
            continue
        _, _, width, height = _rect_values(bounds)
        if width > 200 and height > 300:
            return info.get(kCGWindowOwnerPID)
    return None


def _find_running_app():
    # 首选：可见窗口的 owner pid（kill 后 NSWorkspace 残留的已终止
    # 条目按名字匹配会拿到死 pid，导致 AX 全部报 InvalidUIElement）
    pid = _weread_window_pid()
    if pid:
        for a in NSWorkspace.sharedWorkspace().runningApplications():
            if a.processIdentifier() == pid:
                return a
    for a in NSWorkspace.sharedWorkspace().runningApplications():
        try:
            if a.isTerminated():
                continue
        except Exception:
            pass
        if a.localizedName() in WEREAD_APP_NAMES:
            return a
    return None


# ---------------- AX 基础操作 ----------------

def _attr(el, name):
    err, val = AXUIElementCopyAttributeValue(el, name, None)
    return None if err != 0 else val


def _actions(el):
    err, val = AXUIElementCopyActionNames(el, None)
    return list(val or []) if err == 0 else []


def _press(el):
    if "AXPress" in _actions(el):
        return AXUIElementPerformAction(el, "AXPress")
    return -1


class AxClient:
    """微信读书应用的 AX 元素访问封装。"""

    def __init__(self, app):
        self.app = app
        self.ax = AXUIElementCreateApplication(app.processIdentifier())

    def window(self):
        wins = _attr(self.ax, "AXWindows") or []
        # 与 CG 主窗口选择一致，跳过 500×500 等辅助窗口
        best, best_area = None, 0
        for win in wins:
            frame = _frame(win)
            if not frame:
                continue
            _, _, width, height = frame
            if width < 600 or height < 500:
                continue
            area = width * height
            if area > best_area:
                best, best_area = win, area
        return best or (wins[0] if wins else None)

    def tree(self):
        """把窗口内所有元素拍平成列表（每次导航后重新调用，引用不会过期）。"""
        win = self.window()
        out = []

        def _walk(el, depth=0):
            if depth > 12 or len(out) > 600:
                return
            out.append(el)
            for k in (_attr(el, "AXChildren") or []):
                _walk(k, depth + 1)

        if win is not None:
            _walk(win)
        return out

    def find(self, desc, exact=True):
        """按 AXDescription 找元素。"""
        res = []
        for el in self.tree():
            d = _attr(el, "AXDescription") or ""
            if (d == desc) if exact else (desc in d):
                res.append(el)
        return res

    def textfields(self):
        return [el for el in self.tree()
                if (_attr(el, "AXRole") or "") == "AXTextField"]

    def activate(self, el):
        """点击元素。

        后台模式：直接 AXPress（实测有效且完全后台，不抢鼠标不抢焦点）。
        普通模式：优先读元素 frame 对真实中心发鼠标点击（部分 Catalyst
        自定义元素 AXPress 是空操作），frame 不可用时退回 AXPress。
        """
        if BACKGROUND_UI:
            return _press(el) == 0
        f = _frame(el)
        if f is None:
            return _press(el) == 0
        x, y, w, h = f
        cx, cy = x + w / 2, y + h / 2
        win = self.window()
        wf = _frame(win) if win is not None else None
        if wf is not None:
            wx, wy, ww, wh = wf
            if not (wx <= cx <= wx + ww and wy <= cy <= wy + wh):
                return False
        _post_click(cx, cy)
        return True

    def press_at(self, x, y):
        """后台按压指定屏幕坐标处的元素：找包含该点的最小元素并 AXPress。

        用于候选图等「截图算出坐标、AX 树里没有稳定描述」的元素。
        找不到包含点位的元素返回 False（调用方退回鼠标点击）。
        """
        best, best_area = None, None
        stack = [self.window()]
        while stack:
            el = stack.pop()
            if el is None:
                continue
            f = _frame(el)
            if f:
                fx, fy, fw, fh = f
                if fw > 0 and fh > 0 and fx <= x <= fx + fw and fy <= y <= fy + fh:
                    area = fw * fh
                    if best is None or area < best_area:
                        best, best_area = el, area
            stack.extend(_attr(el, "AXChildren") or [])
        if best is None:
            return False
        return _press(best) == 0

    def press_first(self, desc, exact=True, wait=0.0):
        els = self.find(desc, exact=exact)
        if not els:
            return False
        ok = self.activate(els[0])
        print(f"[weread-ui] 点击：{desc}{'' if ok else '（失败）'}", flush=True)
        if wait:
            time.sleep(wait)
        return ok

    def has_captcha(self):
        return any("Captcha" in (_attr(el, "AXDescription") or "")
                   for el in self.tree())


# ---------------- 键盘 / 坐标兜底 ----------------

def _frame(el):
    """读取元素的屏幕位置与尺寸（全局坐标，单位 pt）。"""
    err, pos = AXUIElementCopyAttributeValue(el, "AXPosition", None)
    err2, size = AXUIElementCopyAttributeValue(el, "AXSize", None)
    if err or err2:
        return None
    ok1, pt = AXValueGetValue(pos, kAXValueCGPointType, None)
    ok2, sz = AXValueGetValue(size, kAXValueCGSizeType, None)
    if not (ok1 and ok2):
        return None
    return pt.x, pt.y, sz.width, sz.height

def _post_key(keycode, flags=0):
    down = CGEventCreateKeyboardEvent(None, keycode, True)
    CGEventSetFlags(down, flags)
    CGEventPost(kCGHIDEventTap, down)
    time.sleep(0.05)
    up = CGEventCreateKeyboardEvent(None, keycode, False)
    CGEventSetFlags(up, flags)
    CGEventPost(kCGHIDEventTap, up)


def _paste_text(text):
    """中文无法逐键模拟，走剪贴板 Cmd+V 粘贴。"""
    subprocess.run(["pbcopy"], input=text.encode("utf-8"), check=False)
    time.sleep(0.3)
    _post_key(KEY_V, kCGEventFlagMaskCommand)


def _type_text(text):
    """CGEvent unicode 字符串直接打字，不依赖剪贴板。

    剪贴板方案（pbcopy + Cmd+V）存在竞态：写入到按下 Cmd+V 有约 2s
    窗口，期间用户自己的复制操作会覆盖剪贴板，曾把「Google Chrome」
    粘进搜索框。逐字符投递 unicode 键盘事件则完全无副作用。
    """
    import Quartz as Q
    for ch in text:
        for down in (True, False):
            ev = Q.CGEventCreateKeyboardEvent(None, 0, down)
            Q.CGEventKeyboardSetUnicodeString(ev, 1, ch)
            Q.CGEventPost(kCGHIDEventTap, ev)
            time.sleep(0.02)
        time.sleep(0.05)


def _weread_pid():
    app = _find_running_app()
    return app.processIdentifier() if app else None


def _post_key_pid(keycode, flags=0):
    """把键盘事件直接投递给微信读书进程（后台，不影响前台应用）。"""
    pid = _weread_pid()
    if pid is None:
        return False
    down = CGEventCreateKeyboardEvent(None, keycode, True)
    CGEventSetFlags(down, flags)
    CGEventPostToPid(pid, down)
    time.sleep(0.05)
    up = CGEventCreateKeyboardEvent(None, keycode, False)
    CGEventSetFlags(up, flags)
    CGEventPostToPid(pid, up)
    return True


def _fill_search_text(client, text):
    """后台模式搜索：直接写文本框 AXValue，回车事件投递给微信读书进程。"""
    tfs = client.textfields()
    if not tfs:
        return False
    err = AXUIElementSetAttributeValue(tfs[0], "AXValue", text)
    if err != 0:
        return False
    print(f"[weread-ui] 已后台填充搜索词：{text}", flush=True)
    time.sleep(1.0)
    return _post_key_pid(KEY_RETURN)


def _rect_values(bounds):
    """兼容 CGRect 与 NSDictionary 两种窗口边界结构。"""
    try:
        return bounds.origin.x, bounds.origin.y, bounds.size.width, bounds.size.height
    except AttributeError:
        return bounds["X"], bounds["Y"], bounds["Width"], bounds["Height"]


def _main_window_info(onscreen_only=False):
    """返回面积最大的微信读书主窗口信息。

    Catalyst 可能同时创建多个 layer=0 的辅助窗口（实测有 500×500
    隐藏窗和 1728×33 顶部窗），不能取第一个，否则截图/坐标都会错。
    """
    option = kCGWindowListOptionOnScreenOnly if onscreen_only else 0
    windows = CGWindowListCopyWindowInfo(option, kCGNullWindowID)
    best = None
    best_area = 0
    for info in windows or []:
        if info.get(kCGWindowOwnerName, "") not in WEREAD_APP_NAMES:
            continue
        if info.get(kCGWindowLayer) != 0:
            continue
        bounds = info.get(kCGWindowBounds)
        if not bounds:
            continue
        _, _, width, height = _rect_values(bounds)
        if width < 600 or height < 500:
            continue
        area = width * height
        if area > best_area:
            best_area = area
            best = info
    return best


def _find_weread_window():
    # 包含最小化/其他 Space 的窗口；bounds 仍可用于 AX 坐标换算。
    info = _main_window_info(onscreen_only=False)
    return info.get(kCGWindowBounds) if info else None


def _find_weread_window_number(onscreen_only=False):
    """返回主窗口 CGWindowNumber；默认包含最小化/其他 Space 窗口。"""
    info = _main_window_info(onscreen_only=onscreen_only)
    return info.get(kCGWindowNumber) if info else None


def _ensure_weread_window():
    """后台恢复最小化窗口；不激活应用、不抢占前台焦点。"""
    res = _ax_call("ensure_window", timeout=15.0)
    if res and res.get("ok"):
        if res.get("restored"):
            print("[weread-ui] 检测到窗口已最小化，已在后台恢复"
                  "（未激活/未抢焦点）", flush=True)
        return True
    # 进程已退出，或窗口被关闭（AXWindows 为空）：open -g 后台启动/重开
    if res and res.get("error") in (
        "weread process not found", "no AX window"
    ):
        subprocess.run(["open", "-g", "-a", WEREAD_APP_NAMES[0]],
                       check=False, stdout=subprocess.DEVNULL,
                       stderr=subprocess.DEVNULL, timeout=10)
        time.sleep(5.0)
        res = _ax_call("ensure_window", timeout=15.0)
        return bool(res and res.get("ok"))
    if not _RESTARTING.is_set():
        print(f"[weread-ui] 后台恢复窗口失败："
              f"{(res or {}).get('error', '辅助进程无响应')}", flush=True)
    return False


_SCREEN_AUTH_DISABLED_UNTIL = 0.0
_SCREEN_WARNED = False


def _resolve_screencapture():
    """launchd 重启后进程 PATH 常缺 /usr/sbin，裸 'screencapture' 会抛
    FileNotFoundError（Errno 2），导致 -2014 恢复流程截图失败、反复卡住。
    解析为绝对路径，兜底 which。"""
    for cand in ("/usr/sbin/screencapture", "/usr/bin/screencapture"):
        if os.path.exists(cand):
            return cand
    import shutil
    return shutil.which("screencapture") or "screencapture"


_SCREENCAPTURE_BIN = _resolve_screencapture()


def screen_capture_authorized(force=False):
    """屏幕录制权限检测；未授权时进入 60 秒冷却，避免反复拉起系统弹窗。

    CGPreflightScreenCaptureAccess 只检测、不请求。绝不在每次截图失败后
    调用 CGRequestScreenCaptureAccess / screencapture：ad-hoc 重打包后
    TCC 身份变化，重复失败会让系统授权框每隔几秒弹一次。
    """
    global _SCREEN_AUTH_DISABLED_UNTIL, _SCREEN_WARNED
    now = time.monotonic()
    if not force and now < _SCREEN_AUTH_DISABLED_UNTIL:
        return False
    try:
        from Quartz import CGPreflightScreenCaptureAccess
        allowed = bool(CGPreflightScreenCaptureAccess())
    except Exception:
        # 非 macOS / Quartz 不可用时不改变原有截图行为
        return True
    if not allowed:
        _SCREEN_AUTH_DISABLED_UNTIL = now + 60.0
        if not _SCREEN_WARNED:
            _SCREEN_WARNED = True
            print("[weread-ui] 未获得屏幕录制权限：跳过截图识别，"
                  "不会反复弹出授权请求；如需验证码识图，"
                  "请在 系统设置→隐私与安全性→屏幕录制 中授权后重启 app",
                  flush=True)
    else:
        _SCREEN_AUTH_DISABLED_UNTIL = 0.0
    return allowed


def screenshot_weread(path=None):
    """按主窗口 ID 直接截图，保存为 PNG，返回文件路径；失败返回 None。

    实测窗口被最小化或位于其他 Space 时，screencapture -l<windowID>
    仍能取得完整窗口内容，因此默认不取消最小化、不切换桌面、不激活
    应用。只有窗口列表里完全没有主窗口（被关闭/进程退出）时才后台
    重开。需要屏幕录制权限。
    """
    if not screen_capture_authorized():
        return None
    window_id = _find_weread_window_number()
    if window_id is None:
        # 可能是窗口被关闭或进程退出；open -g 后台重开，不抢焦点。
        if _ensure_weread_window():
            time.sleep(0.8)
            window_id = _find_weread_window_number()
    if window_id is None:
        # 客户端重启中窗口本来就会消失，这是预期现象，不刷屏
        if not _RESTARTING.is_set():
            print("[weread-ui] 未找到微信读书主窗口，无法截图", flush=True)
        return None
    if path is None:
        path = os.path.abspath(f"weread_{time.strftime('%Y%m%d_%H%M%S')}.png")
    try:
        if os.path.exists(path):
            os.remove(path)
    except OSError:
        pass
    ret = subprocess.run(
        [_SCREENCAPTURE_BIN, "-x", "-o", f"-l{window_id}", path],
        check=False,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
        timeout=30,
    )
    # screencapture 偶尔返回 0 但文件尚未落盘，等待最多 1.5s
    for _ in range(10):
        if os.path.exists(path) and os.path.getsize(path) > 10000:
            break
        time.sleep(0.15)
    if (ret.returncode != 0 or not os.path.exists(path)
            or os.path.getsize(path) <= 10000):
        if not _RESTARTING.is_set():
            print("[weread-ui] 窗口直接截图失败"
                  "（可能缺少屏幕录制权限或窗口正在重建）", flush=True)
        try:
            os.remove(path)
        except OSError:
            pass
        return None
    return path


def _is_dialog_blue(r, g, b):
    """弹窗蓝色的通用判定：不依赖精确色值（不同版本弹窗蓝色会变，
    实测出现过 (52,120,246) 与 (10,96,254) 两种）。"""
    return b > 170 and (b - r) > 80 and (b - g) > 40


def _blue_bands(img):
    """找出截图中蓝色实心横带（弹窗标题栏、「确定」按钮等）。

    返回 [(y0, y1, x0, x1), ...]，按出现顺序排列。
    """
    w, h = img.size
    px = img.load()

    rows = [None] * h
    for y in range(h):
        lo, hi, cnt = None, None, 0
        for x in range(w):
            r, g, b = px[x, y]
            if _is_dialog_blue(r, g, b):
                cnt += 1
                if lo is None:
                    lo = x
                hi = x
        if cnt >= 10:
            rows[y] = (lo, hi)

    bands = []
    cur = None
    for y in range(h):
        if rows[y] is not None:
            if cur is None:
                cur = [y, y, rows[y][0], rows[y][1]]
            else:
                cur[1] = y
                cur[2] = min(cur[2], rows[y][0])
                cur[3] = max(cur[3], rows[y][1])
        elif cur is not None and y - cur[1] > 5:
            bands.append(tuple(cur))
            cur = None
    if cur is not None:
        bands.append(tuple(cur))
    return bands


def _find_dialog_bands(img):
    """从蓝色带中识别校验弹窗的候选标题栏与确定按钮（仅几何候选）。

    返回 (header, confirm)，单位为图片像素；没有候选时返回 (None, None)。
    注意：蓝色配图/封面也可能满足这些几何条件，因此这里的结果不能直接
    用于点击；真正的弹窗判定必须再经过 _verify_captcha_text 的 OCR 校验。
    header = 最宽的蓝色带；confirm = 标题栏下方、窄小、水平内嵌于标题栏的蓝色带。
    """
    w, _ = img.size
    bands = _blue_bands(img)
    if not bands:
        return None, None

    # 弹窗色带是实心蓝：色带矩形内蓝色像素占比过半才算数。
    # 书籍封面等零散蓝色像素会被 _blue_bands 的行内 lo..hi 合并成
    # 跨度很宽的假带，再叠加下方另一封面的蓝条就会凑出假弹窗
    # （曾导致无弹窗页面被误判，求解器空转 4 轮转人工）
    px = img.load()

    def _solid(band):
        y0, y1, x0, x1 = band
        total = max(1, (y1 - y0 + 1) * (x1 - x0 + 1))
        cnt = 0
        for y in range(y0, y1 + 1):
            for x in range(x0, x1 + 1):
                if _is_dialog_blue(*px[x, y]):
                    cnt += 1
        return cnt / total >= 0.5

    bands = [b for b in bands if _solid(b)]
    if not bands:
        return None, None
    header = max(bands, key=lambda b: b[3] - b[2])
    if header[3] - header[2] < w * 0.15:
        return None, None
    confirm = None
    for b in reversed(bands):
        if (b[0] > header[1]
                and 15 <= b[1] - b[0] <= 100
                and b[2] >= header[2] - 10 and b[3] <= header[3] + 10
                and (b[3] - b[2]) <= (header[3] - header[2]) * 0.5):
            confirm = b
            break
    return header, confirm


def _ocr_inprocess(image_path):
    """进程内 Vision OCR（开发态用；打包态主二进制重签后会被 ANE 拒绝）。"""
    global _VISION_REQUEST_CLASS, _VISION_HANDLER_CLASS
    if _VISION_REQUEST_CLASS is None:
        import objc

        objc.loadBundle(
            "Vision", globals(),
            bundle_path="/System/Library/Frameworks/Vision.framework",
        )
        _VISION_REQUEST_CLASS = objc.lookUpClass("VNRecognizeTextRequest")
        _VISION_HANDLER_CLASS = objc.lookUpClass("VNImageRequestHandler")
    from Foundation import NSURL
    from PIL import Image

    with Image.open(image_path) as im:
        width, height = im.size
    request = _VISION_REQUEST_CLASS.alloc().init()
    request.setRecognitionLanguages_(["zh-Hans", "en-US"])
    request.setRecognitionLevel_(0)  # accurate
    request.setUsesLanguageCorrection_(False)
    url = NSURL.fileURLWithPath_(image_path)
    handler = _VISION_HANDLER_CLASS.alloc().initWithURL_options_(url, None)
    handler.performRequests_error_([request], None)
    boxes = []
    for obs in request.results() or []:
        candidates = obs.topCandidates_(1)
        if not candidates:
            continue
        text = str(candidates[0].string())
        bb = obs.boundingBox()
        x0 = bb.origin.x * width
        x1 = (bb.origin.x + bb.size.width) * width
        y0 = (1.0 - bb.origin.y - bb.size.height) * height
        y1 = (1.0 - bb.origin.y) * height
        boxes.append((text, x0, y0, x1, y1))
    return boxes


def _ocr_subprocess(image_path):
    """打包态：用原始 runtime/bin/python3.12（adhoc linker 签名，Vision 可用）
    子进程识别。主程序二进制经证书重签后进程内 Vision 的 performRequests
    恒返回 False，故 OCR 与主二进制签名解耦，交给保留原始签名的 runtime 原件。
    """
    import sys
    import json
    import subprocess

    helper = os.path.join(os.path.dirname(os.path.abspath(__file__)),
                          "ocr_helper.py")
    exe = os.path.realpath(sys.executable)
    contents = os.path.dirname(os.path.dirname(exe))  # MacOS/x -> Contents
    rt_py = os.path.join(contents, "Resources", "runtime", "bin", "python3.12")
    py = rt_py if os.path.exists(rt_py) else sys.executable
    proc = subprocess.run(
        [py, "-B", helper, image_path],
        capture_output=True, text=True, timeout=60,
    )
    if proc.returncode != 0:
        raise RuntimeError((proc.stderr or "").strip()[:200]
                           or f"ocr_helper exit {proc.returncode}")
    data = json.loads(proc.stdout or "[]")
    return [(str(t), float(a), float(b), float(c), float(d))
            for t, a, b, c, d in data]


def _ocr_text_boxes(image_path):
    """用 macOS Vision 识别截图文字，返回 [(text, x0,y0,x1,y1), ...]。

    坐标统一为图片像素、左上角原点。Vision 不可用时返回 []，
    调用方必须按「无法确认弹窗」处理，不能退回纯蓝色几何点击。
    """
    global _OCR_WARNED
    try:
        st = os.stat(image_path)
        key = (os.path.abspath(image_path), st.st_mtime_ns, st.st_size)
        cached = _OCR_CACHE.get(key)
        if cached is not None:
            return cached
        try:
            from weread_crawler.config import PACKAGED
        except Exception:
            PACKAGED = False
        boxes = _ocr_subprocess(image_path) if PACKAGED \
            else _ocr_inprocess(image_path)
        if len(_OCR_CACHE) > 6:
            _OCR_CACHE.clear()
        _OCR_CACHE[key] = boxes
        return boxes
    except Exception as exc:
        if not _OCR_WARNED:
            _OCR_WARNED = True
            print(f"[weread-ui] OCR 不可用，暂停按几何猜测弹窗：{exc}",
                  flush=True)
        return []


_VISION_REQUEST_CLASS = None
_VISION_HANDLER_CLASS = None
_OCR_WARNED = False
_OCR_CACHE = {}
_AX_CAPTCHA_CACHE = {"at": 0.0, "value": False}

# 弹窗标题/说明里的特征词。不要用「安全」这类文章正文也常出现的泛词。
_CAPTCHA_PROMPT_WORDS = (
    "验证", "驗證", "请选择", "請選擇", "选择最符合", "選擇最符合",
    "选择所有", "選擇所有", "符合描述",
    "请点击", "請點擊", "拖动", "拖動", "滑块", "滑塊",
    "人机", "人機", "captcha",
)
_CONFIRM_WORDS = ("确定", "確定", "确认", "確認")


def _compact_text(text):
    return re.sub(r"\s+", "", text or "").lower()


def _is_captcha_prompt(text):
    """标题文字必须像验证码说明，不能只因正文长句含「可验证」就命中。"""
    t = _compact_text(text)
    if not t or len(t) > 30:
        return False
    if any(k in t for k in (
        "选择最符合", "選擇最符合", "选择所有", "選擇所有", "符合描述",
        "请选择", "請選擇", "请点击", "請點擊",
        "拖动", "拖動", "滑块", "滑塊", "人机验证", "人機驗證",
        "安全验证", "安全驗證", "完成验证", "完成驗證", "进行验证", "進行驗證",
        "验证码", "驗證碼", "captcha",
    )):
        return True
    return t in ("验证", "驗證", "请验证", "請驗證")


def _region_has_text(boxes, region, words=None, max_len=None, predicate=None):
    """判断 region（像素矩形）内是否出现满足条件的 OCR 文本。"""
    rx0, ry0, rx1, ry1 = region
    for text, x0, y0, x1, y1 in boxes:
        cx, cy = (x0 + x1) / 2, (y0 + y1) / 2
        if not (rx0 <= cx <= rx1 and ry0 <= cy <= ry1):
            continue
        compact = _compact_text(text)
        if max_len and len(compact) > max_len:
            continue
        if predicate is not None:
            if predicate(text):
                return text
        elif words and any(word in compact for word in words):
            return text
    return None


def _ax_has_captcha_cached():
    """AX 中是否存在 Captcha 容器；3s 缓存避免每轮多次启动辅助进程。"""
    now = time.time()
    if now - _AX_CAPTCHA_CACHE["at"] < 3.0:
        return _AX_CAPTCHA_CACHE["value"]
    value = False
    try:
        res = _ax_call("find_text", "Captcha", "1", "")
        value = bool(res and res.get("ok"))
    except Exception:
        value = False
    _AX_CAPTCHA_CACHE.update(at=now, value=value)
    return value


def _captcha_text_evidence(image_path, header, confirm):
    """校验蓝色色带区域内的文字，返回 (prompt_ok, confirm_ok)。

    prompt：标题栏及其下方说明区出现「验证/请选择/拖动」等字样；
    confirm：候选按钮色带内读到「确定/确认」。
    任一无法确认时都不允许选图或点击，杜绝把文章蓝色配图当弹窗。
    """
    if header is None:
        return False, False
    boxes = _ocr_text_boxes(image_path)
    y0, y1, x0, x1 = header
    dw = max(1.0, x1 - x0)
    # 标题文字不一定落在蓝色标题条内（实测白色说明行在其下方），
    # 因此覆盖整个弹窗上部：标题条到第一张候选图之前。
    prompt_region = (
        x0 - dw * 0.10,
        max(0, y0 - 18),
        x1 + dw * 0.10,
        y1 + dw * 0.95,
    )
    prompt_text = _region_has_text(
        boxes, prompt_region, predicate=_is_captcha_prompt
    )
    prompt_ok = bool(prompt_text)
    if not prompt_ok and _ax_has_captcha_cached():
        prompt_ok = True
        prompt_text = "AX Captcha"
    confirm_text = None
    confirm_ok = False
    if confirm is not None:
        cy0, cy1, cx0, cx1 = confirm
        bw, bh = max(1.0, cx1 - cx0), max(1.0, cy1 - cy0)
        confirm_region = (
            cx0 - bw * 0.12,
            cy0 - max(10, bh * 0.35),
            cx1 + bw * 0.12,
            cy1 + max(10, bh * 0.35),
        )
        confirm_text = _region_has_text(
            boxes, confirm_region, _CONFIRM_WORDS, max_len=10
        )
        confirm_ok = bool(confirm_text)
    if prompt_ok and not confirm_ok and _ax_has_captcha_cached():
        # OCR 偶发漏读按钮时，AX 的 Captcha 容器可作为第二证据
        confirm_ok = True
        confirm_text = "AX Captcha"
    if prompt_ok or confirm_ok:
        print(f"[weread-ui] 弹窗文字校验：标题={prompt_text!r} "
              f"按钮={confirm_text!r}", flush=True)
    return prompt_ok, confirm_ok


def captcha_dialog_title(image_path):
    """读取弹窗标题/说明区的 OCR 文字（拼接），供判定单选/多选。

    读不到返回 ""。
    """
    from PIL import Image

    try:
        with Image.open(image_path) as im:
            img = im.convert("RGB")
        header, _ = _find_dialog_bands(img)
    except Exception:
        return ""
    if header is None:
        return ""
    y0, y1, x0, x1 = header
    dw = max(1.0, x1 - x0)
    region = (x0 - dw * 0.10, max(0, y0 - 18), x1 + dw * 0.10,
              y1 + dw * 0.95)
    texts = []
    for text, tx0, ty0, tx1, ty1 in _ocr_text_boxes(image_path):
        cx, cy = (tx0 + tx1) / 2, (ty0 + ty1) / 2
        if (region[0] <= cx <= region[2] and region[1] <= cy <= region[3]):
            texts.append(text)
    return " ".join(texts)


def captcha_dialog_present(image_path):
    """确定性判断当前截图是否为真实验证码弹窗（几何 + OCR/AX）。"""
    from PIL import Image

    try:
        with Image.open(image_path) as im:
            img = im.convert("RGB")
        header, confirm = _find_dialog_bands(img)
        if header is None:
            return False
        prompt_ok, confirm_ok = _captcha_text_evidence(
            image_path, header, confirm
        )
        # 标题 + 按钮双重证据，避免正文里的「验证」长句或蓝色配图误触发
        return prompt_ok and confirm_ok
    except Exception:
        return False


def find_confirm_button_in_image(image_path):
    """在窗口截图里定位真实校验弹窗的「确定」按钮。

    返回 (中心x, 中心y, (左, 上, 右, 下))，单位为图片像素；
    找不到或 OCR/AX 不能确认是验证码时返回 None。
    蓝色几何只用于给 OCR 提供候选区域，不再单独作为点击依据。
    """
    from PIL import Image
    img = Image.open(image_path).convert("RGB")
    header, confirm = _find_dialog_bands(img)
    if confirm is None or header is None:
        return None
    prompt_ok, confirm_ok = _captcha_text_evidence(image_path, header, confirm)
    if not (prompt_ok and confirm_ok):
        return None
    y0, y1, x0, x1 = confirm
    return (x0 + x1) / 2, (y0 + y1) / 2, (x0, y0, x1, y1)


def find_captcha_tiles(image_path):
    """在窗口截图里定位校验弹窗的 6 张候选图（3 列 x 2 行）。

    返回 [(中心x, 中心y, (左,上,右,下)), ...] 共 6 项，按从左到右、
    从上到下编号 1~6；单位为图片像素。弹窗不存在时返回 None。
    几何依据：弹窗左右边界即蓝色标题栏范围，图块区夹在标题栏底
    与「确定」按钮顶之间（比例系数按 1030px 宽截图实测校准）。
    """
    from PIL import Image
    img = Image.open(image_path).convert("RGB")
    bands_header, bands_confirm = _find_dialog_bands(img)
    header, confirm = bands_header, bands_confirm
    if header is None or confirm is None:
        return None

    hx0, hx1, hy1 = header[2], header[3], header[1]
    prompt_ok, confirm_ok = _captcha_text_evidence(image_path, header, confirm)
    if not (prompt_ok and confirm_ok):
        return None
    dw = hx1 - hx0
    top = hy1 + int(dw * 0.030)
    bottom = confirm[0] - int(dw * 0.016)
    tw, th = dw / 3.0, (bottom - top) / 2.0

    tiles = []
    for idx in range(6):
        row, col = divmod(idx, 3)
        x0, y0 = hx0 + tw * col, top + th * row
        tiles.append((x0 + tw / 2, y0 + th / 2,
                      (x0, y0, x0 + tw, y0 + th)))
    return tiles


def select_captcha_images(sel, confirm=False):
    """按序号自动点击校验弹窗候选图（从左到右、从上到下编号 1~6）。

    sel 支持：单个序号 5、序号列表 [1, 4]、slice 对象（如 slice(0, 3)
    表示选 1~3）。confirm=True 时选完自动点「确定」。
    """
    import tempfile
    nums = [1, 2, 3, 4, 5, 6]
    if isinstance(sel, slice):
        indices = nums[sel]
    elif isinstance(sel, int):
        indices = [sel]
    else:
        indices = [int(i) for i in sel]
    bad = [i for i in indices if not 1 <= i <= 6]
    if bad:
        raise ValueError(f"图片序号必须在 1~6：{bad}")
    if not indices:
        return True

    fd, tmp = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        if screenshot_weread(tmp) is None:
            return False
        tiles = find_captcha_tiles(tmp)
        if tiles is None:
            print("[weread-ui] 截图中未找到校验弹窗候选图网格", flush=True)
            return False
        bounds = _find_weread_window()
        if bounds is None:
            return False
        win_x, win_y, win_w, win_h = _rect_values(bounds)
        from PIL import Image
        with Image.open(tmp) as im:
            img_w, img_h = im.size
        scale = img_w / win_w
        # 防止把 500×500 辅助窗 bounds 用于 845×1084 主窗口截图，
        # 否则缩放比错误，所有点击都会偏到弹窗外。
        if win_h <= 0 or abs((img_h / img_w) - (win_h / win_w)) > 0.06:
            print(f"[weread-ui] 拒绝选图：截图 {img_w}x{img_h} 与主窗口 "
                  f"{win_w:.0f}x{win_h:.0f} 比例不一致", flush=True)
            return False
        for i in indices:
            cx, cy, _ = tiles[i - 1]
            sx, sy = win_x + cx / scale, win_y + cy / scale
            # 候选图必须用真实鼠标点击：腾讯验证码内嵌页只把标题和按钮
            # 暴露给 AX，6 张候选图不在 AX 树里。按坐标做 AXPress 会落到
            # 弹窗外层的整页容器上，等同于点在遮罩上，直接把弹窗关掉
            # （实测），表现为「每轮都选图却始终不通过」。光标点完自动复位。
            if not _post_click(sx, sy):
                print(f"[weread-ui] 图片 {i} 点击未执行，本轮不算选图成功",
                      flush=True)
                return False
            print(f"[weread-ui] 已选图 {i}（鼠标点击，光标复位）："
                  f"屏幕({sx:.0f},{sy:.0f})", flush=True)
            time.sleep(TILE_DELAY)
        if confirm:
            print(f"[weread-ui] 选图完成，{CONFIRM_DELAY:.0f}s 后点「确定」",
                  flush=True)
            time.sleep(CONFIRM_DELAY)
            click_confirm_auto()
        return True
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def click_confirm_button_image(screenshot_path=None):
    """截图定位「确定」按钮并点击，成功返回 True。

    screenshot_path 为空时自动临时截图。截图像素坐标按窗口 bounds
    换算成屏幕坐标（自动兼容 Retina 2x）。
    """
    import tempfile
    tmp = None
    if screenshot_path is None:
        fd, tmp = tempfile.mkstemp(suffix=".png")
        os.close(fd)
        screenshot_path = tmp
    try:
        if screenshot_weread(screenshot_path) is None:
            return False
        found = find_confirm_button_in_image(screenshot_path)
        if found is None:
            print("[weread-ui] 截图中未找到「确定」按钮", flush=True)
            return False
        cx, cy, _ = found
        bounds = _find_weread_window()
        if bounds is None:
            return False
        win_x, win_y, win_w, win_h = _rect_values(bounds)
        from PIL import Image
        with Image.open(screenshot_path) as im:
            img_w, img_h = im.size
        if win_h <= 0 or abs((img_h / img_w) - (win_h / win_w)) > 0.06:
            print("[weread-ui] 拒绝点击「确定」：截图与主窗口比例不一致",
                  flush=True)
            return False
        scale = img_w / win_w
        sx, sy = win_x + cx / scale, win_y + cy / scale
        # 优先按文字后台按压「确定」按钮，并核对它在截图里定位到的位置；
        # 对不上或按压失败时退回坐标点击
        how = "鼠标点击，光标复位"
        if _ax_press_text("确定"):
            how = "后台"
        else:
            _ax_click(sx, sy)
        print(f"[weread-ui] 已{how}点击「确定」按钮："
              f"屏幕({sx:.0f},{sy:.0f})", flush=True)
        time.sleep(1.0)
        return True
    finally:
        if tmp:
            try:
                os.remove(tmp)
            except OSError:
                pass


def click_confirm_auto():
    """点校验弹窗「确定」：优先 AX 直接点（无需截图与坐标换算），
    AX 看不到弹窗时退回截图定位点击。成功返回 True。
    """
    if click_confirm_button():
        return True
    return click_confirm_button_image()


def wait_and_click_confirm_image(timeout=60.0, interval=1.0):
    """轮询等校验弹窗「确定」按钮出现后自动点击。

    每次轮询优先走 AX（无坐标计算），AX 失败再截图定位。
    适用场景：人工完成图片选择后，脚本自动点「确定」。返回是否点击成功。
    连续多次找不到「确定」且蓝色弹窗整体消失时立即结束：
    弹窗已被处理（通过/手动关闭），避免对着空气无限轮询刷日志。
    """
    import tempfile

    deadline = time.time() + timeout
    misses = 0
    confirmed = False  # 至少真正看到过一次「确定」，否则弹窗可能从未出现
    while time.time() < deadline:
        if _find_weread_window_number(onscreen_only=True) is None:
            print("[weread-ui] 窗口最小化/不在当前桌面："
                  "不等待人工选图、不点确定、不恢复窗口", flush=True)
            return False
        if click_confirm_auto():
            return True
        if confirm_button_exists():
            confirmed = True
        misses += 1
        if misses >= 3:
            fd, tmp = tempfile.mkstemp(suffix=".png")
            os.close(fd)
            try:
                if screenshot_weread(tmp) is not None:
                    from PIL import Image

                    img = Image.open(tmp).convert("RGB")
                    header, _ = _find_dialog_bands(img)
                    prompt_ok = False
                    if header is not None:
                        prompt_ok, _ = _captcha_text_evidence(tmp, header, None)
                    if not prompt_ok and not confirmed:
                        print("[weread-ui] 未检测到真实验证码弹窗，"
                              "继续等待，不按通过处理", flush=True)
                        misses = 0
                        time.sleep(interval)
                        continue
                    if not prompt_ok:
                        print("[weread-ui] 校验弹窗已消失，结束「确定」轮询",
                              flush=True)
                        return True
            except Exception:
                pass
            finally:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
            misses = 0
        time.sleep(interval)
    print(f"[weread-ui] {timeout:.0f}s 内未出现「确定」按钮", flush=True)
    return False


def _human_move_to(x, y):
    """模拟人类鼠标移动：曲线轨迹 + 缓入缓出 + 中途抖动，而非瞬移。"""
    import math
    loc = CGEventGetLocation(CGEventCreate(None))
    sx, sy = loc.x, loc.y
    dist = math.hypot(x - sx, y - sy)
    if dist < 2:
        return
    steps = max(8, min(30, int(dist / 30)))
    # 横向弧线偏移：人移动鼠标不会走直线
    arc = random.uniform(-0.15, 0.15) * dist
    for i in range(1, steps + 1):
        t = i / steps
        ease = t * t * (3 - 2 * t)  # smoothstep 缓入缓出
        mx = sx + (x - sx) * ease + arc * math.sin(math.pi * t)
        my = sy + (y - sy) * ease + random.uniform(-2, 2)
        move = CGEventCreateMouseEvent(
            None, kCGEventMouseMoved, (mx, my), kCGMouseButtonLeft
        )
        CGEventPost(kCGHIDEventTap, move)
        time.sleep(random.uniform(0.008, 0.025))


def _post_click(x, y):
    """全局事件点击（仅用于窗口可见且确有必要的验证码候选图）。

    用户要求微信读书可以一直最小化、绝不自动弹回。因此窗口不可见时
    这里直接拒绝，不调用 _ensure_weread_window、不激活、不移动光标；
    窗口可见时点击前必须把微信读书带到最前台（全局点击只作用于前台
    窗口，带不到前台就拒绝，避免点到其他应用）；
    后台候选图点击由 _click_captcha_tile_background 单独尝试。
    """
    bounds = _find_weread_window()
    if bounds is None or _find_weread_window_number(onscreen_only=True) is None:
        print("[weread-ui] 窗口最小化/不在当前桌面：禁止全局鼠标点击，"
              "不自动恢复窗口", flush=True)
        return False
    wx, wy, ww, wh = _rect_values(bounds)
    if not (wx - 20 <= x <= wx + ww + 20 and wy - 20 <= y <= wy + wh + 20):
        print(f"[weread-ui] 拒绝鼠标点击：({x:.0f},{y:.0f}) 不在微信读书窗口 "
              f"{tuple(round(v) for v in (wx, wy, ww, wh))} 内", flush=True)
        return False
    if not _activate_weread():
        print("[weread-ui] 无法把微信读书带到最前台：拒绝全局鼠标点击，"
              "避免落到其他应用窗口", flush=True)
        return False
    orig = CGEventGetLocation(CGEventCreate(None))
    jx = x + random.uniform(-3, 3)  # 人的点击不会精确落在几何中心
    jy = y + random.uniform(-3, 3)
    _human_move_to(jx, jy)
    # 悬停等待：阅读页等界面的返回键/工具栏在鼠标划过后才浮现，
    # 移完立即点击会点到工具栏底下的页面（实测阅读页因此无法退出）
    time.sleep(random.uniform(0.6, 0.9))
    down = CGEventCreateMouseEvent(
        None, kCGEventLeftMouseDown, (jx, jy), kCGMouseButtonLeft
    )
    CGEventPost(kCGHIDEventTap, down)
    time.sleep(random.uniform(0.05, 0.15))
    up = CGEventCreateMouseEvent(
        None, kCGEventLeftMouseUp, (jx, jy), kCGMouseButtonLeft
    )
    CGEventPost(kCGHIDEventTap, up)
    # 光标复位：点击已被窗口接收，把光标还给用户
    back = CGEventCreateMouseEvent(
        None, kCGEventMouseMoved, (orig.x, orig.y), kCGMouseButtonLeft
    )
    CGEventPost(kCGHIDEventTap, back)
    return True


# ---------------- 后台 AX 辅助进程 ----------------
# 用户要求：微信读书客户端所有操作必须后台化，不能移动鼠标、不抢焦点。
# 爬虫 spawn 子进程内 AX 全部失效（-25204），但 app 二进制
# （Contents/MacOS/微信公众号，已签名且被授予辅助功能权限）exec 出来的
# 辅助进程 AX 完全可用，点击/填词统一委托给它执行 AXPress / AXValue。

def _app_binary():
    candidates = []
    exe = sys.executable
    if exe and (getattr(sys, "frozen", False)
                or f"{os.sep}Contents{os.sep}" in exe):
        candidates.append(exe)
    candidates.append(
        "/Applications/微信公众号.app/Contents/MacOS/微信公众号"
    )
    for path in candidates:
        if os.path.exists(path):
            return path
    return None


_AX_HELPER_BIN = _app_binary()
_AX_PROJECT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _ax_call(op, *args, timeout=12.0):
    """在 app 二进制 exec 的辅助进程里执行 AX 操作，返回结果 dict。

    辅助进程不可用/超时/异常时返回 None（调用方退回全局事件路径）。
    """
    if not _AX_HELPER_BIN:
        return None
    bootstrap = (
        f"import sys; sys.path.insert(0, {_AX_PROJECT!r}); "
        "from sub.ax_helper import main; main(sys.argv[1:])"
    )
    # 清洗 PYTHON 类环境变量与 WEREAD_LAUNCH：应用从 launchd 继承了
    # 用户全局的 PYTHONPATH（干扰模块解析）；WEREAD_LAUNCH 会触发
    # sitecustomize 给 -c 进程装 logstamp，JSON 输出带上时间戳前缀，
    # 解析就失败了（两者都让辅助进程表现为静默退出）
    env = {
        k: v for k, v in os.environ.items()
        if not k.startswith("PYTHON")
        and k not in ("__PYVENV_LAUNCHER__", "WEREAD_LAUNCH")
    }
    env.setdefault("PATH", "/usr/bin:/bin")
    try:
        proc = subprocess.run(
            [_AX_HELPER_BIN, "-c", bootstrap, op, *args],
            capture_output=True, text=True, timeout=timeout, check=False,
            env=env,
        )
    except Exception:
        return None
    for line in reversed(proc.stdout.strip().splitlines()):
        idx = line.find("{")
        if idx >= 0:
            try:
                import json
                return json.loads(line[idx:])
            except Exception:
                continue
    err_tail = (proc.stderr or "").strip().splitlines()[-3:]
    print(f"[weread-ui] AX 辅助进程异常退出 rc={proc.returncode} "
          f"bin={_AX_HELPER_BIN} proj={_AX_PROJECT} "
          f"out={proc.stdout[:200]!r} err={' | '.join(err_tail)!r}",
          flush=True)
    return None


def _ax_click(x, y):
    """后台点击：辅助进程 AXPress 坐标处最小元素（不动光标不抢焦点）。

    后台模式下失败就返回 False，由上层换路径/结束本轮，不允许退化为
    全局鼠标；只有显式 WEREAD_UI_BACKGROUND=0 才允许真实鼠标兜底。
    """
    res = _ax_call("press_at", str(int(round(x))), str(int(round(y))))
    if res is not None and res.get("ok"):
        return True
    print(f"[weread-ui] ({x:.0f},{y:.0f}) 无法后台按压"
          f"（{(res or {}).get('error', '辅助进程无响应')}）", flush=True)
    if BACKGROUND_UI:
        return False
    print("[weread-ui] 非后台模式，回退全局鼠标点击（光标自动复位）",
          flush=True)
    return _post_click(x, y)


def _ax_press_text_ex(text, prefix=False, contains=""):
    """同 _ax_press_text，额外返回 match/frame，供失败兜底使用。"""
    return _ax_call("press_text", text, "1" if prefix else "0", contains)


def _ax_press_text(text, prefix=False, contains=""):
    """按文字找元素并后台按压（不动光标不抢焦点），返回是否成功。

    页面加载完成后微信读书的 AX 元素带有可读描述（「返回按钮」
    「公众号」「<账号名> 公众号」），按文字匹配比按坐标可靠。
    contains 非空时要求描述同时包含该词（防止账号名是书名前缀时按错）。
    """
    res = _ax_press_text_ex(text, prefix=prefix, contains=contains)
    return bool(res and res.get("ok"))


def _on_search_results_page():
    """搜索结果页的确定性特征；账号主页/正文页不存在该文字。"""
    return bool(_ax_find_text("在书架中搜索", prefix=True))


_DIALOG_READY_CACHE = {"at": 0.0, "value": False}


def _captcha_dialog_ready():
    """导航过程中判断弹窗是否已出现（AX 优先，OCR 兜底，2s 缓存）。

    AX 辅助进程偶发不可用，若只依赖 AX，可能在弹窗已经弹出时继续点
    搜索结果。因此 AX 未确认时必须再做截图 OCR 复核。
    """
    now = time.time()
    cache = _DIALOG_READY_CACHE
    if now - cache["at"] < 2.0:
        return bool(cache["value"])
    value = False
    try:
        value = bool(_ax_find_text("Captcha", prefix=True))
    except Exception:
        value = False
    if not value:
        fd, tmp = tempfile.mkstemp(suffix=".png")
        os.close(fd)
        try:
            if screenshot_weread(tmp) is not None:
                value = captcha_dialog_present(tmp)
        except Exception:
            value = False
        finally:
            try:
                os.remove(tmp)
            except OSError:
                pass
    cache.update(at=now, value=value)
    return value


def _open_search_result_account(account_name):
    """进入搜索结果中的公众号，并验证确实离开搜索页。

    AXPress 返回 0 不代表 WebKit 一定执行了点击（实测连续多次停在
    搜索结果页）。因此按「AXPress -> 元素中心 AX 按压 -> 全局鼠标」
    逐级兜底，每级都检查页面是否变化。返回是否已进入账号主页。
    """
    res = _ax_press_text_ex(account_name, prefix=True, contains="公众号")
    candidates = []
    if res and res.get("frame"):
        fx, fy, fw, fh = res["frame"]
        if fw > 40 and fh > 20:
            candidates.append((fx + fw / 2, fy + fh / 2))

    def _entered():
        if _captcha_dialog_ready():
            return True
        # 搜索页特征消失且出现账号页特征，才算真正进入
        if not _on_search_results_page():
            return (_ax_find_text("已加入书架")
                    or _ax_find_text("已关注")
                    or _ax_find_text("更新于", prefix=True)
                    or _ax_find_text("阅 读")
                    or _ax_find_text("阅读"))
        return False

    time.sleep(2.0)
    if _entered():
        print(f"[weread-ui] 已进入公众号主页：{account_name}", flush=True)
        return True

    for x, y in candidates[:1]:
        # 同一元素 AXPress 无效时，press_at 会选择坐标点最小的可按压元素，
        # 与直接 AXPress 外层 GenericElement 是不同的命中路径
        ax_res = _ax_call("press_at", str(int(x)), str(int(y)))
        print(f"[weread-ui] AXPress 后未落地，元素中心重试：({x:.0f},{y:.0f}) "
              f"-> {bool(ax_res and ax_res.get('ok'))}", flush=True)
        time.sleep(2.5)
        if _entered():
            print(f"[weread-ui] 已进入公众号主页（中心按压）：{account_name}",
                  flush=True)
            return True
        if BACKGROUND_UI:
            print("[weread-ui] 后台模式：不移动鼠标，跳过真实点击兜底",
                  flush=True)
            continue
        # 非后台模式才使用会移动光标的真实点击，点完自动复位
        print(f"[weread-ui] 后台点击未生效，使用真实鼠标点击搜索结果："
              f"({x:.0f},{y:.0f})", flush=True)
        if not _post_click(x, y):
            continue
        time.sleep(3.0)
        if _entered():
            print(f"[weread-ui] 已进入公众号主页（鼠标兜底）：{account_name}",
                  flush=True)
            return True

    print(f"[weread-ui] 公众号条目点击后仍未进入主页：{account_name}",
          flush=True)
    return False


def _open_any_group_account():
    """在公众号分组网格中打开任意一个账号，并验证确实离开网格。"""
    if _captcha_dialog_ready():
        return True
    res = _ax_call("open_first_group_account")
    if not (res and res.get("ok")):
        print(f"[weread-ui] 任选公众号不可用：{(res or {}).get('error')}",
              flush=True)
        return False
    name = res.get("name") or "第一个公众号"
    print(f"[weread-ui] 已在公众号网格选择「{name}」，等待主页加载", flush=True)
    deadline = time.time() + 10.0
    while time.time() < deadline:
        time.sleep(1.5)
        if _captcha_dialog_ready():
            return True
        if (_ax_find_text("已加入书架") or _ax_find_text("已关注")
                or _ax_find_text("更新于", prefix=True)
                or _ax_find_text("阅 读") or _ax_find_text("阅读")
                or _looks_like_article_reader()):
            print(f"[weread-ui] 已进入「{name}」主页/文章页", flush=True)
            return True
        still_group = (_ax_find_text("修改分组")
                       and _ax_find_text("公众号"))
        if not still_group:
            # 页面可能正在切换；继续等到出现明确特征，不连续重复点击。
            continue
    print(f"[weread-ui] 选择「{name}」后未确认进入主页", flush=True)
    return False


def _open_any_group_account_from_home():
    """先安全回到公众号分组，再任选一个账号作为验证入口。"""
    if _captcha_dialog_ready():
        return True
    if not reopen_accounts_page():
        return False
    return _open_any_group_account()


def _ax_fill_search(text):
    """后台填搜索词并回车，辅助进程内部已做「回车后回读校验 + 重填」。"""
    res = _ax_call("fill_search", text, timeout=45.0)
    if not (res and res.get("ok")):
        print(f"[weread-ui] 后台填词失败：{res}", flush=True)
        return False
    if res.get("attempts", 1) > 1:
        print(f"[weread-ui] 首次填词未生效，第 {res['attempts']} 次重填成功",
              flush=True)
    return True


def _fallback_click_flow(bounds, client=None):
    """AX 失败时的坐标兜底流程；弹窗出现立即中止。

    后台模式：用 press_at 按 AX 树按压坐标处元素（不碰鼠标）；
    找不到元素时才退回真实鼠标点击。
    """
    win_x, win_y, win_w, win_h = _rect_values(bounds)
    for label, fx, fy, wait_after in FALLBACK_CLICK_STEPS:
        if client is not None and _captcha_hit(client):
            return True
        x = win_x + win_w * fx + random.uniform(-6, 6)
        y = win_y + win_h * fy + random.uniform(-6, 6)
        if BACKGROUND_UI and client is not None and client.press_at(x, y):
            print(f"[weread-ui] 兜底按压（后台）：{label}", flush=True)
        elif BACKGROUND_UI:
            # 固定比例坐标没有 AX 元素时直接跳过，不允许真实点击。
            print(f"[weread-ui] 后台兜底未命中 AX 元素，跳过：{label}",
                  flush=True)
        else:
            _post_click(x, y)
            print(f"[weread-ui] 兜底点击：{label}", flush=True)
        time.sleep(wait_after)
    return False


# ---------------- 视觉定位导航（AX 不可用时的兜底） ----------------

LOCATE_RETRIES = 2  # 单个元素定位失败后的额外重试次数


def _llm_locate(target_desc, image_path=None):
    """让视觉模型在窗口截图里定位目标元素，返回屏幕坐标 (x, y)。

    模型按 0~1000 归一化坐标输出 "x,y"（x 相对宽度、y 相对高度），
    按窗口 bounds 换算成屏幕坐标。失败返回 None。
    大目标（搜索框/分类标签）定位可靠，小文字条目可能需重试。
    """
    import tempfile

    from sub.captcha_solver import vision_provider
    if vision_provider() == "manual":
        return None

    bounds = _find_weread_window()
    if bounds is None:
        print("[weread-ui] 视觉定位失败：未找到微信读书窗口", flush=True)
        return None
    tmp_created = False
    if image_path is None:
        fd, image_path = tempfile.mkstemp(suffix=".png")
        os.close(fd)
        tmp_created = True
    try:
        if screenshot_weread(image_path) is None:
            return None
        from sub.captcha_solver import vision_chat
        prompt = (
            f"这是一张微信读书客户端窗口截图。请定位「{target_desc}」的中心点。"
            "只输出两个 0~1000 的整数，格式为 x,y：x 相对图片宽度、"
            "y 相对图片高度（左上角 0,0，右下角 1000,1000），"
            "不要输出任何其他内容。如果找不到目标，只输出 no。"
        )
        text = vision_chat(image_path, prompt)
        if not text:
            return None
        text = text.strip()
        if "no" in text.lower():
            print(f"[weread-ui] 视觉定位未找到：{target_desc}", flush=True)
            return None
        m = re.search(r"(\d{1,4})\D+(\d{1,4})", text)
        if not m:
            print(f"[weread-ui] 视觉定位返回无法解析：{text!r}", flush=True)
            return None
        nx, ny = int(m.group(1)), int(m.group(2))
        if not (0 <= nx <= 1000 and 0 <= ny <= 1000):
            print(f"[weread-ui] 视觉定位坐标越界：{text!r}", flush=True)
            return None
        win_x, win_y, win_w, win_h = _rect_values(bounds)
        x = win_x + win_w * nx / 1000.0
        y = win_y + win_h * ny / 1000.0
        print(f"[weread-ui] 视觉定位「{target_desc}」：归一化({nx},{ny})"
              f" 屏幕({x:.0f},{y:.0f})", flush=True)
        return x, y
    finally:
        if tmp_created:
            try:
                os.remove(image_path)
            except OSError:
                pass


def _activate_weread():
    """把微信读书带到前台：全局键盘事件（粘贴/回车）只发给前台应用。

    NSRunningApplication.activate 在别的应用正在使用时经常失败
    （实测打字进了 IDE），改用 osascript activate 并验证真的到前台了。
    """
    for _ in range(2):
        try:
            subprocess.run(
                ["osascript", "-e",
                 'tell application "微信读书" to activate'],
                check=False, timeout=5,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            )
        except Exception:
            pass
        time.sleep(0.8)
        front = NSWorkspace.sharedWorkspace().frontmostApplication()
        if front is not None and front.localizedName() in WEREAD_APP_NAMES:
            return True
    return False


def _ax_find_text(text, prefix=False, contains=""):
    """按文字查 AX 元素是否存在（不按压），确定性状态判定用。"""
    res = _ax_call("find_text", text, "1" if prefix else "0", contains)
    return bool(res and res.get("ok"))


def _at_home_ax(timeout=3.0):
    """确定性判断书架首页：AX 树里能找到「书架」标签（exact 匹配，
    不会命中「在书架中搜索」）。AX 树在客户端重启后需要几秒水合，
    timeout 内轮询。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        if _ax_find_text("书架"):
            return True
        time.sleep(1.2)
    return False


def _vision_yesno(question):
    """截图问视觉模型一个二元问题，回答以 yes 开头视为真。"""
    import tempfile

    from sub.captcha_solver import vision_provider
    if vision_provider() == "manual":
        return False

    fd, tmp = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        if screenshot_weread(tmp) is None:
            return False
        from sub.captcha_solver import vision_chat
        text = (vision_chat(tmp, question + " 只回答 yes 或 no。")
                or "").strip().lower()
        return text.startswith("yes")
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _at_home():
    """是否书架首页：优先 AX 确定性判断，找不到才问视觉模型。

    AX 判定失败有两种可能：不在首页，或 AX 树尚未水合——模型兜底
    一次性区分，避免误判导致连点返回把页面点坏。
    """
    if _at_home_ax():
        return True
    return _vision_yesno(
        "这是微信读书客户端窗口截图。判断当前是否处于书架首页："
        "特征是页面底部中间有「阅读/书架/有声书/我」的导航栏，"
        "顶部有搜索框。"
    )


def _navigate_by_screenshot(account_name=None, outcome=None):
    """视觉定位导航，点击/填词尽量走后台 AX（不动光标、不抢焦点）。

    所有 UI 操作委托给 app 二进制辅助进程（sub/ax_helper.py）：
      - 搜索：写 AXValue + 回车，回读校验，未生效自动重填；
      - 点击：按文字匹配元素后 AXPress（返回按钮 / 公众号分类 / 账号条目）。
    只有按文字找不到时才退回「视觉定位坐标 + 全局鼠标点击」（会移动
    真实光标，点完复位，并打印回退日志）。校验弹窗由求解器的截图像素
    检测发现。
    """
    bounds = _find_weread_window()
    if bounds is None:
        if outcome is not None:
            outcome.update(reason="window_unavailable")
        print("[weread-ui] 截图导航失败：未找到微信读书窗口", flush=True)
        return False
    win_x, win_y, win_w, _ = _rect_values(bounds)

    # 1. 回书架首页：AX 确定性判断（找「书架」标签），不是首页就按
    #    「返回按钮」（后台）或左上角返回箭头 (16,62)pt；AX 全程失败时
    #    才用视觉模型做最终确认，避免误中止
    for back_attempt in range(6):
        if _at_home_ax():
            break
        if _find_weread_window_number(onscreen_only=True) is None:
            print("[weread-ui] 返回首页期间窗口被最小化：立即停止导航，"
                  "不盲点、不恢复窗口", flush=True)
            return False
        if _ax_press_text("返回按钮"):
            print("[weread-ui] 返回首页：后台按压「返回按钮」", flush=True)
        elif back_attempt < 2:
            # AX 窗口偶发尚未水合，最多两次坐标兜底；连续 no AX window
            # 时继续点 6 次只会刷日志，不可能成功。
            print("[weread-ui] 返回首页：点击左上角返回箭头", flush=True)
            if not _ax_click(win_x + 16, win_y + 62):
                print("[weread-ui] 后台返回不可用（AX 窗口丢失），"
                      "停止本轮导航", flush=True)
                return False
        else:
            print("[weread-ui] 后台返回连续失败，停止本轮导航", flush=True)
            return False
        time.sleep(1.5)
    else:
        if not _at_home():  # AX 判定失败，视觉模型兜底确认一次
            print("[weread-ui] 连点返回仍未回到首页，截图导航中止", flush=True)
            return False
        print("[weread-ui] 已回到书架首页（视觉确认）", flush=True)
    print("[weread-ui] 已回到书架首页", flush=True)
    time.sleep(1.0)

    if not account_name:
        pt = _llm_locate("书架页面里名为「公众号」的分组卡片")
        if pt is not None:
            _ax_click(*pt)
            time.sleep(2.5)
        if outcome is not None:
            outcome.update(navigation_ok=True, page_reached=True,
                           reason="navigated")
        print("[weread-ui] 截图导航完成（无账号名，进入公众号分组）", flush=True)
        return True

    # 2. 填搜索词并回车，然后直接按文字找条目（确定性链路，不调模型）：
    #    填词有回车后回读校验，条目按压本身就是「搜到了」的确认。
    #    尝试顺序：后台填词 ×3（首页首次填词不生效、落到搜索页后重填即
    #    成功）。后台模式绝不退化为前台打字，避免窗口异常时打进 IDE。
    nav_ok = False
    for attempt in range(3):
        use_background = BACKGROUND_UI or attempt < 2
        if use_background:
            if not _ax_fill_search(account_name):
                continue
            print(f"[weread-ui] 已后台填入搜索词并回车：{account_name}",
                  flush=True)
        else:
            pt = _llm_locate_region(
                "搜索框左端的放大镜图标", 0, 20, win_w * 0.7, 110, upscale=3
            ) or (win_x + 60, win_y + 62)
            _ax_click(*pt)
            time.sleep(1.5)
            # 激活失败时绝不打字：全局键盘事件会打进用户正在使用的应用
            if not _activate_weread():
                print("[weread-ui] 激活微信读书失败，本轮放弃前台打字",
                      flush=True)
                continue
            _type_text(account_name)
            print(f"[weread-ui] 已输入搜索词（前台兜底）：{account_name}",
                  flush=True)
            time.sleep(1.0)
            _post_key(KEY_RETURN)
            print("[weread-ui] 已回车搜索（前台兜底）", flush=True)
        time.sleep(3.0)

        # 3. 进目标公众号页。优先按文字后台按压「<账号名> 公众号」条目
        #    （「全部」分类下的「在书架中搜索」里就有）；找不到时切到
        #    「公众号」分类再找；仍找不到才退回视觉定位 + 坐标点击
        #    （会移动光标）。描述必须同时含「公众号」，避免按到同名书
        pressed = False
        for need_tab in (False, True):
            if need_tab:
                if not _ax_press_text("公众号"):
                    break
                print("[weread-ui] 已后台按压「公众号」分类", flush=True)
                time.sleep(2.5)
            if _open_search_result_account(account_name):
                pressed = True
                break
        if pressed:
            nav_ok = True
            if outcome is not None:
                outcome.update(navigation_ok=True, page_reached=True,
                               reason="navigated")
            break

        pt = None
        for _ in range(LOCATE_RETRIES + 1):
            pt = _llm_locate("搜索结果页顶部分类标签中的「公众号」")
            if pt is not None:
                break
            time.sleep(1.5)
        if pt is None:
            print("[weread-ui] 视觉定位「公众号」分类失败，重试", flush=True)
            continue
        _ax_click(*pt)
        time.sleep(2.5)

        pt = None
        for _ in range(LOCATE_RETRIES + 1):
            pt = _llm_locate(f"搜索结果列表中名为「{account_name}」的公众号条目")
            if pt is not None:
                break
            time.sleep(1.5)
        if pt is None:
            print(f"[weread-ui] 视觉定位公众号「{account_name}」失败，重试",
                  flush=True)
            continue
        _ax_click(*pt)
        time.sleep(3.0)
        # 坐标点击已发出不等于进入主页；必须复用 AX 页面特征确认。
        if _open_search_result_account(account_name):
            nav_ok = True
            if outcome is not None:
                outcome.update(navigation_ok=True, page_reached=True,
                               reason="navigated")
            break
        print(f"[weread-ui] 视觉点击后仍未确认进入「{account_name}」主页",
              flush=True)
    if not nav_ok:
        print("[weread-ui] 截图导航中止（搜索/定位未成功）", flush=True)
        return False
    print("[weread-ui] 截图导航完成，等待校验弹窗（像素检测）", flush=True)
    return True


def _llm_locate_region(target_desc, rx0, ry0, rx1, ry1, upscale=3):
    """在窗口截图的指定子区域（相对窗口 pt）内用视觉模型定位。

    裁剪子区域并放大后再发给模型，小元素（放大镜图标等）定位精度
    显著优于整窗定位；模型在裁剪图上按 0~1000 归一化坐标输出，
    映射回屏幕坐标。失败返回 None。
    """
    import tempfile

    from PIL import Image

    from sub.captcha_solver import vision_provider
    if vision_provider() == "manual":
        return None

    bounds = _find_weread_window()
    if bounds is None:
        return None
    win_x, win_y, win_w, win_h = _rect_values(bounds)
    fd, tmp = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        if screenshot_weread(tmp) is None:
            return None
        img = Image.open(tmp).convert("RGB")
        sx = img.width / win_w  # 截图像素 / 窗口 pt
        box = (max(0, int(rx0 * sx)), max(0, int(ry0 * sx)),
               min(img.width, int(rx1 * sx)), min(img.height, int(ry1 * sx)))
        if box[2] <= box[0] or box[3] <= box[1]:
            return None
        crop = img.crop(box)
        if upscale > 1 and max(crop.size) < 1600:
            crop = crop.resize(
                (crop.width * upscale, crop.height * upscale), Image.LANCZOS
            )
        crop.save(tmp)
        from sub.captcha_solver import vision_chat
        prompt = (
            f"这是微信读书客户端窗口顶部区域的放大截图。请定位"
            f"「{target_desc}」的中心点。只输出两个 0~1000 的整数，"
            "格式为 x,y：x 相对图片宽度、y 相对图片高度"
            "（左上角 0,0，右下角 1000,1000），不要输出任何其他内容。"
            "如果找不到目标，只输出 no。"
        )
        text = (vision_chat(tmp, prompt) or "").strip()
        if not text or "no" in text.lower():
            print(f"[weread-ui] 区域定位未找到：{target_desc}", flush=True)
            return None
        m = re.search(r"(\d{1,4})\D+(\d{1,4})", text)
        if not m:
            print(f"[weread-ui] 区域定位返回无法解析：{text!r}", flush=True)
            return None
        nx, ny = int(m.group(1)), int(m.group(2))
        if not (0 <= nx <= 1000 and 0 <= ny <= 1000):
            return None
        rw, rh = rx1 - rx0, ry1 - ry0
        x = win_x + rx0 + rw * nx / 1000.0
        y = win_y + ry0 + rh * ny / 1000.0
        print(f"[weread-ui] 区域定位「{target_desc}」：归一化({nx},{ny})"
              f" 屏幕({x:.0f},{y:.0f})", flush=True)
        return x, y
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _captcha_present_pixel():
    """像素级判断当前屏幕是否有校验弹窗（不依赖 AX）。"""
    import tempfile

    fd, tmp = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    try:
        if screenshot_weread(tmp) is None:
            return False
        return find_confirm_button_in_image(tmp) is not None
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass


def _click_follow_button(retries=2):
    """在公众号主页点「关注」；已关注直接成功。确定性判定优先：
    AX 找「已关注」/「+关注」字样，找不到才用视觉模型定位。"""
    for attempt in range(retries + 1):
        if _ax_find_text("已关注", contains="已关注"):
            print("[weread-ui] 该公众号已关注（AX 判定），无需操作", flush=True)
            return True
        if _ax_press_text("+关注") or _ax_press_text("关注"):
            print("[weread-ui] 已点击关注按钮（AX）", flush=True)
            time.sleep(2.5)
            if _ax_find_text("已关注") or _vision_yesno(
                    "这是微信读书公众号主页截图。页面上是否已经显示"
                    "「已关注」（或「√ 已关注」）字样？"):
                return True
            continue
        pt = _llm_locate("公众号主页上的「+关注」按钮（通常在账号名称或头像旁边）")
        if pt is None:
            if _vision_yesno(
                    "这是微信读书公众号主页截图。页面上是否已经显示"
                    "「已关注」（或「√ 已关注」）字样？"):
                print("[weread-ui] 该公众号已关注，无需操作", flush=True)
                return True
            print(f"[weread-ui] 未找到关注按钮"
                  f"（第 {attempt + 1}/{retries + 1} 次）", flush=True)
            time.sleep(1.5)
            continue
        _ax_click(*pt)
        print("[weread-ui] 已点击关注按钮", flush=True)
        time.sleep(2.5)
        if _ax_find_text("已关注") or _vision_yesno(
                "这是微信读书公众号主页截图。页面上是否已经显示"
                "「已关注」（或「√ 已关注」）字样？"):
            return True
    return False


def follow_account(account_name):
    """自动关注公众号：搜索 -> 进主页 -> 点关注 -> 视觉确认。

    由 crawl 在同步成功后调用（映射名来自 dead_accounts.log 第三列）。
    返回 True 表示已关注（或本就关注）。
    """
    print(f"[weread-ui] 开始自动关注公众号：{account_name}", flush=True)
    try:
        if _captcha_present_pixel():
            print("[weread-ui] 当前有校验弹窗，暂不执行自动关注", flush=True)
            return False
        if not _navigate_by_screenshot(account_name):
            print(f"[weread-ui] 自动关注导航失败：{account_name}", flush=True)
            return False
        ok = _click_follow_button()
        print(f"[weread-ui] 自动关注{'成功' if ok else '失败'}：{account_name}",
              flush=True)
        return ok
    except Exception as exc:
        print(f"[weread-ui] 自动关注异常：{exc}", flush=True)
        return False


# ---------------- 主流程 ----------------

def _captcha_hit(client):
    """校验弹窗是否已出现；出现时打印并提示导航让位。"""
    if client.has_captcha():
        print("[weread-ui] 校验弹窗已出现，导航停止，交给自动作答", flush=True)
        return True
    return False


def _ax_helper_window_ready():
    """以已签名 helper 的真实窗口读取判断 AX 是否可用。

    AXIsProcessTrusted 在 spawn 子进程中可能误报 False；而 find_text
    返回 not found 只表示没有该文字，不代表窗口不可读。
    """
    res = _ax_call("find_text", "__weread_ax_probe__")
    if res is None:
        return False, "helper_unavailable"
    error = res.get("error")
    if error in {"no AX window", "weread process not found",
                 "weread window not found"}:
        return False, error
    return True, ("ok" if res.get("ok") else error or "readable")


def _ax_trusted_cached():
    """AXIsProcessTrusted 带超时缓存：该调用偶发阻塞数分钟（TCC 守护
    进程查询卡住），曾把导航线程卡死在函数入口。超时按可信处理。"""
    global _AX_TRUSTED
    if _AX_TRUSTED is not None:
        return _AX_TRUSTED
    result = {}

    def _probe():
        result["v"] = bool(AXIsProcessTrusted())

    t = threading.Thread(target=_probe, daemon=True)
    t.start()
    t.join(timeout=5.0)
    _AX_TRUSTED = result.get("v", True)
    return _AX_TRUSTED


def navigate_to_verification(account_name=None, timeout=WINDOW_WAIT_TIMEOUT,
                             outcome=None):
    """导航并通过 outcome 区分“无弹窗”和“没能完成导航”。

    outcome: {"reason": captcha|navigated|hidden|window_unavailable|
              navigation_failed, "page_reached": bool}
    返回值沿用旧调用语义：可能表示发现弹窗，也可能表示导航流程完成；
    是否看到弹窗以 outcome["captcha"] / ["reason"] 为准。
    """
    if outcome is not None:
        outcome.clear()
        outcome.update({"ok": False, "captcha": False,
                        "navigation_ok": False, "captcha_seen": False,
                        "reason": "navigation_failed",
                        "page_reached": False, "detail": ""})
    try:
        found = _navigate_to_verification_impl(
            account_name=account_name, timeout=timeout, outcome=outcome)
    except Exception as exc:
        if outcome is not None:
            outcome.update(reason="navigation_failed", detail=str(exc)[:300])
        print(f"[weread-ui] 导航异常：{exc}", flush=True)
        found = False
    if outcome is not None:
        # 注意：截图导航的 True 可能只表示“已完成搜索/进入页面”，
        # 只有未标记 navigation_ok 的 True 才能判定为发现弹窗。
        if found and not outcome.get("navigation_ok"):
            outcome.update(ok=True, captcha=True, reason="captcha")
        else:
            outcome["captcha"] = False
            outcome["ok"] = bool(outcome.get("navigation_ok"))
            if outcome.get("captcha_seen"):
                outcome["captcha_seen"] = True
            if outcome.get("reason") == "navigation_failed" \
                    and outcome.get("navigation_ok"):
                outcome["reason"] = "navigated"
    return bool(found)


def _navigate_to_verification_impl(account_name=None,
                                   timeout=WINDOW_WAIT_TIMEOUT, outcome=None):
    """等微信读书就绪后自动点到校验入口，返回是否触发了人机校验。

    有 account_name 时走 AX 搜索直达流程，否则退回坐标兜底流程。
    默认不重启客户端，避免把用户最小化的窗口重新显示。
    """
    print("[weread-ui] 导航流程启动", flush=True)
    # 最小化时 AXWindows 可能为空，无法可靠返回/填词；截图虽可用，
    # 但固定坐标点击没有意义。更重要的是绝不能为导航重启/恢复窗口。
    # 直接返回，让同步侧退避后重试文章 API（-2014 不一定需要验证码）。
    if _find_weread_window_number(onscreen_only=True) is None:
        if outcome is not None:
            outcome.update(reason="hidden", detail="window not onscreen")
        print("[weread-ui] 窗口最小化/不在当前桌面：跳过本次 UI 导航，"
              "不重启、不恢复、不盲点", flush=True)
        return False
    # AX 预检仅决定是否尝试 AX 快速路径：AXIsProcessTrusted 在爬虫
    # 子进程内偶发误报 False，而截图导航不依赖 AX，误报时不再中止导航
    ax_usable, ax_detail = _ax_helper_window_ready()
    if not ax_usable:
        # 只有 helper 确实不可用时才参考系统信任状态；不能仅凭
        # AXIsProcessTrusted=False 就跳过实际上可用的 AX 导航。
        trusted = _ax_trusted_cached()
        ax_usable = bool(trusted)
        ax_detail = f"{ax_detail}; trusted={trusted}"
    print(f"[weread-ui] AX 预检：{'可用' if ax_usable else '不可用'}"
          f"（{ax_detail}）", flush=True)

    # 默认不再每次导航都重启：重启会让最小化的窗口重新显示，且冷启动
    # 首次填词容易失效。只有页面卡死等明确场景才由 _restart_weread 处理。
    if os.getenv("WEREAD_RESTART_BEFORE_NAV", "0") == "1":
        print("[weread-ui] 按配置先重启微信读书客户端再导航", flush=True)
        try:
            _restart_weread()
        except Exception as exc:
            print(f"[weread-ui] 客户端重启失败，继续用现有窗口导航：{exc}",
                  flush=True)
    client = None
    deadline = time.time() + timeout
    last_log = time.time()
    while time.time() < deadline:
        # CG 窗口在屏即可开始导航（AX 在部分场景拿不到窗口，仅作加成）
        if _find_weread_window_number() is not None:
            app = _find_running_app()
            if app is not None:
                client = AxClient(app)
                break
            client = None
        now = time.time()
        if now - last_log >= 5:
            print(f"[weread-ui] 等待窗口就绪 {int(deadline - now)}s"
                  f"/{int(timeout)}s…", flush=True)
            last_log = now
        time.sleep(0.5)
    if client is None:
        # 窗口未就绪（重启后/被关闭）：主动打开再等一轮，不直接放弃
        print("[weread-ui] 未找到微信读书窗口，尝试打开客户端…", flush=True)
        import subprocess

        subprocess.run(["open", "-g", "-a", WEREAD_APP_NAMES[0]],
                       check=False, timeout=10)
        deadline = time.time() + 40
        while time.time() < deadline:
            app = _find_running_app()
            if app is not None:
                client = AxClient(app)
                if client.window() is not None:
                    print("[weread-ui] 微信读书窗口已就绪", flush=True)
                    break
                client = None
            time.sleep(0.5)
        if client is None:
            if outcome is not None:
                outcome.update(reason="window_unavailable",
                               detail="no accessible WeRead window")
            print("[weread-ui] 微信读书窗口仍未就绪，放弃本次导航", flush=True)
            return False

    try:
        # 弹窗已存在时导航立即让位：绝不能边作答边点 UI（会互相干扰）
        if _captcha_hit(client):
            if outcome is not None:
                outcome["captcha_seen"] = True
            return True
        if not ax_usable:
            print("[weread-ui] 改用视觉定位导航（截图导航）", flush=True)
            return _navigate_by_screenshot(account_name, outcome=outcome)
        # AX 树就绪短等待：AX 在爬虫子进程内实测不可用（-25204），
        # 长等待无意义，只给冷启动界面 10s 稳定窗口；超时即走
        # 视觉定位导航（截图导航），不再阻塞 180s。
        ax_deadline = time.time() + AX_READY_WAIT
        ax_ready = False
        last_log = time.time()
        while time.time() < ax_deadline:
            # 重启后 pid 可能变化：按最新进程重建 AX 连接
            app2 = _find_running_app()
            if app2 is None:
                time.sleep(1.0)
                continue
            if client is None or (
                    client.app.processIdentifier()
                    != app2.processIdentifier()):
                client = AxClient(app2)
            tree = client.tree()
            if (tree and (client.find("书架") or client.find("搜索书城")
                          or client.find("返回") or client.find("返回按钮"))):
                ax_ready = True
                break
            now = time.time()
            if now - last_log >= 5:
                print(f"[weread-ui] 等待 AX 树就绪 "
                      f"{int(AX_READY_WAIT - (ax_deadline - now))}s"
                      f"/{AX_READY_WAIT}s…", flush=True)
                last_log = now
            time.sleep(1.0)
        if ax_ready:
            print(f"[weread-ui] AX 树已就绪（{int(AX_READY_WAIT - (ax_deadline - time.time()))}s），"
                  "开始 AX 导航", flush=True)
            return _navigate(client, account_name, outcome=outcome)
        if ax_usable:
            print("[weread-ui] 进程内 AX 树未水合，但签名 helper 可读；"
                  "使用 helper 执行 AX 导航", flush=True)
            return _navigate_via_helper(account_name, outcome=outcome)
        print("[weread-ui] AX 不可用，改用视觉定位导航（截图导航）", flush=True)
        return _navigate_by_screenshot(account_name, outcome=outcome)
    except Exception as exc:
        print(f"[weread-ui] 导航异常，退回截图导航：{exc}", flush=True)
        try:
            return _navigate_by_screenshot(account_name, outcome=outcome)
        except Exception as exc2:
            print(f"[weread-ui] 截图导航也失败：{exc2}", flush=True)
            return False


def _navigate_via_helper(account_name, outcome=None):
    """进程内 AX 树不可用时，全部通过已签名 helper 完成导航。"""
    if _captcha_dialog_ready():
        return _mark_nav_captcha(outcome)

    # 最多逐级返回 10 次；只有 helper 确认找不到返回按钮或已到书架才停。
    for _ in range(10):
        if _captcha_dialog_ready():
            return _mark_nav_captcha(outcome)
        if _ax_find_text("书架"):
            break
        if not (_ax_press_text("返回按钮") or _ax_press_text("返回")):
            break
        time.sleep(1.0)
    _ax_press_text("书架")
    time.sleep(1.0)
    if _captcha_dialog_ready():
        return _mark_nav_captcha(outcome)

    if not account_name:
        if not reopen_accounts_page():
            return False
        reached = _open_any_group_account()
    else:
        if not _ax_press_text("搜索书城"):
            print("[weread-ui] helper 未找到搜索书城，尝试公众号分组兜底",
                  flush=True)
            reached = _open_any_group_account_from_home()
        elif not _ax_fill_search(account_name):
            print(f"[weread-ui] helper 搜索「{account_name}」失败，"
                  "尝试公众号分组兜底", flush=True)
            reached = _open_any_group_account_from_home()
        else:
            time.sleep(2.5)
            if _captcha_dialog_ready():
                return _mark_nav_captcha(outcome)
            _ax_press_text("公众号")
            time.sleep(1.5)
            reached = _open_search_result_account(account_name)
            if not reached:
                reached = _open_any_group_account_from_home()

    if not reached:
        return False
    if _captcha_dialog_ready():
        return _mark_nav_captcha(outcome)
    deadline = time.time() + CAPTCHA_WAIT
    while time.time() < deadline:
        if _captcha_dialog_ready():
            return _mark_nav_captcha(outcome)
        time.sleep(0.8)
    if trigger_verification_entry(account_name=account_name):
        return _mark_nav_captcha(outcome)
    if outcome is not None:
        outcome.update(navigation_ok=True, page_reached=True,
                       reason="navigated")
    print("[weread-ui] helper 导航完成，未检测到校验弹窗", flush=True)
    return False


def _mark_nav_captcha(outcome):
    if outcome is not None:
        outcome["captcha_seen"] = True
    return True


def _navigate(client, account_name, outcome=None):
    app = client.app
    # 后台模式不激活窗口：AXPress 对后台窗口有效，不打断用户当前操作
    if not BACKGROUND_UI:
        app.activateWithOptions_(1)
        time.sleep(1.0)

    # 恢复阶段：连点「返回按钮」清掉所有子页面（每按一次重新查询，避免引用过期）
    # 不同页面的返回描述不同：搜索页是「返回按钮」，账号页是「返回」
    # 恢复阶段：先回到首页（书架）再导航。
    # 重启后客户端会恢复到上次页面（如文章页），必须逐级返回；
    # 返回按钮的 AX 描述不统一（返回按钮/返回），个别页面 AXPress
    # 无效，找不到按钮时用窗口左上角箭头坐标兜底按压（后台）。
    for _ in range(10):
        if _captcha_hit(client):
            return _mark_nav_captcha(outcome)
        if client.find("书架"):
            break  # 已在首页
        backs = client.find("返回按钮") or client.find("返回")
        pressed = False
        if backs:
            pressed = client.activate(backs[0])
            print("[weread-ui] 点击：返回", flush=True)
        if not pressed:
            b = _find_weread_window()
            if b is not None:
                wx, wy, ww, wh = _rect_values(b)
                pressed = client.press_at(wx + 26, wy + 60)
                if pressed:
                    print("[weread-ui] 返回：左上角坐标兜底按压", flush=True)
            if not pressed:
                break
        time.sleep(1.0)
    # 确保落在书架标签
    if _captcha_hit(client):
        return _mark_nav_captcha(outcome)
    client.press_first("书架")
    time.sleep(1.0)
    if _captcha_hit(client):
        return _mark_nav_captcha(outcome)

    if not account_name:
        bounds = _find_weread_window()
        if bounds is None:
            return False
        _fallback_click_flow(bounds, client)
        return _wait_captcha(client, try_catalog=False)

    # 搜索直达：聚焦搜索框 -> 清空 -> 粘贴 -> 回车
    if not client.press_first("搜索书城"):
        tfs = client.textfields()
        if not tfs:
            print("[weread-ui] 未找到搜索框，改用坐标兜底", flush=True)
            bounds = _find_weread_window()
            if bounds is None:
                return False
            _fallback_click_flow(bounds, client)
            return _wait_captcha(client, try_catalog=False,
                                 account_name=account_name)
        client.activate(tfs[0])
    time.sleep(1.5)
    for el in client.find("清除文本"):
        client.activate(el)
        time.sleep(0.5)
    if BACKGROUND_UI:
        # 后台搜索：直接写文本框 AXValue，回车事件投递给微信读书进程
        if not _fill_search_text(client, account_name):
            print("[weread-ui] 后台填充搜索词失败，改用坐标兜底", flush=True)
            bounds = _find_weread_window()
            if bounds is None:
                return False
            _fallback_click_flow(bounds, client)
            return _wait_captcha(client, try_catalog=False,
                                 account_name=account_name)
    else:
        _paste_text(account_name)
        print(f"[weread-ui] 已粘贴搜索词：{account_name}", flush=True)
        time.sleep(1.0)
        _post_key(KEY_RETURN)
    print("[weread-ui] 已回车搜索", flush=True)
    time.sleep(3.0)
    if _captcha_hit(client):
        return _mark_nav_captcha(outcome)

    # 切到「公众号」分类（默认「全部」不含公众号结果）
    client.press_first("公众号", wait=2.5)
    if _captcha_hit(client):
        return _mark_nav_captcha(outcome)

    # 点搜索结果里的目标公众号，并验证确实进入主页（AXPress 可能假成功）
    account_reached = _open_search_result_account(account_name)
    if not account_reached:
        print(f"[weread-ui] 未能进入「{account_name}」，"
              "改为回到公众号分组任选一个账号", flush=True)
        account_reached = _open_any_group_account_from_home()
    if not account_reached:
        print(f"[weread-ui] 目标账号及公众号分组均未确认进入，"
              "本次导航结果按失败处理", flush=True)
        return False
    if outcome is not None and _captcha_dialog_ready():
        outcome["captcha_seen"] = True

    found = _wait_captcha(client, try_catalog=True, account_name=account_name)
    if outcome is not None and not found:
        outcome.update(navigation_ok=True, page_reached=True,
                       reason="navigated")
    return found


def _captcha_prompt(client):
    """检测到校验弹窗时打印并通知，返回 True。"""
    if client.has_captcha():
        print("[weread-ui] 人机校验已弹出，请在客户端完成验证", flush=True)
        _notify("人机校验已弹出，请在微信读书完成验证")
        return True
    return False


def _screen_stuck(path):
    """截图中心区域平均亮度极低：文章页加载失败/卡死的典型表现
    （风控下进入文章页只渲染标题栏和转圈，正文全黑）。
    正常页面无论深浅色主题，中心区域平均亮度都明显高于纯黑加载页。
    """
    try:
        from PIL import Image

        img = Image.open(path).convert("L")
        w, h = img.size
        img = img.crop((int(w * 0.1), int(h * 0.15), int(w * 0.9), int(h * 0.85)))
        hist = img.histogram()
        total = sum(hist) or 1
        mean = sum(i * c for i, c in enumerate(hist)) / total
        return mean < 15
    except Exception:
        return False


def _restart_weread():
    """杀死并重新打开微信读书客户端，等待窗口就绪。

    页面卡死（黑屏转圈）时导航逃逸无效的终极手段：
    客户端重启后重新登录态仍在，重新导航即可触发数据加载/校验。
    """
    import subprocess

    _RESTARTING.set()
    try:
        return _restart_weread_locked(subprocess)
    finally:
        _RESTARTING.clear()


def _restart_weread_locked(subprocess):
    app = _find_running_app()
    if app is None:
        # 客户端没在运行：直接打开即可，无需 kill
        print("[weread-ui] 微信读书未运行，直接打开…", flush=True)
        try:
            subprocess.run(["open", "-g", "-a", WEREAD_APP_NAMES[0]],
                           check=False, timeout=10)
        except Exception as exc:
            print(f"[weread-ui] 微信读书打开失败：{exc}", flush=True)
            return False
        return _wait_weread_window(40)

    bundle = getattr(app, "bundleURL", None)
    bundle = bundle() if callable(bundle) else bundle
    # 从 DMG/临时 Translocation 路径运行时，旧实例可能不响应 kill，
    # 或 open 只是激活旧进程。优先使用已安装的稳定副本。
    installed_bundles = (
        "/Applications/微信读书.app",
        "/Applications/WeRead.app",
        os.path.expanduser("~/Applications/微信读书.app"),
        os.path.expanduser("~/Applications/WeRead.app"),
    )
    installed = next((p for p in installed_bundles if os.path.exists(p)), None)
    if installed:
        bundle = installed

    def _pid():
        pid = getattr(app, "processIdentifier", 0)
        pid = pid() if callable(pid) else pid
        try:
            return int(pid or 0)
        except (TypeError, ValueError):
            return 0

    try:
        pid = _pid()
        if pid:
            # kill 已死进程会报 "No such process"，stderr 静默
            subprocess.run(["kill", str(pid)], check=False, timeout=5,
                           stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
            time.sleep(2)
            subprocess.run(["kill", "-9", str(pid)], check=False, timeout=5,
                           stdout=subprocess.DEVNULL,
                           stderr=subprocess.DEVNULL)
    except Exception:
        pass
    time.sleep(1)
    if pid:
        deadline = time.time() + 5
        while time.time() < deadline:
            try:
                os.kill(pid, 0)
            except ProcessLookupError:
                break
            except PermissionError:
                break
            time.sleep(0.25)
        else:
            print(f"[weread-ui] 旧微信读书进程 {pid} 未退出，"
                  "不再重复 open/重启，避免假重启", flush=True)
            return False
    print("[weread-ui] 正在重新打开微信读书客户端，等待窗口就绪…", flush=True)
    try:
        if bundle is not None:
            opened = subprocess.run(["open", "-g", str(bundle)], check=False,
                                    timeout=10)
        else:
            opened = subprocess.run(["open", "-g", "-a", WEREAD_APP_NAMES[0]],
                                    check=False, timeout=10)
        if opened.returncode != 0:
            print(f"[weread-ui] open 返回 {opened.returncode}，重启失败", flush=True)
            return False
    except Exception as exc:
        print(f"[weread-ui] 微信读书重启失败：{exc}", flush=True)
        return False
    if pid and _weread_window_pid() == pid:
        print("[weread-ui] 重启后仍是旧进程，停止等待", flush=True)
        return False
    return _wait_weread_window(40)


def _wait_weread_window(timeout=40):
    """等待微信读书窗口出现并稳定。

    以 CGWindowList 为准（实测部分场景 AXWindows 查不到窗口，而
    CG 窗口列表始终可靠；截图与坐标点击都基于 CG 窗口）。
    """
    deadline = time.time() + timeout
    last_log = 0
    while time.time() < deadline:
        if _find_weread_window_number() is not None:
            time.sleep(2.0)  # 等界面稳定
            return True
        now = time.time()
        if now - last_log >= 5:
            print(f"[weread-ui] 等待窗口就绪 {int(timeout - (deadline - now))}s"
                  f"/{int(timeout)}s…", flush=True)
            last_log = now
        time.sleep(1.0)
    return False


def _recover_and_reenter(client, attempts=2):
    """从卡死页逃逸：连点「返回」回书架，重进公众号分组页触发重新加载。

    服务端风控窗口有时会在重新加载时放行（弹校验或直接出数据），
    每次重进后短暂等待校验弹窗。返回 True 表示弹窗已出现。
    """
    for _ in range(attempts):
        for _ in range(6):
            backs = client.find("返回按钮") or client.find("返回")
            if not backs:
                break
            client.activate(backs[0])
            print("[weread-ui] 恢复：点击返回", flush=True)
            time.sleep(1.0)
        client.press_first("书架", wait=1.5)
        if client.press_first("公众号", wait=3.0):
            deadline = time.time() + 15
            while time.time() < deadline:
                if _captcha_prompt(client):
                    return True
                time.sleep(1.0)
    return False


def _looks_like_article_reader():
    """当前是否为文章正文阅读页。

    正文页底部有「听」，顶部有「返回」，且没有账号主页的「已加入
    书架/更新于/阅读」。此时不能再点「阅读」（会再次打开上次文章），
    应先返回账号页。
    """
    try:
        return (bool(_ax_find_text("听"))
                and not _ax_find_text("已加入书架")
                and not _ax_find_text("更新于", prefix=True))
    except Exception:
        return False


def trigger_verification_entry(account_name=None):
    """弹窗迟迟不出现时，主动点数据重试/阅读/目标条目触发加载。

    只在能通过 AX 确认当前页面类型时操作，不使用固定屏幕比例盲点。
    返回是否检测到验证码弹窗。
    """
    if _captcha_dialog_ready():
        return True
    try:
        if _on_search_results_page() and account_name:
            print("[weread-ui] 主动触发：仍在搜索结果页，重新进入目标公众号",
                  flush=True)
            _open_search_result_account(account_name)
            time.sleep(3.0)
            if _captcha_dialog_ready():
                return True
        if _looks_like_article_reader():
            # 「阅读」打开的是上次文章，不是文章列表；再点只会停在正文。
            # 这里只返回，不做坐标盲点，等下一轮导航重新建立账号页。
            print("[weread-ui] 主动触发：当前是文章正文页，不再点「阅读」",
                  flush=True)
            return False
        # 账号主页/文章列表常见触发点；不同版本描述含空格差异，逐个兼容。
        for text, prefix in (
            ("数据加载失败，请重试", True),
            ("加载失败", True),
            ("点击重试", True),
            ("重试", False),
            ("阅 读", False),
            ("阅读", False),
        ):
            if _captcha_dialog_ready():
                return True
            if _ax_press_text(text, prefix=prefix):
                print(f"[weread-ui] 主动触发：按压「{text}」", flush=True)
                deadline = time.time() + 5.0
                while time.time() < deadline:
                    if _captcha_dialog_ready():
                        return True
                    time.sleep(0.8)
    except Exception as exc:
        print(f"[weread-ui] 主动触发入口异常（忽略，继续等待）：{exc}",
              flush=True)
    return _captcha_dialog_ready()


def _wait_captcha(client, try_catalog=True, account_name=None, _retried=False):
    """轮询等校验弹窗；未出现时依次尝试当前界面上各安全触发点。"""
    import tempfile

    deadline = time.time() + CAPTCHA_WAIT
    fd, tmp = tempfile.mkstemp(suffix=".png")
    os.close(fd)
    stuck = False
    try:
        while time.time() < deadline:
            if _captcha_prompt(client):
                return True
            if screenshot_weread(tmp) is not None and _screen_stuck(tmp):
                print("[weread-ui] 检测到页面卡死（黑屏加载中），进入恢复流程",
                      flush=True)
                stuck = True
                break
            time.sleep(0.8)
    finally:
        try:
            os.remove(tmp)
        except OSError:
            pass

    if not stuck and try_catalog:
        # 按优先级尝试界面上可触发的元素（均为只读/导航类，无破坏性）：
        # 1. 账号页数据加载失败 -> 点重试重新拉数据，风控下会触发校验
        # 2. 账号页「阅 读」按钮 -> 进入文章列表页
        # 3. 文章页目录按钮 -> 打开目录抽屉
        for desc, wait in (
            ("数据加载失败，请重试", 3.0),
            ("阅 读", 3.0),
            ("目录", 2.5),
            ("章节和标记", 2.5),
        ):
            if client.press_first(desc, wait=wait):
                deadline = time.time() + 2.0
                while time.time() < deadline:
                    if _captcha_prompt(client):
                        return True
                    time.sleep(0.6)
        else:
            bounds = _find_weread_window()
            if bounds is not None:
                win_x, win_y, win_w, win_h = _rect_values(bounds)
                _post_click(win_x + win_w * 0.13, win_y + win_h * 0.97)
                print("[weread-ui] 兜底点击：文章页左下角☰按钮", flush=True)
                time.sleep(2.5)

    if _captcha_prompt(client):
        return True
    # 黑屏卡死：导航逃逸大概率无效，直接重启微信读书客户端再走一遍导航
    if stuck and not _retried and _find_weread_window_number(True) is not None:
        if _restart_weread():
            client = _ensure_client()
            if client is not None:
                if account_name:
                    return _navigate(client, account_name)
                return _wait_captcha(client, try_catalog=try_catalog,
                                     _retried=True)
    # 页面卡死/导航未触发校验：逃出卡死页，重进公众号分组页重新加载
    if _recover_and_reenter(client):
        return True
    print("[weread-ui] 导航完成，未检测到校验弹窗（可能无需校验）", flush=True)
    return False


def navigate_async(account_name=None):
    """后台线程执行自动导航，不阻塞调用方。"""
    thread = threading.Thread(
        target=navigate_to_verification, args=(account_name,), daemon=True
    )
    thread.start()
    print("[weread-ui] 导航线程已启动", flush=True)
    return thread


def reopen_accounts_page(client=None):
    """回到书架并重新进入公众号分组页，触发数据重新加载。

    必须先用 AX 确认确实回到了「书架」首页，才允许点「公众号」；
    回不去就重启客户端后再试。禁止在文章/账号页按固定比例点坐标，
    否则会点进正文（曾把蓝色配图误当弹窗并陷入假通过循环）。
    """
    for attempt in range(6):
        if _at_home_ax(timeout=2.0):
            break
        press = _ax_press_text_ex("返回按钮")
        if press and press.get("ok"):
            print("[weread-ui] 复核：后台按压「返回按钮」", flush=True)
        else:
            error = (press or {}).get("error", "辅助进程无响应")
            # 窗口不存在/尚未水合/辅助进程异常时，旧 CG 坐标可能来自
            # 已消失的窗口。禁止继续盲点，更不要因此反复重启客户端。
            if press is None or error in {
                "no AX window", "weread process not found",
                "weread window not found",
            }:
                print(f"[weread-ui] 复核：微信读书窗口不可操作（{error}），"
                      "停止点击，等待下一轮重试", flush=True)
                return False
            bounds = _find_weread_window()
            if bounds is None:
                print("[weread-ui] 复核：CG 窗口已消失，停止点击", flush=True)
                return False
            win_x, win_y, win_w, _ = _rect_values(bounds)
            if not _ax_click(win_x + 16, win_y + 62):
                print("[weread-ui] 复核：返回按钮点击未被 AX 接受，"
                      "停止本轮盲点", flush=True)
                return False
            print("[weread-ui] 复核：点击左上角返回箭头", flush=True)
        time.sleep(1.3)

    if not _at_home_ax(timeout=4.0):
        # 读取最后一次 AX 错误，区分“不在首页”和“窗口根本不可读”。
        home_probe = _ax_call("find_text", "书架")
        probe_error = (home_probe or {}).get("error")
        if home_probe is None or probe_error in {
            "no AX window", "weread process not found",
            "weread window not found",
        }:
            print(f"[weread-ui] 复核：无法读取书架状态（{probe_error or '辅助进程无响应'}），"
                  "停止重启，等待窗口恢复", flush=True)
            return False
        if _find_weread_window_number(True) is None:
            print("[weread-ui] 复核：窗口最小化，停止盲点/重启；"
                  "保持最小化，等待下次可见后复核", flush=True)
            return False
        print("[weread-ui] 复核：未能返回书架，重启微信读书后重试",
              flush=True)
        try:
            _restart_weread()
        except Exception as exc:
            print(f"[weread-ui] 复核重启失败：{exc}", flush=True)
            return False
        if not _at_home_ax(timeout=15.0):
            print("[weread-ui] 复核：重启后仍未确认书架首页，停止盲点",
                  flush=True)
            return False

    time.sleep(1.0)
    if _ax_press_text("公众号") or _ax_press_text("公众号", prefix=True):
        print("[weread-ui] 复核：已进入公众号分组", flush=True)
        time.sleep(3.0)
        return True

    # AX 找不到分组卡片时，只有在已确认书架首页的前提下才允许视觉定位；
    # 不再使用任何固定坐标兜底。
    pt = _llm_locate("书架页面里名为「公众号」的分组卡片")
    if pt is not None:
        _ax_click(*pt)
        print("[weread-ui] 复核：视觉定位点击「公众号」分组", flush=True)
        time.sleep(3.0)
        return True
    print("[weread-ui] 复核：未找到「公众号」分组，未点击", flush=True)
    return False


# ---------------- 校验弹窗确认按钮钩子 ----------------
# 供外部扩展逻辑使用：检测「确定」按钮是否存在 / 点击「确定」按钮。
# 图片选择部分仍由人工完成（或你自行实现的识别逻辑），这里只提供按钮级钩子。

def _find_in_subtree(root, desc, exact=True):
    """在指定元素子树内按 AXDescription 查找。"""
    stack = [root]
    while stack:
        el = stack.pop()
        d = _attr(el, "AXDescription") or ""
        if (d == desc) if exact else (desc in d):
            return el
        stack.extend(_attr(el, "AXChildren") or [])
    return None


def _ensure_client(client=None):
    if client is not None:
        return client
    app = _find_running_app()
    if app is None:
        return None
    return AxClient(app)


def get_confirm_button(client=None):
    """返回校验弹窗内「确定」按钮的 AX 元素；弹窗不存在或没找到时返回 None。"""
    client = _ensure_client(client)
    if client is None:
        return None
    for cap in client.find("Captcha", exact=False):
        btn = _find_in_subtree(cap, "确定")
        if btn is not None:
            return btn
    return None


def confirm_button_exists(client=None):
    """校验弹窗及其「确定」按钮是否存在。"""
    return get_confirm_button(client) is not None


def click_confirm_button(client=None):
    """点击校验弹窗内的「确定」按钮。存在并点击成功返回 True。"""
    client = _ensure_client(client)
    if client is None:
        return False
    btn = get_confirm_button(client)
    if btn is None:
        return False
    ok = client.activate(btn)
    print(f"[weread-ui] 点击：校验弹窗「确定」{'' if ok else '（失败）'}", flush=True)
    if ok:
        time.sleep(1.0)
    return ok
