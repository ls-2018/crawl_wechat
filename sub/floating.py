import json
import math
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from urllib import error as urlerror
from urllib import request as urlrequest

import objc
from AppKit import (
    NSAffineTransform,
    NSAlert,
    NSAlertFirstButtonReturn,
    NSAlertSecondButtonReturn,
    NSAlertThirdButtonReturn,
    NSApplication,
    NSApplicationActivationPolicyAccessory,
    NSBackingStoreBuffered,
    NSBezierPath,
    NSColor,
    NSCompositingOperationSourceOver,
    NSFont,
    NSFontAttributeName,
    NSForegroundColorAttributeName,
    NSGradient,
    NSGraphicsContext,
    NSImage,
    NSLineCapStyleRound,
    NSLineJoinStyleRound,
    NSMakePoint,
    NSMakeRect,
    NSMakeSize,
    NSMenu,
    NSMenuItem,
    NSEvent,
    NSScreen,
    NSShadow,
    NSShadowAttributeName,
    NSTrackingActiveAlways,
    NSTrackingArea,
    NSTrackingInVisibleRect,
    NSTrackingMouseEnteredAndExited,
    NSTrackingMouseMoved,
    NSView,
    NSViewHeightSizable,
    NSViewWidthSizable,
    NSWarningAlertStyle,
    NSWindow,
)
from Foundation import NSString, NSTimer

COLLAPSED = 144
EXPANDED_W = 360
EXPANDED_H = 300
PET_SIZE = 118
PET_FRAMES = 12
PET_FRAME_SECONDS = 0.08
ORBIT_RADIUS = 87
ICON_HIT = 23


def _notify(title, subtitle, message):
    try:
        from sub import notifications

        notifications.notify(title=title, subtitle=subtitle, message=message)
    except Exception as exc:
        print(f"[floating] 通知发送失败：{exc}", flush=True)


def _format_bytes(value):
    try:
        size = float(value or 0)
    except (TypeError, ValueError):
        size = 0.0
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if size < 1024.0 or unit == "TB":
            return f"{int(size)} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024.0
    return f"{size:.1f} TB"


def _cleanup_progress_text(progress):
    progress = progress or {}
    phase = progress.get("phase")
    if phase == "scan_images":
        total = int(progress.get("accounts_total") or 0)
        done = int(progress.get("accounts_done") or 0)
        return f"扫描图片依赖 {done}/{total} 个公众号" if total else "正在扫描图片依赖…"
    if phase == "scan_html":
        return "正在核对已读文章 HTML…"
    total = int(progress.get("total") or 0)
    if total:
        text = f"移动缓存文件 {int(progress.get('done') or 0)}/{total}"
        failed = int(progress.get("failed_files") or 0)
        if failed:
            text += f" · 失败 {failed}"
        return text
    moved = int(progress.get("moved_files") or 0)
    if moved:
        return f"已移动 {moved} 个文件 · {_format_bytes(progress.get('moved_bytes') or 0)}"
    return "正在清理文章缓存…"


def _offline_progress_text(progress):
    progress = progress or {}
    phase = progress.get("phase")
    if phase == "scanning":
        scanned = int(progress.get("scanned") or 0)
        return f"离线扫描本地缓存 · {scanned} 篇"
    total = int(progress.get("total") or 0)
    done = int(progress.get("done") or 0)
    if total:
        text = f"离线下载 {done}/{total}"
        failed = int(progress.get("failed") or 0)
        if failed:
            text += f" · 失败 {failed}"
        return text
    return "离线下载准备中…"


def _ai_progress_text(progress):
    progress = progress or {}
    phase = progress.get("phase")
    if phase == "llm":
        batch_done = int(progress.get("batch_done") or 0)
        batch_total = int(progress.get("batch_total") or 0)
        selected = int(progress.get("llm_selected") or 0)
        scanned = int(progress.get("scanned") or 0)
        scan_total = int(progress.get("scan_total") or 0)
        scan_text = f"{scanned}/{scan_total}" if scan_total else str(scanned)
        if batch_total:
            return (
                f"AI 分片 {batch_done}/{batch_total} · 候选 {selected}"
                f" · 扫描 {scan_text}"
            )
        if scanned:
            return f"AI 识别中 · 已扫描 {scan_text} 篇"
        return "AI 识别候选中…"
    if phase == "db_batch":
        return f"写入标签与已读状态 · 候选 {int(progress.get('llm_selected') or 0)}"
    return "准备 AI 候选文章…"


class FloatingView(NSView):
    def initWithController_(self, controller):
        self = objc.super(FloatingView, self).init()
        if self is None:
            return None
        self.controller = controller
        self.setAutoresizingMask_(NSViewWidthSizable | NSViewHeightSizable)
        return self

    def isOpaque(self):
        return False

    def acceptsFirstMouse_(self, event):
        return True

    def updateTrackingAreas(self):
        for area in list(self.trackingAreas()):
            self.removeTrackingArea_(area)
        options = (
            NSTrackingMouseEnteredAndExited
            | NSTrackingMouseMoved
            | NSTrackingActiveAlways
            | NSTrackingInVisibleRect
        )
        area = NSTrackingArea.alloc().initWithRect_options_owner_userInfo_(
            NSMakeRect(0, 0, 0, 0), options, self, None
        )
        self.addTrackingArea_(area)

    def mouseEntered_(self, event):
        self.controller.on_enter()

    def mouseExited_(self, event):
        self.controller.on_leave()

    def mouseMoved_(self, event):
        self.controller.update_hover(event)

    def mouseDown_(self, event):
        self.controller.on_mouse_down(event)

    def mouseDragged_(self, event):
        self.controller.on_mouse_drag(event)

    def mouseUp_(self, event):
        self.controller.on_mouse_up(event)

    def rightMouseDown_(self, event):
        self.controller.show_menu(event)

    def drawRect_(self, rect):
        self.controller.draw()

    def tick_(self, timer):
        self.controller.animate()

    def openWeb_(self, sender):
        self.controller.open_web()

    def openWeRead_(self, sender):
        self.controller.open_weread()

    def syncNow_(self, sender):
        self.controller.sync_now()

    def exportMp_(self, sender):
        self.controller.export_mp()

    def groupMp_(self, sender):
        self.controller.group_mp()

    def cleanArticles_(self, sender):
        self.controller.clean_articles()

    def offlineDownload_(self, sender):
        self.controller.offline_download()

    def autoRead_(self, sender):
        self.controller.auto_read()

    def quitApp_(self, sender):
        self.controller.quit_app()


class TipView(NSView):
    """宠物上方常显状态条（不随悬浮窗收起而隐藏）。"""

    def initWithController_(self, controller):
        self = objc.super(TipView, self).init()
        if self is None:
            return None
        self.controller = controller
        self.setAutoresizingMask_(NSViewWidthSizable | NSViewHeightSizable)
        return self

    def isOpaque(self):
        return False

    def drawRect_(self, rect):
        self.controller.draw_tip()


class FloatingApp:
    def __init__(self, status_queue, wake_event, processes, port, owner=None):
        self.status_queue = status_queue
        self.wake_event = wake_event
        self.processes = processes
        self.port = port
        self.owner = owner

        self.tick = 0.0
        self.progress = 0.0
        self.target = 0.0
        self.collapse_deadline = None
        self.hover_index = None
        self.status_text = "同步准备中…"
        self.status_counter = 0
        self.pet_active = False
        self.pet_phase = 0.0
        self.notice_at = 0.0
        self.notice_msg = ""
        self.drag_start_mouse = None
        self.drag_start_origin = None
        self.drag_moved = False
        self.pointer_inside = False
        self._cleanup_busy = False
        self._cleanup_preview_pending = False
        self._cleanup_preview_data = None
        self._cleanup_preview_error = None
        self._offline_busy = False
        self._offline_preview_pending = False
        self._offline_preview_data = None
        self._offline_preview_error = None
        self._ai_busy = False
        # 导出清单 / 整理分组是 subprocess 长任务（历史上用 getattr 防御读取），
        # 这里显式初始化，供按钮执行态特效统一读取。
        self._exporting = False
        self._grouping = False
        # 同步子进程是否正在执行（由状态队列的 start/progress/article 与
        # done/error/idle 消息驱动闭环）。
        self._sync_active = False

        self.app = NSApplication.sharedApplication()
        self.app.setActivationPolicy_(NSApplicationActivationPolicyAccessory)

        screen = NSScreen.mainScreen().visibleFrame()
        self.ball_x = screen.origin.x + screen.size.width - 220
        self.ball_y = screen.origin.y + 220
        self.last_frame = None

        self.pet_frames = None
        self.pet_frame_w = 0.0
        sprite_path = (
            Path(__file__).resolve().parent.parent
            / "assets"
            / "luo_xiaohei_sprite.png"
        )
        try:
            self.pet_frames = NSImage.alloc().initWithContentsOfFile_(
                str(sprite_path)
            )
        except Exception as exc:
            print(f"[floating] 罗小黑素材加载失败：{exc}", flush=True)
        if self.pet_frames is not None:
            self.pet_frame_w = self.pet_frames.size().width / PET_FRAMES

        self.status_font = NSFont.systemFontOfSize_(10)
        self.icon_color = NSColor.colorWithCalibratedWhite_alpha_(0.96, 1.0)
        self.status_color = NSColor.colorWithCalibratedWhite_alpha_(0.82, 1.0)
        self.dot_color = NSColor.colorWithCalibratedWhite_alpha_(0.55, 1.0)
        self.icon_scales = [1.0] * 9

        self.text_shadow = NSShadow.alloc().init()
        self.text_shadow.setShadowColor_(
            NSColor.colorWithCalibratedWhite_alpha_(0.0, 0.65)
        )
        self.text_shadow.setShadowBlurRadius_(4.0)
        self.text_shadow.setShadowOffset_(NSMakeSize(0, -1))

        # 圆盘共 9 个入口，按 40° 均匀分布；全部功能同时保留在右键菜单中。
        self.icons = [
            {"kind": "group", "hint": "整理公众号分组", "angle": 0,
             "action": self.group_mp},
            {"kind": "weread", "hint": "打开微信读书", "angle": 40,
             "action": self.open_weread},
            {"kind": "clean", "hint": "清理文章：已读且未收藏的本地缓存",
             "angle": 80, "action": self.clean_articles},
            {"kind": "house", "hint": "打开 Web 页面", "angle": 120,
             "action": self.open_web},
            {"kind": "export", "hint": "导出微信公众号清单", "angle": 160,
             "action": self.export_mp},
            {"kind": "offline", "hint": "离线下载：未读或已收藏文章存本地",
             "angle": 200, "action": self.offline_download},
            {"kind": "sync", "hint": "立即同步", "angle": 240,
             "action": self.sync_now},
            {"kind": "read", "hint": "自动标记已读：AI 确认候选并写标签",
             "angle": 280, "action": self.auto_read},
            {"kind": "close", "hint": "退出", "angle": 320,
             "action": self.quit_app},
        ]

        width, height = COLLAPSED, COLLAPSED
        rect = NSMakeRect(
            self.ball_x - width / 2, self.ball_y - height / 2, width, height
        )
        self.window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            rect, 0, NSBackingStoreBuffered, False
        )
        self.window.setOpaque_(False)
        self.window.setBackgroundColor_(NSColor.clearColor())
        self.window.setHasShadow_(False)
        self.window.setLevel_(3)
        self.window.setReleasedWhenClosed_(False)
        self.window.setHidesOnDeactivate_(False)
        self.window.setCollectionBehavior_(17)

        self.view = FloatingView.alloc().initWithController_(self)
        self.view.setFrame_(NSMakeRect(0, 0, width, height))
        self.window.setContentView_(self.view)
        self.window.orderFrontRegardless()

        # 常显状态条：独立小窗贴在宠物上方，忽略鼠标
        self.tip_w, self.tip_h = 340.0, 20.0
        self.last_tip_frame = None
        tip_rect = NSMakeRect(
            self.ball_x - self.tip_w / 2,
            self.ball_y + COLLAPSED / 2 + 2,
            self.tip_w, self.tip_h,
        )
        self.tip_window = NSWindow.alloc().initWithContentRect_styleMask_backing_defer_(
            tip_rect, 0, NSBackingStoreBuffered, False
        )
        self.tip_window.setOpaque_(False)
        self.tip_window.setBackgroundColor_(NSColor.clearColor())
        self.tip_window.setHasShadow_(False)
        self.tip_window.setLevel_(3)
        self.tip_window.setReleasedWhenClosed_(False)
        self.tip_window.setHidesOnDeactivate_(False)
        self.tip_window.setCollectionBehavior_(17)
        self.tip_window.setIgnoresMouseEvents_(True)
        self.tip_view = TipView.alloc().initWithController_(self)
        self.tip_view.setFrame_(NSMakeRect(0, 0, self.tip_w, self.tip_h))
        self.tip_window.setContentView_(self.tip_view)
        self.tip_window.orderFrontRegardless()

        self.menu = self._build_menu()
        NSTimer.scheduledTimerWithTimeInterval_target_selector_userInfo_repeats_(
            1.0 / 30.0, self.view, "tick:", None, True
        )
        print("[floating] 罗小黑悬浮头像已启动", flush=True)
        try:
            from sub import notifications

            notifications.prewarm()
        except Exception as exc:
            print(f"[floating] 通知授权预热失败：{exc}", flush=True)

    def _build_menu(self):
        menu = NSMenu.alloc().init()
        menu.setAutoenablesItems_(False)

        def add(title, action):
            item = NSMenuItem.alloc().initWithTitle_action_keyEquivalent_(
                title, action, ""
            )
            item.setTarget_(self.view)
            menu.addItem_(item)
            return item

        add("打开 Web 页面", "openWeb:")
        add("打开微信读书", "openWeRead:")
        add("立即同步", "syncNow:")
        add("清理已读文章缓存", "cleanArticles:")
        add("AI 候选确认并自动已读", "autoRead:")
        add("导出微信公众号清单", "exportMp:")
        add("离线下载未读/收藏文章", "offlineDownload:")
        add("整理公众号分组", "groupMp:")
        menu.addItem_(NSMenuItem.separatorItem())
        add("退出", "quitApp:")
        return menu

    def run(self):
        self.app.run()

    # ---------- 布局 ----------
    def _icon_position(self, index):
        bounds = self.view.bounds()
        cx = bounds.size.width / 2
        cy = bounds.size.height / 2
        angle = math.radians(self.icons[index]["angle"])
        radius = ORBIT_RADIUS * self.progress
        return cx + radius * math.cos(angle), cy + radius * math.sin(angle)

    def _icon_busy(self, index):
        """该按钮对应的长任务是否正在执行（驱动旋转环特效）。

        打开网页 / 微信读书 / 退出是瞬时动作，永远不显示执行态。
        其余 5 个入口分别绑定各自后台任务的状态位，任务结束或异常
        分支都会复位，保证特效不会卡死。
        """
        kind = self.icons[index]["kind"]
        if kind == "clean":
            return self._cleanup_preview_pending or self._cleanup_busy
        if kind == "offline":
            return self._offline_preview_pending or self._offline_busy
        if kind == "read":
            return self._ai_busy
        if kind == "group":
            return self._grouping
        if kind == "export":
            return self._exporting
        if kind == "sync":
            return self._sync_active
        return False

    def _mouse_inside(self):
        point = NSEvent.mouseLocation()
        frame = self.window.frame()
        return (
            frame.origin.x <= point.x <= frame.origin.x + frame.size.width
            and frame.origin.y <= point.y <= frame.origin.y + frame.size.height
        )

    def animate(self):
        self.tick += 0.03
        if self.pet_active:
            self.pet_phase += 0.03
        mouse = NSEvent.mouseLocation()
        frame = self.window.frame()
        distance = math.hypot(mouse.x - self.ball_x, mouse.y - self.ball_y)
        near = distance < (70 if self.progress < 0.5 else 210)
        inside = (
            frame.origin.x <= mouse.x <= frame.origin.x + frame.size.width
            and frame.origin.y <= mouse.y <= frame.origin.y + frame.size.height
        ) or near
        if inside:
            self.collapse_deadline = None
            self.target = 1.0
        elif self.pointer_inside:
            self.collapse_deadline = time.monotonic() + 0.35
        self.pointer_inside = inside

        step = 0.12
        if abs(self.target - self.progress) > step:
            self.progress += step if self.target > self.progress else -step
        else:
            self.progress = self.target

        if (
            self.collapse_deadline is not None
            and time.monotonic() >= self.collapse_deadline
        ):
            self.collapse_deadline = None
            if not inside:
                self.target = 0.0

        if self.progress > 0.6 and inside:
            point = NSMakePoint(
                mouse.x - frame.origin.x, mouse.y - frame.origin.y
            )
            hover = None
            for index in range(len(self.icons)):
                x, y = self._icon_position(index)
                if (point.x - x) ** 2 + (point.y - y) ** 2 <= ICON_HIT ** 2:
                    hover = index
                    break
            self.hover_index = hover
        else:
            self.hover_index = None

        width = COLLAPSED + (EXPANDED_W - COLLAPSED) * self.progress
        height = COLLAPSED + (EXPANDED_H - COLLAPSED) * self.progress
        x = self.ball_x - width / 2
        y = self.ball_y - height / 2
        screen = NSScreen.mainScreen().visibleFrame()
        x = max(screen.origin.x, min(x, screen.origin.x + screen.size.width - width))
        y = max(screen.origin.y, min(y, screen.origin.y + screen.size.height - height))

        frame = (round(x, 1), round(y, 1), round(width, 1), round(height, 1))
        if frame != self.last_frame:
            self.window.setFrame_display_(
                NSMakeRect(x, y, width, height), True
            )
            self.last_frame = frame

        # 状态条贴在面板顶缘上方，跟随拖拽与展开动画
        tx = self.ball_x - self.tip_w / 2
        ty = self.ball_y + height / 2 + 2
        tx = max(screen.origin.x + 4,
                 min(tx, screen.origin.x + screen.size.width - self.tip_w - 4))
        ty = min(ty, screen.origin.y + screen.size.height - self.tip_h - 4)
        tip_frame = (round(tx, 1), round(ty, 1))
        if tip_frame != self.last_tip_frame:
            self.tip_window.setFrame_display_(
                NSMakeRect(tx, ty, self.tip_w, self.tip_h), True
            )
            self.last_tip_frame = tip_frame
        self.tip_view.setNeedsDisplay_(True)

        self.status_counter += 1
        if self.status_counter >= 15:
            self.status_counter = 0
            self._poll_status()
        self._pump_pending_dialogs()
        self.view.setNeedsDisplay_(True)

    # ---------- 绘制 ----------
    def draw(self):
        bounds = self.view.bounds()
        width = bounds.size.width
        height = bounds.size.height
        cx = width / 2
        cy = height / 2
        progress = self.progress

        self._draw_pet(cx, cy)

        # 状态点
        dot_x, dot_y = cx + 50, cy - 48
        path = NSBezierPath.bezierPathWithOvalInRect_(
            NSMakeRect(dot_x - 5, dot_y - 5, 10, 10)
        )
        self.dot_color.setFill()
        path.fill()

        # 玻璃质感图标按钮
        if progress > 0.5:
            for index, icon in enumerate(self.icons):
                x, y = self._icon_position(index)
                appear = min(1.0, max(0.0, (progress - 0.45) / 0.45))
                t = appear - 1.0
                pop = 1.0 + 2.70158 * t ** 3 + 1.70158 * t ** 2
                hovered = self.hover_index == index
                busy = self._icon_busy(index)
                target = 1.12 if hovered else 1.0
                self.icon_scales[index] += (
                    target - self.icon_scales[index]
                ) * 0.22
                breathe = 1.0 + 0.015 * math.sin(self.tick * 2.6 + index)
                # 执行中的按钮叠加更明显的呼吸律动，提示任务尚未结束。
                busy_pulse = (
                    1.0 + 0.05 * math.sin(self.tick * 5.2 + index * 0.7)
                    if busy
                    else 1.0
                )
                button_scale = (
                    pop * self.icon_scales[index] * breathe * busy_pulse
                )
                self._draw_icon_button(
                    x,
                    y,
                    icon["kind"],
                    button_scale,
                    appear,
                    hovered,
                    busy,
                )
                if busy:
                    self._draw_busy_ring(
                        x, y, pop * self.icon_scales[index], appear
                    )

        if progress > 0.8 and self.hover_index is not None:
            self._draw_text(
                self.icons[self.hover_index]["hint"],
                cx, 26, self.status_font, self.status_color,
            )

    # ---------- 图标按钮 ----------
    def _draw_icon_button(self, cx, cy, kind, scale, alpha, hovered, busy=False):
        radius = 17.0 * scale
        circle = NSBezierPath.bezierPathWithOvalInRect_(
            NSMakeRect(cx - radius, cy - radius, radius * 2, radius * 2)
        )

        NSGraphicsContext.saveGraphicsState()
        if hovered:
            glow = NSShadow.alloc().init()
            glow.setShadowColor_(
                NSColor.colorWithCalibratedRed_green_blue_alpha_(
                    1.0, 0.70, 0.28, 0.75
                )
            )
            glow.setShadowBlurRadius_(14.0)
            glow.setShadowOffset_(NSMakeSize(0, 0))
            glow.set()
        gradient = NSGradient.alloc().initWithStartingColor_endingColor_(
            NSColor.colorWithCalibratedWhite_alpha_(
                1.0, (0.34 if hovered else 0.17) * alpha
            ),
            NSColor.colorWithCalibratedWhite_alpha_(
                1.0, (0.12 if hovered else 0.05) * alpha
            ),
        )
        gradient.drawInBezierPath_angle_(circle, 90.0)
        NSGraphicsContext.restoreGraphicsState()

        if hovered:
            NSColor.colorWithCalibratedRed_green_blue_alpha_(
                1.0, 0.72, 0.30, 0.90 * alpha
            ).setStroke()
            circle.setLineWidth_(1.3)
        elif busy:
            # 执行中的按钮用橙色描边，与顶部状态点的「任务进行中」同色。
            NSColor.colorWithCalibratedRed_green_blue_alpha_(
                1.0, 0.66, 0.16, 0.95 * alpha
            ).setStroke()
            circle.setLineWidth_(1.5)
        else:
            NSColor.colorWithCalibratedWhite_alpha_(
                1.0, 0.24 * alpha
            ).setStroke()
            circle.setLineWidth_(1.0)
        circle.stroke()

        self._draw_icon_glyph(kind, cx, cy, scale, alpha)

    def _draw_busy_ring(self, cx, cy, scale, alpha):
        """长任务执行中：按钮外圈的旋转加载环（淡轨道 + 橙色圆头弧）。

        旋转角直接由全局唯一的 animate 帧时钟 self.tick 驱动，不新增
        定时器；任务状态位复位后本方法不再被调用，环与动画立即消失。
        """
        ring_r = 22.5 * scale
        ring_rect = NSMakeRect(
            cx - ring_r, cy - ring_r, ring_r * 2, ring_r * 2
        )
        track = NSBezierPath.bezierPathWithOvalInRect_(ring_rect)
        NSColor.colorWithCalibratedWhite_alpha_(
            1.0, 0.16 * alpha
        ).setStroke()
        track.setLineWidth_(2.3)
        track.stroke()

        start = (self.tick * 200.0) % 360.0
        arc = NSBezierPath.bezierPath()
        arc.appendBezierPathWithArcWithCenter_radius_startAngle_endAngle_clockwise_(
            NSMakePoint(cx, cy), ring_r, start, start + 96.0, False
        )
        NSColor.colorWithCalibratedRed_green_blue_alpha_(
            1.0, 0.66, 0.16, 0.98 * alpha
        ).setStroke()
        arc.setLineWidth_(2.7)
        arc.setLineCapStyle_(NSLineCapStyleRound)
        arc.stroke()

    def _draw_icon_glyph(self, kind, cx, cy, scale, alpha):
        s = scale
        path = NSBezierPath.bezierPath()
        if kind == "house":
            path.moveToPoint_(NSMakePoint(cx - 7.2 * s, cy + 0.6 * s))
            path.lineToPoint_(NSMakePoint(cx, cy + 7.4 * s))
            path.lineToPoint_(NSMakePoint(cx + 7.2 * s, cy + 0.6 * s))
            path.moveToPoint_(NSMakePoint(cx - 4.7 * s, cy + 2.6 * s))
            path.lineToPoint_(NSMakePoint(cx - 4.7 * s, cy - 6.6 * s))
            path.lineToPoint_(NSMakePoint(cx + 4.7 * s, cy - 6.6 * s))
            path.lineToPoint_(NSMakePoint(cx + 4.7 * s, cy + 2.6 * s))
        elif kind == "sync":
            NSGraphicsContext.saveGraphicsState()
            self.text_shadow.set()
            transform = NSAffineTransform.transform()
            transform.translateXBy_yBy_(cx, cy)
            # 仅在同步任务运行时旋转；空闲保持静止，避免误导为「仍在执行」。
            sync_spin = self.tick * 45.0 if self._sync_active else 0.0
            transform.rotateByDegrees_(sync_spin)
            transform.translateXBy_yBy_(-cx, -cy)
            transform.concat()
            # 经典刷新造型：单段约 290° 圆弧 + 末端一枚顺切向箭头，
            # 线条圆头、比例对齐 SF Symbols 的 arrow.clockwise 风格
            r = 7.0 * s
            arc = NSBezierPath.bezierPath()
            arc.appendBezierPathWithArcWithCenter_radius_startAngle_endAngle_clockwise_(
                NSMakePoint(cx, cy), r, 130.0, 420.0, False
            )
            end = math.radians(420.0)
            tang = NSMakePoint(-math.sin(end), math.cos(end))
            rad = NSMakePoint(math.cos(end), math.sin(end))
            tip = NSMakePoint(
                cx + r * math.cos(end) + tang.x * 2.6 * s,
                cy + r * math.sin(end) + tang.y * 2.6 * s,
            )
            back = NSMakePoint(
                tip.x - tang.x * 5.6 * s, tip.y - tang.y * 5.6 * s
            )
            head = NSBezierPath.bezierPath()
            head.moveToPoint_(tip)
            head.lineToPoint_(
                NSMakePoint(back.x + rad.x * 3.1 * s, back.y + rad.y * 3.1 * s)
            )
            head.lineToPoint_(
                NSMakePoint(back.x - rad.x * 3.1 * s, back.y - rad.y * 3.1 * s)
            )
            head.closePath()
            NSColor.colorWithCalibratedWhite_alpha_(0.97, alpha).setStroke()
            arc.setLineWidth_(2.1 * s)
            arc.setLineCapStyle_(NSLineCapStyleRound)
            arc.stroke()
            NSColor.colorWithCalibratedWhite_alpha_(0.97, alpha).setFill()
            head.fill()
            NSGraphicsContext.restoreGraphicsState()
            return
        elif kind == "weread":
            NSGraphicsContext.saveGraphicsState()
            self.text_shadow.set()
            NSColor.colorWithCalibratedWhite_alpha_(0.97, alpha).setStroke()
            book = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
                NSMakeRect(cx - 6.6 * s, cy - 7.0 * s, 13.2 * s, 14.0 * s),
                2.4 * s,
                2.4 * s,
            )
            book.setLineWidth_(1.7 * s)
            book.stroke()
            spine = NSBezierPath.bezierPath()
            spine.moveToPoint_(NSMakePoint(cx - 2.4 * s, cy + 6.4 * s))
            spine.lineToPoint_(NSMakePoint(cx - 2.4 * s, cy - 6.4 * s))
            spine.setLineWidth_(1.3 * s)
            spine.stroke()
            NSGraphicsContext.restoreGraphicsState()
            return
        elif kind == "export":
            # 导出造型：向下箭头落入托盘（download 图标）
            path.moveToPoint_(NSMakePoint(cx, cy + 6.8 * s))
            path.lineToPoint_(NSMakePoint(cx, cy - 2.4 * s))
            path.moveToPoint_(NSMakePoint(cx - 3.6 * s, cy + 1.2 * s))
            path.lineToPoint_(NSMakePoint(cx, cy - 2.4 * s))
            path.lineToPoint_(NSMakePoint(cx + 3.6 * s, cy + 1.2 * s))
            path.moveToPoint_(NSMakePoint(cx - 6.4 * s, cy - 3.6 * s))
            path.lineToPoint_(NSMakePoint(cx - 6.4 * s, cy - 6.8 * s))
            path.lineToPoint_(NSMakePoint(cx + 6.4 * s, cy - 6.8 * s))
            path.lineToPoint_(NSMakePoint(cx + 6.4 * s, cy - 3.6 * s))
        elif kind == "group":
            # 分组造型：文件夹
            path.moveToPoint_(NSMakePoint(cx - 7.0 * s, cy - 5.4 * s))
            path.lineToPoint_(NSMakePoint(cx - 7.0 * s, cy + 4.6 * s))
            path.lineToPoint_(NSMakePoint(cx - 1.6 * s, cy + 4.6 * s))
            path.lineToPoint_(NSMakePoint(cx + 0.4 * s, cy + 2.4 * s))
            path.lineToPoint_(NSMakePoint(cx + 7.0 * s, cy + 2.4 * s))
            path.lineToPoint_(NSMakePoint(cx + 7.0 * s, cy - 5.4 * s))
            path.closePath()
        elif kind == "clean":
            # 清理文章：垃圾桶（盖、提手、桶身、两条竖纹）
            path.moveToPoint_(NSMakePoint(cx - 7.4 * s, cy + 4.4 * s))
            path.lineToPoint_(NSMakePoint(cx + 7.4 * s, cy + 4.4 * s))
            path.moveToPoint_(NSMakePoint(cx - 2.4 * s, cy + 4.4 * s))
            path.lineToPoint_(NSMakePoint(cx - 2.4 * s, cy + 6.4 * s))
            path.lineToPoint_(NSMakePoint(cx + 2.4 * s, cy + 6.4 * s))
            path.lineToPoint_(NSMakePoint(cx + 2.4 * s, cy + 4.4 * s))
            path.moveToPoint_(NSMakePoint(cx - 5.4 * s, cy + 3.8 * s))
            path.lineToPoint_(NSMakePoint(cx - 4.6 * s, cy - 6.6 * s))
            path.lineToPoint_(NSMakePoint(cx + 4.6 * s, cy - 6.6 * s))
            path.lineToPoint_(NSMakePoint(cx + 5.4 * s, cy + 3.8 * s))
            path.moveToPoint_(NSMakePoint(cx - 1.8 * s, cy + 2.0 * s))
            path.lineToPoint_(NSMakePoint(cx - 1.6 * s, cy - 4.6 * s))
            path.moveToPoint_(NSMakePoint(cx + 1.8 * s, cy + 2.0 * s))
            path.lineToPoint_(NSMakePoint(cx + 1.6 * s, cy - 4.6 * s))
        elif kind == "offline":
            # 离线下载：向下箭头 + 底部双层存档线（与导出托盘区分）
            path.moveToPoint_(NSMakePoint(cx, cy + 6.8 * s))
            path.lineToPoint_(NSMakePoint(cx, cy - 0.6 * s))
            path.moveToPoint_(NSMakePoint(cx - 3.6 * s, cy + 3.0 * s))
            path.lineToPoint_(NSMakePoint(cx, cy - 0.6 * s))
            path.lineToPoint_(NSMakePoint(cx + 3.6 * s, cy + 3.0 * s))
            path.moveToPoint_(NSMakePoint(cx - 6.0 * s, cy - 3.6 * s))
            path.lineToPoint_(NSMakePoint(cx + 6.0 * s, cy - 3.6 * s))
            path.moveToPoint_(NSMakePoint(cx - 4.2 * s, cy - 6.6 * s))
            path.lineToPoint_(NSMakePoint(cx + 4.2 * s, cy - 6.6 * s))
        elif kind == "read":
            # 自动标记已读：粗对勾
            NSGraphicsContext.saveGraphicsState()
            self.text_shadow.set()
            NSColor.colorWithCalibratedWhite_alpha_(0.97, alpha).setStroke()
            tick = NSBezierPath.bezierPath()
            tick.moveToPoint_(NSMakePoint(cx - 6.8 * s, cy - 0.6 * s))
            tick.lineToPoint_(NSMakePoint(cx - 2.0 * s, cy - 5.4 * s))
            tick.lineToPoint_(NSMakePoint(cx + 7.2 * s, cy + 5.2 * s))
            tick.setLineWidth_(2.5 * s)
            tick.setLineCapStyle_(NSLineCapStyleRound)
            tick.setLineJoinStyle_(NSLineJoinStyleRound)
            tick.stroke()
            NSGraphicsContext.restoreGraphicsState()
            return
        else:
            path.moveToPoint_(NSMakePoint(cx - 5.4 * s, cy - 5.4 * s))
            path.lineToPoint_(NSMakePoint(cx + 5.4 * s, cy + 5.4 * s))
            path.moveToPoint_(NSMakePoint(cx - 5.4 * s, cy + 5.4 * s))
            path.lineToPoint_(NSMakePoint(cx + 5.4 * s, cy - 5.4 * s))

        NSGraphicsContext.saveGraphicsState()
        self.text_shadow.set()
        NSColor.colorWithCalibratedWhite_alpha_(0.97, alpha).setStroke()
        path.setLineWidth_(1.9 * s)
        path.setLineCapStyle_(NSLineCapStyleRound)
        path.setLineJoinStyle_(NSLineJoinStyleRound)
        path.stroke()
        NSGraphicsContext.restoreGraphicsState()

    # ---------- 罗小黑 ----------
    def _draw_pet(self, cx, cy):
        size = PET_SIZE
        shadow_w = size * 0.46
        NSColor.colorWithCalibratedWhite_alpha_(0.0, 0.18).setFill()
        NSBezierPath.bezierPathWithOvalInRect_(
            NSMakeRect(cx - shadow_w / 2, cy - size * 0.41, shadow_w, 7)
        ).fill()

        if self.pet_frames is None:
            return
        frame = int(self.pet_phase / PET_FRAME_SECONDS) % PET_FRAMES
        rect = NSMakeRect(cx - size / 2, cy - size / 2, size, size)
        source = NSMakeRect(
            frame * self.pet_frame_w,
            0,
            self.pet_frame_w,
            self.pet_frames.size().height,
        )
        self.pet_frames.drawInRect_fromRect_operation_fraction_(
            rect, source, NSCompositingOperationSourceOver, 1.0
        )

    def _draw_text(self, text, x, y, font, color):
        attributes = {
            NSFontAttributeName: font,
            NSForegroundColorAttributeName: color,
            NSShadowAttributeName: self.text_shadow,
        }
        string = NSString.stringWithString_(text)
        size = string.sizeWithAttributes_(attributes)
        string.drawAtPoint_withAttributes_(
            NSMakePoint(x - size.width / 2, y - size.height / 2), attributes
        )

    def draw_tip(self):
        text = self.status_text or ""
        if not text:
            return
        attrs = {
            NSFontAttributeName: self.status_font,
            NSForegroundColorAttributeName: self.status_color,
        }
        string = NSString.stringWithString_(text)
        size = string.sizeWithAttributes_(attrs)
        w, h = self.tip_w, self.tip_h
        pill_w = min(size.width + 14, w)
        pill_h = size.height + 5
        path = NSBezierPath.bezierPathWithRoundedRect_xRadius_yRadius_(
            NSMakeRect((w - pill_w) / 2, (h - pill_h) / 2, pill_w, pill_h),
            pill_h / 2, pill_h / 2,
        )
        NSColor.colorWithCalibratedWhite_alpha_(0.0, 0.55).setFill()
        path.fill()
        string.drawAtPoint_withAttributes_(
            NSMakePoint((w - size.width) / 2, (h - size.height) / 2), attrs
        )

    # ---------- 悬浮 ----------
    def on_enter(self):
        self.collapse_deadline = None
        self.target = 1.0

    def on_leave(self):
        self.collapse_deadline = time.monotonic() + 0.35
        self.hover_index = None

    def update_hover(self, event):
        point = self.view.convertPoint_fromView_(event.locationInWindow(), None)
        index = None
        if self.progress > 0.6:
            for i in range(len(self.icons)):
                x, y = self._icon_position(i)
                if (point.x - x) ** 2 + (point.y - y) ** 2 <= ICON_HIT ** 2:
                    index = i
                    break
        if index != self.hover_index:
            self.hover_index = index
            self.view.setNeedsDisplay_(True)

    # ---------- 鼠标 ----------
    def on_mouse_down(self, event):
        self.target = 1.0
        self.drag_start_mouse = NSEvent.mouseLocation()
        self.drag_start_origin = self.window.frame().origin
        self.drag_moved = False

    def on_mouse_drag(self, event):
        if self.drag_start_mouse is None:
            return
        point = NSEvent.mouseLocation()
        dx = point.x - self.drag_start_mouse.x
        dy = point.y - self.drag_start_mouse.y
        if abs(dx) + abs(dy) > 3:
            self.drag_moved = True
        if self.drag_moved:
            self.window.setFrameOrigin_(
                NSMakePoint(
                    self.drag_start_origin.x + dx,
                    self.drag_start_origin.y + dy,
                )
            )
            frame = self.window.frame()
            self.ball_x = frame.origin.x + frame.size.width / 2
            self.ball_y = frame.origin.y + frame.size.height / 2
            self.last_frame = None

    def on_mouse_up(self, event):
        frame = self.window.frame()
        self.ball_x = frame.origin.x + frame.size.width / 2
        self.ball_y = frame.origin.y + frame.size.height / 2
        if self.drag_moved:
            return

        point = self.view.convertPoint_fromView_(event.locationInWindow(), None)
        if self.progress > 0.6:
            for index, icon in enumerate(self.icons):
                x, y = self._icon_position(index)
                if (point.x - x) ** 2 + (point.y - y) ** 2 <= ICON_HIT ** 2:
                    icon["action"]()
                    return

    def show_menu(self, event):
        point = self.view.convertPoint_fromView_(event.locationInWindow(), None)
        self.menu.popUpMenuPositioningItem_atLocation_inView_(
            None, point, self.view
        )

    # ---------- 同步状态 ----------
    def _poll_status(self):
        while True:
            try:
                message = self.status_queue.get_nowait()
            except Exception:
                break
            if not isinstance(message, dict):
                continue
            kind = message.get("type")
            # 同步按钮执行态独立闭环：无论状态条当前归哪个任务显示，
            # 都依据队列消息维护 _sync_active，确保旋转环能及时亮起/消失。
            if kind in ("start", "progress", "article"):
                self._sync_active = True
            elif kind in ("done", "error", "idle"):
                self._sync_active = False
            # 定期自动清理（10min 轮）—— 让悬浮条「清理」图标亮旋转环
            if kind == "cleanup_start":
                self._cleanup_busy = True
                self.status_text = "自动清理缓存中…"
                self._set_busy_dot(True)
            elif kind == "cleanup_done":
                self._cleanup_busy = False
                msg = str(message.get("message") or "自动清理完成")
                self.status_text = msg
                self._set_busy_dot(False)
            # 用户主动触发的本机长任务进行中时，状态条和状态点归该任务
            # 所有；队列消息仍照常取走丢弃，避免恢复后积压刷屏。
            if (
                self._cleanup_busy
                or self._offline_busy
                or self._ai_busy
                or self._cleanup_preview_pending
                or self._offline_preview_pending
                or self._grouping
                or self._exporting
            ):
                continue
            if kind == "start":
                self.status_text = "同步中…"
                self.pet_active = True
                self.dot_color = NSColor.colorWithCalibratedRed_green_blue_alpha_(
                    0.96, 0.62, 0.04, 1.0
                )
            elif kind == "progress":
                self.pet_active = True
                index = int(message.get("index") or 0)
                total = int(message.get("total") or 0)
                added = int(message.get("added") or 0)
                account = str(message.get("account") or "").strip()
                if len(account) > 12:
                    account = account[:12] + "…"
                if account:
                    self.status_text = f"{account} ({index}/{total}) +{added} 篇"
                else:
                    self.status_text = f"{index}/{total} · +{added} 篇"
                self.dot_color = NSColor.colorWithCalibratedRed_green_blue_alpha_(
                    0.96, 0.62, 0.04, 1.0
                )
            elif kind == "article":
                self.pet_active = True
                account = str(message.get("account") or "").strip()
                text = str(message.get("text") or "").strip().replace("\n", " ")
                position = str(message.get("position") or "").strip()
                added = int(message.get("added") or 0)
                if len(account) > 8:
                    account = account[:8] + "…"
                if len(text) > 14:
                    text = text[:14] + "…"
                if text:
                    head = f"{account}({position})" if position else account
                    self.status_text = f"{head}-{added}篇:{text}"
                self.dot_color = NSColor.colorWithCalibratedRed_green_blue_alpha_(
                    0.96, 0.62, 0.04, 1.0
                )
            elif kind == "done":
                added = int(message.get("added") or 0)
                self.status_text = f"上次新增 {added} 篇"
                self.pet_active = False
                self.pet_phase = 0.0
                self.dot_color = NSColor.colorWithCalibratedRed_green_blue_alpha_(
                    0.13, 0.77, 0.37, 1.0
                )
                _notify("公众号同步完成", f"新增 {added} 篇", "悬停头像查看操作")
            elif kind == "error":
                self.status_text = "同步失败"
                self.pet_active = False
                self.pet_phase = 0.0
                self.dot_color = NSColor.colorWithCalibratedRed_green_blue_alpha_(
                    0.94, 0.27, 0.27, 1.0
                )
                text = str(message.get("message") or "")[:80]
                now = time.monotonic()
                if text != self.notice_msg or now - self.notice_at > 600:
                    _notify("公众号同步失败", text, "")
                    self.notice_at = now
                    self.notice_msg = text
            elif kind == "idle":
                self.status_text = "空闲"
                self.pet_active = False
                self.pet_phase = 0.0
                self.dot_color = NSColor.colorWithCalibratedWhite_alpha_(0.55, 1.0)

    # ---------- 菜单动作 ----------
    def open_web(self):
        subprocess.Popen(["open", f"http://127.0.0.1:{self.port}"])

    def open_weread(self):
        opened = False
        for name in ("WeRead", "微信读书"):
            try:
                result = subprocess.run(
                    ["open", "-a", name],
                    check=False,
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                )
            except Exception:
                result = None
            if result is not None and result.returncode == 0:
                opened = True
                break
        if not opened:
            subprocess.run(["open", "https://weread.qq.com"], check=False)
        elif os.getenv("WEREAD_AUTO_NAVIGATE", "1").strip().lower() in {
            "1", "true", "yes", "on"
        }:
            try:
                from sub.weread_ui import navigate_async
                navigate_async()
            except Exception as exc:
                print(f"[floating] 自动导航不可用：{exc}", flush=True)
        self.status_text = "如遇校验请在微信读书中完成"

    def sync_now(self):
        print("[floating] 已点击「立即同步」，唤醒信号已发送", flush=True)
        try:
            from sub import runtime_state
            runtime_state.mark_sync_requested("floating")
        except Exception:
            # 唤醒信号写入失败时不显示执行态，避免按钮一直空转。
            self._sync_active = False
        else:
            # sync 子进程通过 intent 文件唤醒；点击后立即亮环，
            # 后续由 done/error/idle 队列消息收敛。
            self._sync_active = True
        self.status_text = "等待同步…"
        self.dot_color = NSColor.colorWithCalibratedRed_green_blue_alpha_(
            0.96, 0.62, 0.04, 1.0
        )
        self.view.setNeedsDisplay_(True)

    def export_mp(self):
        """后台执行 export_mp.sh：导出公众号清单（会短暂重启微信）。"""
        if getattr(self, "_exporting", False):
            self.status_text = "导出微信公众号清单进行中…"
            return
        if getattr(self, "_grouping", False):
            _notify("正在整理公众号分组", "请等待本次整理完成", "")
            return
        script = Path(__file__).resolve().parent.parent / "export_mp.sh"
        if not script.exists():
            _notify("导出脚本缺失", str(script), "")
            return
        self._exporting = True
        self.status_text = "导出微信公众号清单中…（会重启微信）"
        self.view.setNeedsDisplay_(True)

        def _run():
            logf = Path.home() / ".wechat_crawler" / "logs" / "export_mp.log"
            try:
                logf.parent.mkdir(parents=True, exist_ok=True)
                # stdout 直接落日志文件（非 tty 时脚本内也不起 tee），
                # 无管道 → 无缓冲丢失/解码崩溃/fd 交错问题
                with open(logf, "ab") as lf:
                    r = subprocess.run(["bash", str(script)],
                                       cwd=str(script.parent),
                                       stdout=lf, stderr=subprocess.STDOUT,
                                       stdin=subprocess.DEVNULL, timeout=1800)
                if r.returncode == 0:
                    _notify("微信公众号清单已导出",
                            "清单见 ~/.wechat_crawler/wx/，日志见 logs/export_mp.log",
                            "悬停头像查看操作")
                else:
                    tail = logf.read_bytes()[-400:].decode("utf-8", "replace")
                    _notify("导出微信公众号清单失败", tail.strip()[-200:], "")
            except Exception as exc:
                _notify("导出微信公众号清单失败", str(exc)[:200], "")
            finally:
                self._exporting = False

        threading.Thread(target=_run, daemon=True).start()

    def group_mp(self):
        """后台执行 group_mp.py：把书架公众号整理到配置的分组。"""
        if getattr(self, "_grouping", False):
            self.status_text = "整理公众号分组进行中…"
            return
        if getattr(self, "_exporting", False):
            _notify("正在导出公众号清单", "请等导出结束后再整理分组", "")
            return
        script = Path(__file__).resolve().parent.parent / "wx_mp" / "group_mp.py"
        if not script.exists():
            _notify("分组脚本缺失", str(script), "")
            return
        self._grouping = True
        self.status_text = "整理公众号分组中…"
        self.view.setNeedsDisplay_(True)

        def _run():
            logf = Path.home() / ".wechat_crawler" / "logs" / "group_mp.log"
            try:
                logf.parent.mkdir(parents=True, exist_ok=True)
                start_pos = logf.stat().st_size if logf.exists() else 0
                env = os.environ.copy()
                env.pop("WEREAD_LAUNCH", None)
                with open(logf, "ab") as lf:
                    lf.write(f"\n===== {time.strftime('%F %T')} 手动整理 =====\n".encode())
                    lf.flush()
                    r = subprocess.run(
                        [sys.executable, str(script)],
                        cwd=str(script.parent.parent), env=env,
                        stdout=lf, stderr=subprocess.STDOUT,
                        stdin=subprocess.DEVNULL, timeout=900)
                with open(logf, "rb") as rf:
                    rf.seek(start_pos)
                    text = rf.read(200000).decode("utf-8", "replace")
                import re
                m = re.findall(r"结果：新入「(.+?)」(\d+) 个，剩余 (\d+) 个", text)
                if r.returncode == 0 and m:
                    group, moved, left = m[-1]
                    _notify("公众号分组整理完成",
                            f"新入「{group}」{moved} 个，剩余 {left} 个",
                            "日志见 logs/group_mp.log")
                    self.status_text = f"分组整理完成：新入 {moved} 个"
                elif r.returncode == 0:
                    _notify("公众号分组无需整理", "没有需要移动的公众号", "")
                    self.status_text = "公众号均已在目标分组"
                else:
                    tail = text[-500:].strip().splitlines()
                    _notify("公众号分组整理失败",
                            (tail[-1] if tail else f"退出码 {r.returncode}")[:200], "")
                    self.status_text = "公众号分组整理失败"
            except Exception as exc:
                _notify("公众号分组整理失败", str(exc)[:200], "")
                self.status_text = "公众号分组整理失败"
            finally:
                self._grouping = False

        threading.Thread(target=_run, daemon=True).start()

    # ---------- 本机 Web 任务（清理文章 / AI 自动已读） ----------
    def _api_request(self, method, path, payload=None, timeout=60):
        url = f"http://127.0.0.1:{self.port}{path}"
        data = None
        headers = {}
        if payload is not None:
            data = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = urlrequest.Request(
            url, data=data, headers=headers, method=method.upper()
        )
        # 悬浮球只访问本机 Flask；显式绕过系统代理，避免代理软件拦截 loopback。
        opener = urlrequest.build_opener(urlrequest.ProxyHandler({}))
        try:
            with opener.open(request, timeout=timeout) as response:
                body = response.read().decode("utf-8", "replace")
        except urlerror.HTTPError as exc:
            detail = ""
            try:
                parsed = json.loads(exc.read().decode("utf-8", "replace"))
                detail = str(parsed.get("message") or "")
            except Exception:
                pass
            raise RuntimeError(detail or f"本机服务返回 HTTP {exc.code}") from exc
        except urlerror.URLError as exc:
            raise RuntimeError(f"无法连接本机服务：{exc.reason}") from exc
        try:
            parsed = json.loads(body)
        except (TypeError, ValueError) as exc:
            raise RuntimeError("本机服务返回内容无法解析") from exc
        if int(parsed.get("status") or 200) >= 400:
            raise RuntimeError(str(parsed.get("message") or "请求被本机服务拒绝"))
        return parsed.get("data")

    def _alert(self, title, message, buttons):
        alert = NSAlert.alloc().init()
        alert.setAlertStyle_(NSWarningAlertStyle)
        alert.setMessageText_(title)
        alert.setInformativeText_(message)
        for button_title in buttons:
            alert.addButtonWithTitle_(button_title)
        self.app.activateIgnoringOtherApps_(True)
        return alert.runModal()

    def _set_busy_dot(self, busy=True):
        if busy:
            self.dot_color = NSColor.colorWithCalibratedRed_green_blue_alpha_(
                0.96, 0.62, 0.04, 1.0
            )
        else:
            self.dot_color = NSColor.colorWithCalibratedWhite_alpha_(0.55, 1.0)
        self.view.setNeedsDisplay_(True)

    def clean_articles(self):
        """清理已读且未收藏文章的本地 HTML / 独占图片（与网页同一安全流程）。"""
        if self._cleanup_busy:
            self.status_text = "文章清理进行中，可在网页查看进度"
            return
        if self._cleanup_preview_pending:
            return
        self._cleanup_preview_pending = True
        self._cleanup_preview_data = None
        self._cleanup_preview_error = None
        self.status_text = "正在扫描已读未收藏缓存…"
        self._set_busy_dot(True)

        def _preview():
            try:
                data = self._api_request(
                    "GET",
                    "/context-cleanup/preview?include_images=0",
                    timeout=180,
                )
                self._cleanup_preview_data = data or {}
            except Exception as exc:
                self._cleanup_preview_error = str(exc)

        threading.Thread(target=_preview, daemon=True).start()

    def _pump_pending_dialogs(self):
        """预览请求在后台线程完成，回到主线程弹出 NSAlert。"""
        if self._offline_preview_pending and (
            self._offline_preview_data is not None
            or self._offline_preview_error is not None
        ):
            self._pump_offline_dialog()
        if not self._cleanup_preview_pending:
            return
        if self._cleanup_preview_data is None and self._cleanup_preview_error is None:
            return
        self._cleanup_preview_pending = False
        data = self._cleanup_preview_data or {}
        error = self._cleanup_preview_error
        self._cleanup_preview_data = None
        self._cleanup_preview_error = None

        if error:
            self._set_busy_dot(False)
            self.status_text = "清理扫描失败"
            self._alert("扫描文章缓存失败", str(error)[:500], ["知道了"])
            return
        if not data.get("context_exists"):
            self._set_busy_dot(False)
            self.status_text = "缓存目录不存在"
            self._alert(
                "无法清理",
                "缓存目录不存在：\n" + str(data.get("context_dir") or "~/.wechat_crawler/context"),
                ["知道了"],
            )
            return
        matched = int(data.get("matched_html_files") or 0)
        if matched <= 0:
            self._set_busy_dot(False)
            self.status_text = "没有可清理的文章缓存"
            self._alert(
                "无需清理",
                "没有找到可安全清理的已读未收藏文章 HTML 缓存。",
                ["好"],
            )
            return

        message = (
            f"已读未收藏文章：{int(data.get('db_candidate_articles') or 0)} 篇\n"
            f"匹配本地 HTML：{matched} 个（{_format_bytes(data.get('html_bytes') or 0)}）\n\n"
            "确认后会扫描公众号 images 目录，仅清理不被任何保留文章引用的独占图片，"
            "共享图片不会删除。\n\n"
            "文件将移入 macOS 废纸篓，并生成 CSV 审计清单。"
        )
        result = self._alert("确认清理已读文章缓存？", message, ["确认清理", "取消"])
        if result != NSAlertFirstButtonReturn:
            self._set_busy_dot(False)
            self.status_text = "已取消清理"
            return
        self._start_cleanup_job()

    def _start_cleanup_job(self):
        self._cleanup_busy = True
        self.status_text = "正在启动清理任务…"
        self._set_busy_dot(True)

        def _run():
            try:
                self._api_request(
                    "POST",
                    "/context-cleanup/job",
                    {"confirmed": True, "include_images": True},
                    timeout=30,
                )
            except Exception as exc:
                self._cleanup_busy = False
                self.status_text = "清理启动失败"
                self.dot_color = NSColor.colorWithCalibratedRed_green_blue_alpha_(
                    0.94, 0.27, 0.27, 1.0
                )
                self.view.setNeedsDisplay_(True)
                _notify("清理文章缓存失败", str(exc)[:160], "")
                return

            last_text = ""
            poll_errors = 0
            while True:
                time.sleep(2.0)
                try:
                    job = self._api_request(
                        "GET", "/context-cleanup/job", timeout=30
                    ) or {}
                    poll_errors = 0
                except Exception:
                    poll_errors += 1
                    if poll_errors >= 150:
                        self._cleanup_busy = False
                        self.status_text = "清理进度查询中断"
                        self._set_busy_dot(False)
                        return
                    continue

                if job.get("running"):
                    text = _cleanup_progress_text(job.get("progress"))
                    if text != last_text:
                        last_text = text
                        self.status_text = text
                        self.view.setNeedsDisplay_(True)
                    continue

                self._cleanup_busy = False
                error = str(job.get("error") or "")
                if error:
                    self.status_text = "文章清理失败"
                    self.dot_color = NSColor.colorWithCalibratedRed_green_blue_alpha_(
                        0.94, 0.27, 0.27, 1.0
                    )
                    self.view.setNeedsDisplay_(True)
                    _notify("清理文章缓存失败", error[:180], "")
                    return

                result = job.get("result") or {}
                moved = int(result.get("moved_files") or 0)
                failed = int(result.get("failed_files") or 0)
                size_text = _format_bytes(result.get("moved_bytes") or 0)
                if failed:
                    self.status_text = f"清理完成：移动 {moved} 个，失败 {failed}"
                    self.dot_color = NSColor.colorWithCalibratedRed_green_blue_alpha_(
                        0.96, 0.62, 0.04, 1.0
                    )
                else:
                    self.status_text = f"已清理 {moved} 个文件 · {size_text}"
                    self.dot_color = NSColor.colorWithCalibratedRed_green_blue_alpha_(
                        0.13, 0.77, 0.37, 1.0
                    )
                self.view.setNeedsDisplay_(True)
                _notify(
                    "文章缓存清理完成",
                    f"移动 {moved} 个文件（{size_text}）"
                    + (f"，失败 {failed} 个" if failed else ""),
                    "审计清单见 data/context_cleanup/",
                )
                return

        threading.Thread(target=_run, daemon=True).start()

    def offline_download(self):
        """离线下载未读或已收藏文章到本地 context（与网页同款后台任务）。"""
        if self._offline_busy:
            self.status_text = "离线下载进行中，可在网页查看进度"
            return
        if self._offline_preview_pending:
            return
        self._offline_preview_pending = True
        self._offline_preview_data = None
        self._offline_preview_error = None
        self.status_text = "正在扫描待离线下载文章…"
        self._set_busy_dot(True)

        def _preview():
            try:
                data = self._api_request(
                    "GET", "/offline-download/preview", timeout=180
                )
                self._offline_preview_data = data or {}
            except Exception as exc:
                self._offline_preview_error = str(exc)

        threading.Thread(target=_preview, daemon=True).start()

    def _pump_offline_dialog(self):
        self._offline_preview_pending = False
        data = self._offline_preview_data or {}
        error = self._offline_preview_error
        self._offline_preview_data = None
        self._offline_preview_error = None
        if error:
            self._set_busy_dot(False)
            self.status_text = "离线下载扫描失败"
            self._alert("扫描离线下载清单失败", str(error)[:500], ["知道了"])
            return
        pending = int(data.get("pending_articles") or 0)
        if pending <= 0:
            self._set_busy_dot(False)
            self.status_text = "未读/收藏文章均已有本地缓存"
            self._alert(
                "无需下载",
                "未读或已收藏的文章均已有本地离线 HTML。\n"
                f"范围内文章：{int(data.get('total_articles') or 0)} 篇",
                ["好"],
            )
            return
        free_bytes = int(data.get("free_bytes") or 0)
        est_bytes = int(data.get("estimated_bytes") or 0)
        message = (
            "下载范围：未读或已收藏的文章（HTML + 本地图片）\n"
            f"范围内文章：{int(data.get('total_articles') or 0)} 篇，"
            f"本地已有：{int(data.get('existing_html') or 0)} 篇（自动跳过）\n"
            f"本次待下载：{pending} 篇\n"
            f"预计新增占用：约 {_format_bytes(est_bytes)}\n"
            f"磁盘剩余：{_format_bytes(free_bytes)}\n\n"
        )
        if free_bytes < est_bytes:
            min_free = _format_bytes(data.get("min_free_bytes") or 0)
            message += f"磁盘剩余小于预计占用，剩余不足 {min_free} 时任务会自动停止。\n\n"
        message += "下载会限速逐篇抓取，可在网页查看进度或停止任务。"
        result = self._alert(
            "确认离线下载未读/收藏文章？", message, ["开始下载", "取消"]
        )
        if result != NSAlertFirstButtonReturn:
            self._set_busy_dot(False)
            self.status_text = "已取消离线下载"
            return
        self._start_offline_job()

    def _start_offline_job(self):
        self._offline_busy = True
        self.status_text = "正在启动离线下载任务…"
        self._set_busy_dot(True)

        def _run():
            try:
                self._api_request(
                    "POST",
                    "/offline-download/job",
                    {"confirmed": True},
                    timeout=30,
                )
            except Exception as exc:
                self._offline_busy = False
                self.status_text = "离线下载启动失败"
                self.dot_color = NSColor.colorWithCalibratedRed_green_blue_alpha_(
                    0.94, 0.27, 0.27, 1.0
                )
                self.view.setNeedsDisplay_(True)
                _notify("离线下载启动失败", str(exc)[:160], "")
                return

            last_text = ""
            poll_errors = 0
            while True:
                time.sleep(2.0)
                try:
                    job = self._api_request(
                        "GET", "/offline-download/job", timeout=30
                    ) or {}
                    poll_errors = 0
                except Exception:
                    poll_errors += 1
                    if poll_errors >= 150:
                        self._offline_busy = False
                        self.status_text = "离线下载进度查询中断"
                        self._set_busy_dot(False)
                        return
                    continue

                if job.get("running"):
                    text = _offline_progress_text(job.get("progress"))
                    if text != last_text:
                        last_text = text
                        self.status_text = text
                        self.view.setNeedsDisplay_(True)
                    continue

                self._offline_busy = False
                error = str(job.get("error") or "")
                if error:
                    self.status_text = "离线下载失败"
                    self.dot_color = NSColor.colorWithCalibratedRed_green_blue_alpha_(
                        0.94, 0.27, 0.27, 1.0
                    )
                    self.view.setNeedsDisplay_(True)
                    _notify("离线下载失败", error[:180], "")
                    return

                result = job.get("result") or {}
                downloaded = int(result.get("downloaded") or 0)
                skipped = int(result.get("skipped") or 0)
                failed = int(result.get("failed") or 0)
                reason = str(result.get("stop_reason") or "")
                if result.get("cancelled"):
                    self.status_text = f"离线下载已停止：已保存 {downloaded} 篇"
                    self.dot_color = NSColor.colorWithCalibratedRed_green_blue_alpha_(
                        0.96, 0.62, 0.04, 1.0
                    )
                    subtitle = f"已保存 {downloaded} 篇，失败 {failed} 篇"
                    message = "可重新点击图标继续下载，本地已有文件会自动跳过"
                elif reason:
                    self.status_text = f"离线下载中断：已保存 {downloaded} 篇"
                    self.dot_color = NSColor.colorWithCalibratedRed_green_blue_alpha_(
                        0.96, 0.62, 0.04, 1.0
                    )
                    subtitle = f"已保存 {downloaded} 篇，失败 {failed} 篇"
                    message = reason[:180]
                elif failed:
                    self.status_text = f"离线下载完成：成功 {downloaded}，失败 {failed}"
                    self.dot_color = NSColor.colorWithCalibratedRed_green_blue_alpha_(
                        0.96, 0.62, 0.04, 1.0
                    )
                    subtitle = f"成功 {downloaded} 篇，跳过 {skipped} 篇，失败 {failed} 篇"
                    message = "失败文章可稍后重新启动重试"
                else:
                    self.status_text = f"离线下载完成：{downloaded} 篇"
                    self.dot_color = NSColor.colorWithCalibratedRed_green_blue_alpha_(
                        0.13, 0.77, 0.37, 1.0
                    )
                    subtitle = f"成功 {downloaded} 篇"
                    if skipped:
                        subtitle += f"，跳过 {skipped} 篇"
                    message = "全部待下载文章已处理"
                self.view.setNeedsDisplay_(True)
                _notify("离线下载结束", subtitle, message)
                return

        threading.Thread(target=_run, daemon=True).start()

    def auto_read(self):
        """AI 确认候选并自动标记已读（与网页「AI 确认候选并已读」同一任务）。"""
        if self._ai_busy:
            self.status_text = "AI 标记任务进行中，可在网页查看进度"
            return
        result = self._alert(
            "AI 确认候选并自动标记已读",
            "对规则候选调用本机 AI 逐条确认：\n"
            "• 确认的文章写入标签并真实标记为已读\n"
            "• AI 无效或低置信时使用规则兜底\n"
            "• 已收藏文章始终保护，不会标记\n\n"
            "建议先处理 100 篇试点；处理全部候选耗时较长。\n"
            "「仅新增」只扫上次完整扫描之后新入库的未读文章。",
            ["先处理 100 篇", "处理全部候选", "仅新增（增量）", "取消"],
        )
        if result == NSAlertFirstButtonReturn:
            max_articles = 100
            scan_mode = "full"
        elif result == NSAlertSecondButtonReturn:
            max_articles = 0
            scan_mode = "full"
        elif result == NSAlertThirdButtonReturn:
            max_articles = 0
            scan_mode = "incremental"
        else:
            self.status_text = "已取消 AI 标记"
            return
        self._start_ai_job(max_articles, scan_mode)

    def _start_ai_job(self, max_articles, scan_mode="full"):
        self._ai_busy = True
        self.status_text = "正在启动 AI 标记任务…"
        self._set_busy_dot(True)

        def _run():
            try:
                self._api_request(
                    "POST",
                    "/labels/ai-candidate-job",
                    {
                        "max_articles": max_articles,
                        "batch_size": 100,
                        "scan_mode": scan_mode,
                    },
                    timeout=30,
                )
            except Exception as exc:
                self._ai_busy = False
                self.pet_active = False
                self.pet_phase = 0.0
                self.status_text = "AI 标记启动失败"
                self.dot_color = NSColor.colorWithCalibratedRed_green_blue_alpha_(
                    0.94, 0.27, 0.27, 1.0
                )
                self.view.setNeedsDisplay_(True)
                _notify("AI 自动标记已读失败", str(exc)[:160], "")
                return

            last_text = ""
            poll_errors = 0
            while True:
                time.sleep(3.0)
                try:
                    job = self._api_request(
                        "GET", "/labels/ai-candidate-job", timeout=30
                    ) or {}
                    poll_errors = 0
                except Exception:
                    poll_errors += 1
                    if poll_errors >= 150:
                        self._ai_busy = False
                        self.pet_active = False
                        self.pet_phase = 0.0
                        self.status_text = "AI 进度查询中断"
                        self._set_busy_dot(False)
                        return
                    continue

                if job.get("running"):
                    text = _ai_progress_text(job.get("progress"))
                    if text != last_text:
                        last_text = text
                        self.status_text = text
                        # AI 任务进行中，让罗小黑也跳起来
                        self.pet_active = True
                        self.dot_color = NSColor.colorWithCalibratedRed_green_blue_alpha_(
                            0.96, 0.62, 0.04, 1.0
                        )
                        self.view.setNeedsDisplay_(True)
                    continue

                self._ai_busy = False
                self.pet_active = False
                self.pet_phase = 0.0
                error = str(job.get("error") or "")
                if error:
                    self.status_text = "AI 标记失败"
                    self.dot_color = NSColor.colorWithCalibratedRed_green_blue_alpha_(
                        0.94, 0.27, 0.27, 1.0
                    )
                    self.view.setNeedsDisplay_(True)
                    _notify("AI 自动标记已读失败", error[:180], "")
                    return

                summary = job.get("summary") or {}
                stats = summary.get("llm_stats") or {}
                confirmed = int(stats.get("confirmed") or 0)
                fallback = int(stats.get("fallback") or 0)
                failed = int(stats.get("failed") or 0)
                marked = int(summary.get("read_will_mark") or 0)
                candidates = int(summary.get("candidate_articles") or 0)
                self.status_text = (
                    f"AI 已读完成：确认 {confirmed} · 兜底 {fallback} · 标记 {marked}"
                )
                if failed:
                    self.dot_color = NSColor.colorWithCalibratedRed_green_blue_alpha_(
                        0.96, 0.62, 0.04, 1.0
                    )
                else:
                    self.dot_color = NSColor.colorWithCalibratedRed_green_blue_alpha_(
                        0.13, 0.77, 0.37, 1.0
                    )
                self.view.setNeedsDisplay_(True)
                _notify(
                    "AI 候选标记已读完成",
                    f"候选 {candidates} 篇，AI 确认 {confirmed}，规则兜底 {fallback}",
                    f"标记已读 {marked} 篇" + (f"，失败 {failed}" if failed else ""),
                )
                return

        threading.Thread(target=_run, daemon=True).start()

    def quit_app(self):
        owner = getattr(self, "owner", None)
        if owner is not None and hasattr(owner, "_shutdown"):
            # 与 SIGTERM 共用退出语义：清同步意图、写正常退出标记、回收子进程。
            owner._shutdown()
        else:
            try:
                from sub import runtime_state
                runtime_state.clear_sync_requested()
                runtime_state.mark_clean_quit()
            except Exception:
                pass
            for process in self.processes:
                if process.is_alive():
                    process.terminate()
        self.app.terminate_(None)


def run_floating(status_queue, wake_event, processes, port, owner=None):
    """显示原生透明悬浮球；AppKit 不可用时返回 False。"""
    try:
        app = FloatingApp(status_queue, wake_event, processes, port, owner=owner)
    except Exception as exc:
        print(f"[floating] 无法启动悬浮窗：{exc}", flush=True)
        return False
    app.run()
    return True
