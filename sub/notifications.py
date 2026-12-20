"""统一的 macOS 系统通知入口。

所有业务代码都应调用 :func:`notify`，不要直接拼 ``osascript display
notification``。原因：

* ``osascript`` 发出的通知归属系统脚本进程，通知中心里显示的是通用脚本
  图标，而不是本 App 的罗小黑图标；
* 通过 ``UNUserNotificationCenter`` 发送时，通知归属当前已签名的 App
  bundle（``org.pythonmac.unspecified.微信公众号``），系统会自动使用
  bundle 内的 ``AppIcon.icns``。

若 UserNotifications 框架或 PyObjC 绑定不可用，则回退到 osascript，
保证通知至少能送达（图标可能仍是系统通用图标）。
"""

from __future__ import annotations

import subprocess
import threading
import time
import uuid

_lock = threading.Lock()
_center = None
_delegate = None
_app = None
_native_state = 0  # 0=未初始化, 1=可用, -1=不可用


def _to_text(value) -> str:
    if value is None:
        return ""
    return str(value)


def _osascript_escape(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"')


def _send_osascript(title: str, subtitle: str, message: str) -> None:
    parts = [f'display notification "{_osascript_escape(message)}"']
    if title:
        parts.append(f'with title "{_osascript_escape(title)}"')
    if subtitle:
        parts.append(f'subtitle "{_osascript_escape(subtitle)}"')
    script = " ".join(parts)
    try:
        subprocess.run(
            ["osascript", "-e", script],
            check=False,
            timeout=5,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
    except Exception:
        # 通知是辅助能力，任何失败都不应影响主业务流程。
        pass


def _ensure_ns_application():
    """在 GUI/主进程中准备 NSApplication，避免 UN 框架判定进程不是 App。

    爬虫等 multiprocessing 子进程的主线程也可能直接发通知；AppKit 只能在
    主线程初始化，后台线程不主动创建，避免引入跨线程 AppKit 行为。
    """
    global _app
    if _app is not None:
        return _app
    if threading.current_thread() is not threading.main_thread():
        return None
    try:
        import AppKit

        app = AppKit.NSApplication.sharedApplication()
        try:
            app.setActivationPolicy_(
                AppKit.NSApplicationActivationPolicyAccessory
            )
        except Exception:
            pass
        _app = app
    except Exception:
        _app = None
    return _app


def _load_native_center():
    """惰性初始化 UNUserNotificationCenter；不可用时返回 None。"""
    global _center, _delegate, _native_state
    if _native_state != 0:
        return _center if _native_state == 1 else None

    with _lock:
        if _native_state != 0:
            return _center if _native_state == 1 else None
        try:
            _ensure_ns_application()
            import UserNotifications as UN
            from Foundation import NSObject

            class _AppNotificationDelegate(NSObject):
                # App 处于前台/悬浮球活跃时也允许横幅与声音。
                def userNotificationCenter_willPresentNotification_withCompletionHandler_(
                    self, center, notification, completion_handler
                ):
                    try:
                        completion_handler(
                            UN.UNNotificationPresentationOptionBanner
                            | UN.UNNotificationPresentationOptionSound
                        )
                    except Exception:
                        try:
                            completion_handler(
                                UN.UNNotificationPresentationOptionList
                                | UN.UNNotificationPresentationOptionBanner
                            )
                        except Exception:
                            completion_handler(0)

            center = UN.UNUserNotificationCenter.currentNotificationCenter()
            delegate = _AppNotificationDelegate.alloc().init()
            center.setDelegate_(delegate)
            _center = center
            _delegate = delegate  # 系统只持弱引用，模块级必须保活。
            _native_state = 1
        except Exception as exc:  # 绑定缺失/框架异常时走 osascript 兜底。
            print(f"[notify] UserNotifications 不可用，回退 osascript：{exc}", flush=True)
            _native_state = -1
            _center = None
            _delegate = None
        return _center


def _send_native(center, title: str, subtitle: str, message: str) -> None:
    import UserNotifications as UN

    content = UN.UNMutableNotificationContent.alloc().init()
    if title:
        content.setTitle_(title)
    if subtitle:
        content.setSubtitle_(subtitle)
    # UNNotificationContent 的 body 不能为空；没有正文时用标题兜底。
    content.setBody_(message or title or "微信公众号")
    try:
        content.setSound_(UN.UNNotificationSound.defaultSound())
    except Exception:
        pass

    identifier = f"wxmp-{int(time.time() * 1000)}-{uuid.uuid4().hex[:8]}"
    request = UN.UNNotificationRequest.requestWithIdentifier_content_trigger_(
        identifier, content, None
    )

    def _add_completion(error):
        if error is not None:
            _send_osascript(title, subtitle, message)

    center.addNotificationRequest_withCompletionHandler_(request, _add_completion)


def notify(title: str = "", message: str = "", subtitle: str = "") -> None:
    """发送一条 macOS 通知（标题/副标题/正文均为可选字符串）。"""
    title = _to_text(title).strip()
    subtitle = _to_text(subtitle).strip()
    message = _to_text(message).strip()
    if not (title or subtitle or message):
        return

    center = _load_native_center()
    if center is None:
        _send_osascript(title, subtitle, message)
        return

    try:
        import UserNotifications as UN

        options = UN.UNAuthorizationOptionAlert | UN.UNAuthorizationOptionSound

        def _authorization_completion(granted, error):
            if granted:
                try:
                    _send_native(center, title, subtitle, message)
                except Exception:
                    _send_osascript(title, subtitle, message)
            else:
                # 用户拒绝原生通知（或授权失败）时保留原有 osascript 通道。
                _send_osascript(title, subtitle, message)

        center.requestAuthorizationWithOptions_completionHandler_(
            options, _authorization_completion
        )
    except Exception:
        _send_osascript(title, subtitle, message)


def prewarm() -> None:
    """在主 GUI 进程启动时提前申请通知权限。

    授权按 Bundle ID 全局生效；主悬浮球进程先完成申请后，爬虫/Web 等
    multiprocessing 子进程即可直接投递原生通知。
    """
    try:
        center = _load_native_center()
        if center is None:
            return
        import UserNotifications as UN

        options = UN.UNAuthorizationOptionAlert | UN.UNAuthorizationOptionSound
        center.requestAuthorizationWithOptions_completionHandler_(
            options, lambda granted, error: None
        )
    except Exception:
        pass
