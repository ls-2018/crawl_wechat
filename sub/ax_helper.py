# -*- coding: utf-8 -*-
"""AX 辅助进程入口：由 app 二进制 exec 启动（`微信公众号 -c <bootstrap>`）。

爬虫的 multiprocessing spawn 子进程里 AX 全部报 InvalidUIElement（-25204），
但用 app 二进制（Contents/MacOS/微信公众号，已签名且被授予辅助功能权限）
直接 exec 出来的进程 AX 完全可用（实测 trusted=True、可遍历窗口树）。

所有微信读书 UI 操作必须后台化（不动光标、不抢焦点），因此点击/填词
统一委托给本辅助进程执行 AXPress / AXValue 写入：
  press_at x y     找包含屏幕坐标 (x,y) 的最小元素并 AXPress
  fill_search text 找第一个文本框写 AXValue 并回车提交
输出 JSON 单行结果到 stdout，主进程解析。
"""
import json
import sys
import time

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
    CGEventCreateMouseEvent,
    CGEventCreateKeyboardEvent,
    CGEventGetLocation,
    CGEventPostToPid,
    CGEventSetFlags,
    kCGEventLeftMouseDown,
    kCGEventLeftMouseUp,
    kCGEventMouseMoved,
    kCGMouseButtonLeft,
    CGWindowListCopyWindowInfo,
    kCGNullWindowID,
    kCGWindowBounds,
    kCGWindowLayer,
    kCGWindowListOptionOnScreenOnly,
    kCGWindowOwnerName,
    kCGWindowOwnerPID,
)

WEREAD_APP_NAMES = ("微信读书", "WeRead")
KEY_RETURN = 36
FILL_ATTEMPTS = 3  # 填词 → 回车 → 回读校验 的最大轮数


def _weread_pid():
    # 必须包含最小化/不在当前 Space 的窗口：OnScreenOnly 会把它们
    # 全部过滤掉，导致主程序误判“微信读书未运行”。
    wins = CGWindowListCopyWindowInfo(0, kCGNullWindowID)
    for info in wins or []:
        if info.get(kCGWindowOwnerName, "") not in WEREAD_APP_NAMES:
            continue
        if info.get(kCGWindowLayer) != 0:
            continue
        bounds = info.get(kCGWindowBounds)
        if not bounds:
            continue
        try:
            w, h = bounds.size.width, bounds.size.height
        except AttributeError:
            w, h = bounds["Width"], bounds["Height"]
        if w > 200 and h > 300:
            return info.get(kCGWindowOwnerPID)
    return None


def _attr(el, name):
    err, val = AXUIElementCopyAttributeValue(el, name, None)
    return None if err != 0 else val


def _frame(el):
    err, pos = AXUIElementCopyAttributeValue(el, "AXPosition", None)
    err2, size = AXUIElementCopyAttributeValue(el, "AXSize", None)
    if err or err2:
        return None
    ok1, pt = AXValueGetValue(pos, kAXValueCGPointType, None)
    ok2, sz = AXValueGetValue(size, kAXValueCGSizeType, None)
    if not (ok1 and ok2):
        return None
    return pt.x, pt.y, sz.width, sz.height


def _ax():
    pid = _weread_pid()
    if pid is None:
        return None, None
    return AXUIElementCreateApplication(pid), pid


def _largest_window(wins):
    """选择面积最大的主窗口，避开 Catalyst 的 500×500 隐藏辅助窗。"""
    best, best_area = None, 0
    for win in wins or []:
        frame = _frame(win)
        if not frame:
            continue
        _, _, width, height = frame
        if width < 600 or height < 500:
            continue
        area = width * height
        if area > best_area:
            best, best_area = win, area
    if best is None and wins:
        best = wins[0]
    return best


def _window(ax):
    # 查询/AXPress 不自动取消最小化：最小化时 AX 树通常仍可用，
    # 自动恢复会打扰用户当前桌面。只有 op_ensure_window（真实鼠标
    # 点击前的兜底）才显式取消最小化。
    wins = _attr(ax, "AXWindows") or []
    return _largest_window(wins)


def op_ensure_window():
    """供必须使用真实鼠标的场景恢复可见窗口；不激活、不抢前台焦点。"""
    ax, pid = _ax()
    if ax is None:
        return {"ok": False, "error": "weread process not found"}
    wins = _attr(ax, "AXWindows") or []
    if not wins:
        return {"ok": False, "error": "no AX window"}
    win = _largest_window(wins)
    minimized = bool(_attr(win, "AXMinimized"))
    restored = False
    if minimized:
        err = AXUIElementSetAttributeValue(win, "AXMinimized", False)
        if err != 0:
            return {"ok": False, "error": f"deminiaturize failed: {err}"}
        restored = True
        time.sleep(1.2)
    frame = _frame(win)
    return {
        "ok": True, "pid": pid, "restored": restored,
        "minimized": bool(_attr(win, "AXMinimized")), "frame": frame,
    }


def _actions(el):
    """元素支持的动作名列表（必须用 AXUIElementCopyActionNames 读取）。

    不能用 AXUIElementCopyAttributeValue(el, "AXActions") 判断：那样读不到
    动作名，会把所有元素误判成「不支持 AXPress」，导致每次后台按压都
    失败并回退到全局鼠标点击。
    """
    err, names = AXUIElementCopyActionNames(el, None)
    return list(names or []) if err == 0 else []


def _press(el):
    if "AXPress" not in _actions(el):
        return -1
    return AXUIElementPerformAction(el, "AXPress")


def op_ping():
    return {"ok": bool(AXIsProcessTrusted())}


def _element_info(el):
    f = _frame(el)
    return {
        "role": _attr(el, "AXRole"),
        "desc": _attr(el, "AXDescription"),
        "title": _attr(el, "AXTitle"),
        "value": str(_attr(el, "AXValue"))[:120],
        "selected": _attr(el, "AXSelected"),
        "frame": [round(float(v), 1) for v in f] if f else None,
        "actions": [a.replace("\n", " ")[:40] for a in _actions(el)],
    }


def op_inspect_at(x, y):
    """只读：列出包含屏幕坐标的 AX 元素链（从大到小），不执行点击。"""
    ax, _ = _ax()
    if ax is None:
        return {"ok": False, "error": "weread process not found"}
    win = _window(ax)
    if win is None:
        return {"ok": False, "error": "no AX window"}
    chain = []
    stack = [(win, 0)]
    while stack:
        el, depth = stack.pop()
        f = _frame(el) if el is not None else None
        if f:
            fx, fy, fw, fh = f
            if fw > 0 and fh > 0 and fx <= x <= fx + fw and fy <= y <= fy + fh:
                info = _element_info(el)
                info["depth"] = depth
                chain.append((fw * fh, info))
        for child in (_attr(el, "AXChildren") or [] if el is not None else []):
            stack.append((child, depth + 1))
    chain.sort(key=lambda item: item[0], reverse=True)
    return {"ok": True, "x": x, "y": y,
            "elements": [info for _, info in chain[-18:]]}


def op_pid_click(x, y):
    """只向微信读书 pid 投递鼠标点击，不移动/恢复系统光标和窗口。

    用于验证 Catalyst 内嵌验证码能否接受定向事件；调用方必须通过
    截图确认是否真的选中，不能把“事件已发送”当作成功。
    """
    _, pid = _ax()
    if not pid:
        return {"ok": False, "error": "weread process not found"}
    orig = CGEventGetLocation(None)
    moved = CGEventCreateMouseEvent(
        None, kCGEventMouseMoved, (x, y), kCGMouseButtonLeft
    )
    CGEventPostToPid(pid, moved)
    time.sleep(0.35)
    down = CGEventCreateMouseEvent(
        None, kCGEventLeftMouseDown, (x, y), kCGMouseButtonLeft
    )
    CGEventPostToPid(pid, down)
    time.sleep(0.08)
    up = CGEventCreateMouseEvent(
        None, kCGEventLeftMouseUp, (x, y), kCGMouseButtonLeft
    )
    CGEventPostToPid(pid, up)
    time.sleep(0.1)
    back = CGEventCreateMouseEvent(
        None, kCGEventMouseMoved, (orig.x, orig.y), kCGMouseButtonLeft
    )
    CGEventPostToPid(pid, back)
    return {"ok": True, "pid": pid, "x": x, "y": y}


def op_press_at(x, y):
    """按压包含屏幕坐标的最小 AX 元素（后台，不动光标）。"""
    ax, _ = _ax()
    if ax is None:
        return {"ok": False, "error": "weread window not found"}
    win = _window(ax)
    if win is None:
        return {"ok": False, "error": "no AX window"}
    best, best_area = None, None
    stack = [win]
    while stack:
        el = stack.pop()
        f = _frame(el) if el is not None else None
        if f:
            fx, fy, fw, fh = f
            if fw > 0 and fh > 0 and fx <= x <= fx + fw and fy <= y <= fy + fh:
                area = fw * fh
                if best is None or area < best_area:
                    best, best_area = el, area
        stack.extend(_attr(el, "AXChildren") or [] if el is not None else [])
    if best is None:
        return {"ok": False, "error": "no element at point"}
    return {"ok": _press(best) == 0}


def _find_textfield(ax, wait_rounds=3):
    """找窗口里第一个 AXTextField；每轮重新遍历（回车后页面切换，旧引用失效）。

    客户端刚重启时 webview 可能还没水合出文本框（实测首次遍历为空），
    找不到时等 2s 再找，最多 wait_rounds 轮。
    """
    for _ in range(wait_rounds):
        win = _window(ax)
        if win is not None:
            stack, field = [win], None
            while stack and field is None:
                el = stack.pop()
                if el is not None:
                    if (_attr(el, "AXRole") or "") == "AXTextField":
                        field = el
                    stack.extend(_attr(el, "AXChildren") or [])
            if field is not None:
                return field
        time.sleep(2.0)
    return None


def _submit(field, pid):
    """提交搜索：元素支持 AXConfirm 就直接确认，否则把回车定向投递给微信读书 pid。"""
    if "AXConfirm" in _actions(field):
        AXUIElementPerformAction(field, "AXConfirm")
        return "AXConfirm"
    for down in (True, False):
        CGEventPostToPid(pid, CGEventCreateKeyboardEvent(None, KEY_RETURN, down))
        time.sleep(0.05)
    return "pid-return"


def op_fill_search(text):
    """写搜索框的值并提交（后台，不动光标不抢焦点），提交后回读校验。

    实测：客户端刚重启恢复出的书架首页上，AXValue 写入后立即回读是
    一致的，但页面内部并没有收到这个词——回车提交的是空查询，微信读书
    用随机推荐词顶替（「不想理想的妻子」「大明王朝1566」…），且与等待
    时间无关（等 38s 仍失败）。此时页面已落到搜索页，在搜索页上再填
    一次即可生效。所以以「回车后文本框的值仍等于搜索词」为成功标准，
    不一致就重填，最多 FILL_ATTEMPTS 轮。
    """
    ax, pid = _ax()
    if ax is None:
        return {"ok": False, "error": "weread window not found"}
    last = None
    for attempt in range(1, FILL_ATTEMPTS + 1):
        field = _find_textfield(ax)
        if field is None:
            return {"ok": False, "error": "no textfield"}
        if AXUIElementSetAttributeValue(field, "AXValue", text) != 0:
            return {"ok": False, "error": "set AXValue failed"}
        time.sleep(0.5)
        if _attr(field, "AXValue") != text:
            return {"ok": False, "error": "value not taken"}
        how = _submit(field, pid)
        time.sleep(1.5)
        # 页面可能已切换，必须重新查找文本框再读
        field = _find_textfield(ax, wait_rounds=1)
        last = _attr(field, "AXValue") if field is not None else None
        if last == text:
            return {"ok": True, "confirm": how, "attempts": attempt}
        time.sleep(1.0)
    return {"ok": False, "error": f"search not applied (last value {last!r})"}


def op_press_text(text, prefix="0", contains=""):
    """按文字找元素并后台 AXPress（不动光标不抢焦点）。

    微信读书页面加载完成后，AX 树里的控件带有可读的 AXDescription /
    AXTitle（如「返回按钮」「公众号」「架构师社区 公众号」），按文字
    匹配比按坐标找「包含该点的最小元素」可靠——坐标法会落到没有
    AXPress 动作的外层容器上。prefix="1" 时按前缀匹配，并要求元素
    自带 AXPress；contains 非空时描述还必须包含该词（账号名恰好是
    某本书名前缀时，避免按到书）。按文档顺序取第一个命中项。
    """
    ax, _ = _ax()
    if ax is None:
        return {"ok": False, "error": "weread window not found"}
    win = _window(ax)
    if win is None:
        # 必须与“窗口存在但没有该文字”区分；否则上层会把窗口未水合
        # 误判成找不到返回按钮，继续按旧坐标盲点。
        return {"ok": False, "error": "no AX window"}
    hit = []

    def _walk(el, depth):
        if el is None or depth > 25 or hit:
            return
        for name in ("AXDescription", "AXTitle"):
            value = _attr(el, name)
            if not isinstance(value, str) or not value:
                continue
            matched = value.startswith(text) if prefix == "1" else value == text
            if (matched and (not contains or contains in value)
                    and "AXPress" in _actions(el)):
                hit.append((value, el))
                return
        for child in (_attr(el, "AXChildren") or []):
            _walk(child, depth + 1)

    _walk(win, 0)
    if not hit:
        return {"ok": False, "error": "not found"}
    value, el = hit[0]
    frame = _frame(el)
    extra = {"match": value}
    if frame:
        extra["frame"] = [round(float(v), 1) for v in frame]
    err = AXUIElementPerformAction(el, "AXPress")
    if err != 0:
        return {"ok": False, "error": f"AXPress failed: {err}", **extra}
    return {"ok": True, **extra}


def op_find_text(text, prefix="0", contains=""):
    """按文字查元素是否存在（不按压）。

    与 op_press_text 的区别：不要求元素自带 AXPress，只判断存在性。
    用于确定性状态判定（如书架首页的「书架」标签、「已关注」字样），
    避免为此调用视觉模型。匹配规则同 op_press_text。
    """
    ax, _ = _ax()
    if ax is None:
        return {"ok": False, "error": "weread window not found"}
    win = _window(ax)
    if win is None:
        return {"ok": False, "error": "no AX window"}
    hit = []

    def _walk(el, depth):
        if el is None or depth > 25 or hit:
            return
        for name in ("AXDescription", "AXTitle"):
            value = _attr(el, name)
            if not isinstance(value, str) or not value:
                continue
            matched = value.startswith(text) if prefix == "1" else value == text
            if matched and (not contains or contains in value):
                hit.append(value)
                return
        for child in (_attr(el, "AXChildren") or []):
            _walk(child, depth + 1)

    _walk(win, 0)
    if not hit:
        return {"ok": False, "error": "not found"}
    return {"ok": True, "match": hit[0]}


_GROUP_CONTROL_NAMES = {
    "返回", "返回按钮", "书架", "公众号", "选择", "修改分组",
    "搜索", "搜索书城", "更多", "确定", "取消", "关闭",
}


def _group_account_name(value):
    """只接受公众号网格里的账号按钮名称，不把通用控件当账号。"""
    if not isinstance(value, str):
        return None
    name = value.strip()
    if (not name or len(name) > 80 or name in _GROUP_CONTROL_NAMES
            or name.startswith(("返回", "搜索", "修改分组", "选择"))):
        return None
    if any(token in name for token in (
            "数据加载失败", "点击重试", "阅 读", "已加入书架", "更新于")):
        return None
    return name


def op_open_first_group_account(dry_run="0"):
    """在公众号分组网格中打开第一个账号；dry_run=1 只枚举不点击。

    网格按钮的实测尺寸约 120x222，且必须同时存在「修改分组」和
    「公众号」标题，防止在书架/搜索结果/文章页误用。
    """
    ax, _ = _ax()
    if ax is None:
        return {"ok": False, "error": "weread window not found"}
    win = _window(ax)
    if win is None:
        return {"ok": False, "error": "no AX window"}

    texts = set()
    candidates = []

    def _walk(el, depth):
        if el is None or depth > 28:
            return
        role = _attr(el, "AXRole") or ""
        values = []
        for attr_name in ("AXDescription", "AXTitle"):
            value = _attr(el, attr_name)
            if isinstance(value, str) and value.strip():
                values.append(value.strip())
                texts.add(value.strip())
        name = next((n for n in values if _group_account_name(n)), None)
        frame = _frame(el) if name else None
        if (name and role == "AXButton" and frame
                and "AXPress" in _actions(el)):
            x, y, w, h = frame
            # 公众号封面卡片：明显高于普通顶部/底部工具栏按钮。
            if 70 <= w <= 240 and 130 <= h <= 320 and y > 140:
                candidates.append({
                    "name": name, "el": el,
                    "frame": [round(float(v), 1) for v in frame],
                })
        for child in (_attr(el, "AXChildren") or []):
            _walk(child, depth + 1)

    _walk(win, 0)
    if "修改分组" not in texts or "公众号" not in texts:
        return {"ok": False, "error": "not_in_mp_group",
                "saw_modify_group": "修改分组" in texts}
    if not candidates:
        return {"ok": False, "error": "no_group_account"}
    # 中文网格按行排列；先取最上面一行，再取最左一列。
    candidates.sort(key=lambda c: (c["frame"][1], c["frame"][0]))
    chosen = candidates[0]
    result = {"ok": True, "name": chosen["name"],
              "frame": chosen["frame"], "candidates": len(candidates)}
    if str(dry_run) == "1":
        result["dry_run"] = True
        return result
    err = AXUIElementPerformAction(chosen["el"], "AXPress")
    if err != 0:
        return {"ok": False, "error": f"AXPress failed: {err}",
                **{k: v for k, v in result.items() if k != "ok"}}
    result["pressed"] = True
    return result


OPS = {
    "ping": op_ping,
    "open_first_group_account": op_open_first_group_account,
    "ensure_window": op_ensure_window,
    "press_at": op_press_at,
    "inspect_at": op_inspect_at,
    "pid_click": op_pid_click,
    "press_text": op_press_text,
    "find_text": op_find_text,
    "fill_search": op_fill_search,
}


def main(argv):
    try:
        op = argv[0]
        result = OPS[op](*argv[1:]) if op == "fill_search" else OPS[op](
            *(float(a) if op in ("press_at", "inspect_at", "pid_click") else a
              for a in argv[1:])
        )
    except Exception as exc:
        result = {"ok": False, "error": f"{type(exc).__name__}: {exc}"}
    print(json.dumps(result, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main(sys.argv[1:])
