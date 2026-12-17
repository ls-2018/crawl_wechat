import math
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

import objc
from AppKit import (
    NSAffineTransform,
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
    NSWindow,
)
from Foundation import NSString, NSTimer

COLLAPSED = 144
EXPANDED_W = 360
EXPANDED_H = 286
PET_SIZE = 118
PET_FRAMES = 12
PET_FRAME_SECONDS = 0.08
ORBIT_RADIUS = 87
ICON_HIT = 23


def _notify(title, subtitle, message):
    def esc(value):
        return str(value).replace("\\", "\\\\").replace('"', '\\"')

    script = (
        f'display notification "{esc(message)}" '
        f'with title "{esc(title)}" subtitle "{esc(subtitle)}"'
    )
    try:
        subprocess.run(["osascript", "-e", script], check=False, timeout=5)
    except Exception as exc:
        print(f"[floating] 通知发送失败：{exc}", flush=True)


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
        self.icon_scales = [1.0] * 6

        self.text_shadow = NSShadow.alloc().init()
        self.text_shadow.setShadowColor_(
            NSColor.colorWithCalibratedWhite_alpha_(0.0, 0.65)
        )
        self.text_shadow.setShadowBlurRadius_(4.0)
        self.text_shadow.setShadowOffset_(NSMakeSize(0, -1))

        self.icons = [
            {"kind": "house", "hint": "打开 Web 页面", "angle": 135, "action": self.open_web},
            {"kind": "weread", "hint": "打开微信读书", "angle": 45, "action": self.open_weread},
            {"kind": "sync", "hint": "立即同步", "angle": 225, "action": self.sync_now},
            {"kind": "close", "hint": "退出", "angle": 315, "action": self.quit_app},
            {"kind": "export", "hint": "导出微信公众号清单", "angle": 180,
             "action": self.export_mp},
            {"kind": "group", "hint": "整理公众号分组", "angle": 0,
             "action": self.group_mp},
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
        add("导出微信公众号清单", "exportMp:")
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
                target = 1.12 if hovered else 1.0
                self.icon_scales[index] += (
                    target - self.icon_scales[index]
                ) * 0.22
                breathe = 1.0 + 0.015 * math.sin(self.tick * 2.6 + index)
                self._draw_icon_button(
                    x,
                    y,
                    icon["kind"],
                    pop * self.icon_scales[index] * breathe,
                    appear,
                    hovered,
                )

        if progress > 0.8 and self.hover_index is not None:
            self._draw_text(
                self.icons[self.hover_index]["hint"],
                cx, 26, self.status_font, self.status_color,
            )

    # ---------- 图标按钮 ----------
    def _draw_icon_button(self, cx, cy, kind, scale, alpha, hovered):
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
        else:
            NSColor.colorWithCalibratedWhite_alpha_(
                1.0, 0.24 * alpha
            ).setStroke()
        circle.setLineWidth_(1.0)
        circle.stroke()

        self._draw_icon_glyph(kind, cx, cy, scale, alpha)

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
            transform.rotateByDegrees_(self.tick * 45.0)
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
            pass
        # sync 子进程通过 intent 文件唤醒；不要在这里获取跨进程事件锁。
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
