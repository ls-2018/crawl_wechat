# -*- coding: utf-8 -*-
import sys

# 保持 .app 签名密封：任何运行期模块都不得在 Contents/Resources 写 pyc。
sys.dont_write_bytecode = True

import atexit
import multiprocessing
import os
import signal
import subprocess
import sys
import threading
import time

# 全部日志输出加 [HH:MM:SS] 时间前缀（子进程在各自模块里也会装）
from weread_crawler.logstamp import install as _install_logstamp

_install_logstamp()

# 退出时 multiprocessing 资源追踪器会把子进程遗留的信号量当作泄漏告警，
# 将其加入解释器警告参数，使追踪器子进程也忽略这一条
_LEAK_WARNING = "ignore::UserWarning"
if _LEAK_WARNING not in sys.warnoptions:
    sys.warnoptions.append(_LEAK_WARNING)

import pymysql

from sub.config import db_host, db_password, db_port, db_user, query_db
from sub.crawl import run_crawl
from sub.floating import run_floating
from sub.server import run_server

WEB_PORT = 13001


def acquire_single_instance_lock():
    """保证只有一个 main.py 实例：两个进程会互相干扰（双倍请求触发风控）。"""
    import fcntl
    from weread_crawler.config import CONFIG_DIR

    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    handle = open(CONFIG_DIR / "main.lock", "w")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        return None
    return handle


MYSQL_CONTAINER = "crawl-wechat-mysql"


def ensure_mysql_container():
    """程序启动/恢复时确保 MySQL 容器运行（先修 init.sql，再 start，坏则重建）。"""
    from weread_crawler.backup import find_docker
    from weread_crawler.init_sql import ensure_init_sql

    # init.sql 是容器绑定挂载源；缺失时 Docker 会补建成目录导致起不来
    if not ensure_init_sql():
        return
    try:
        docker = find_docker()
    except Exception:
        print("[main] 未检测到 docker，跳过容器自动启动", flush=True)
        return
    try:
        running = subprocess.run(
            [docker, "ps", "--format", "{{.Names}}"],
            capture_output=True, text=True, timeout=10,
        ).stdout.split()
        if MYSQL_CONTAINER in running:
            return
        existing = subprocess.run(
            [docker, "ps", "-a", "--format", "{{.Names}}"],
            capture_output=True, text=True, timeout=10,
        ).stdout.split()
        if MYSQL_CONTAINER in existing:
            r = subprocess.run([docker, "start", MYSQL_CONTAINER],
                               capture_output=True, text=True, timeout=60)
            if r.returncode == 0:
                return
            # 挂载损坏（如 init.sql 曾变目录）等：删容器重建，数据目录在磁盘上不受影响
            print(f"[main] 容器启动失败（{r.stderr.strip()[:120]}），重建容器…",
                  flush=True)
            subprocess.run([docker, "rm", "-f", MYSQL_CONTAINER],
                           capture_output=True, timeout=30)
        compose = os.getenv("WEREAD_COMPOSE_FILE", "")
        if compose and os.path.exists(compose):
            print("[main] MySQL 容器未运行，自动启动（docker compose up -d）…",
                  flush=True)
            subprocess.run([docker, "compose", "-f", compose, "up", "-d"],
                           check=False, timeout=180)
        else:
            print("[main] 无 compose 文件，用 docker run 创建容器…", flush=True)
            data_dir = os.path.expanduser("~/.wechat_crawler/mysql")
            os.makedirs(data_dir, exist_ok=True)
            subprocess.run(
                [docker, "run", "-d", "--name", MYSQL_CONTAINER,
                 "-p", "37189:3306",
                 "-e", "MYSQL_ROOT_PASSWORD=wechat123",
                 "-e", "MYSQL_DATABASE=wechat_query",
                 "-v", f"{os.path.expanduser('~/.wechat_crawler/conf')}/init.sql:"
                       "/docker-entrypoint-initdb.d/01-schema.sql:ro",
                 "-v", f"{data_dir}:/var/lib/mysql",
                 "mysql:8", "--default-authentication-plugin=mysql_native_password"],
                check=False, timeout=300,
            )
    except FileNotFoundError:
        print("[main] 未检测到 docker，跳过容器自动启动", flush=True)
    except Exception as exc:
        print(f"[main] MySQL 容器自动启动失败：{exc}", flush=True)


def db_watchdog(interval=30):
    """运行期自动检测 DB：连接断开时自动拉起 MySQL 容器并等待恢复。

    数据库操作本身有 ping(reconnect=True) 自动重连，这里负责容器级恢复。
    """
    import pymysql

    def _ok():
        try:
            pymysql.connect(
                host=db_host, port=db_port, user=db_user,
                password=db_password, charset="utf8mb4",
                connect_timeout=3,
            ).close()
            return True
        except Exception:
            return False

    while True:
        if not _ok():
            print("[main] 检测到数据库断开，自动恢复容器…", flush=True)
            ensure_mysql_container()
            for _ in range(60):  # 最多等 5 分钟恢复
                if _ok():
                    print("[main] 数据库已恢复", flush=True)
                    break
                time.sleep(5)
            else:
                print("[main] 数据库恢复超时，下个周期继续检测", flush=True)
        time.sleep(interval)


def wait_for_mysql(timeout=60):
    """等待 Docker MySQL 就绪，并确保目标数据库存在。"""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            conn = pymysql.connect(
                host=db_host,
                port=db_port,
                user=db_user,
                password=db_password,
                charset="utf8mb4",
                connect_timeout=3,
            )
            with conn.cursor() as cursor:
                cursor.execute(
                    f"CREATE DATABASE IF NOT EXISTS `{query_db}` "
                    "DEFAULT CHARACTER SET utf8mb4 COLLATE utf8mb4_unicode_ci"
                )
            conn.close()
            return True
        except Exception as exc:
            print(f"[main] 等待 MySQL（{db_host}:{db_port}）：{exc}", flush=True)
            time.sleep(2)
    return False


class CrawlApp:
    def __init__(self):
        self.queue = multiprocessing.Queue(maxsize=100)
        self.status_queue = multiprocessing.Queue(maxsize=100)
        self.wake_event = multiprocessing.Event()
        self.processes = [
            multiprocessing.Process(
                target=run_server, args=(self.queue, WEB_PORT), name="wechat-web"
            ),
            multiprocessing.Process(
                target=run_crawl,
                args=(self.queue, self.status_queue, self.wake_event),
                name="weread-sync",
            ),
        ]
        atexit.register(self._shutdown)
        self._stopping = False
        self._process_started = {id(p): time.monotonic() for p in self.processes}
        self._web_health_failures = 0
        self._last_web_health = 0.0
        self.stall_timeout = max(
            120, int(os.getenv("WEREAD_SYNC_STALL_SECONDS", "900")))

    def _shutdown(self):
        self._stopping = True
        try:
            from sub import runtime_state
            runtime_state.clear_sync_requested()
            runtime_state.mark_clean_quit()
        except Exception:
            pass
        for process in self.processes:
            if process.is_alive():
                process.terminate()
        for process in self.processes:
            process.join(timeout=3)
        for process in self.processes:
            if process.is_alive():
                process.kill()
                process.join(timeout=1)
        for queue in (self.queue, self.status_queue):
            if queue is None:
                continue
            try:
                queue.close()
                queue.join_thread()
            except Exception:
                pass

    def _on_signal(self, signum, frame):
        print(f"[main] 收到退出信号（{signum}），正在关闭…", flush=True)
        self._shutdown()
        try:
            from AppKit import NSApplication

            NSApplication.sharedApplication().terminate_(None)
        except Exception:
            os._exit(0)

    def _new_process(self, name):
        if name == "weread-sync":
            return multiprocessing.Process(
                target=run_crawl,
                args=(self.queue, self.status_queue, self.wake_event),
                name="weread-sync",
            )
        return multiprocessing.Process(
            target=run_server, args=(self.queue, WEB_PORT),
            name="wechat-web",
        )

    def _replace_process(self, index, reason, terminate=False):
        old = self.processes[index]
        print(f"[main] 重启子进程 {old.name}：{reason}", flush=True)
        if terminate and old.is_alive():
            old.terminate()
            old.join(timeout=5)
            if old.is_alive():
                old.kill()
                old.join(timeout=2)
        try:
            new = self._new_process(old.name)
            new.start()
            self.processes[index] = new
            self._process_started[id(new)] = time.monotonic()
            print(f"[main] 子进程 {new.name} 已重启（pid={new.pid}）", flush=True)
            return True
        except Exception as exc:
            print(f"[main] 重启子进程失败：{exc}", flush=True)
            return False

    def _sync_stalled(self, process):
        from sub import runtime_state

        hb = runtime_state.read_heartbeat()
        if not hb or hb.get("pid") != process.pid:
            # 新进程尚未写心跳时给它启动宽限期。
            started = self._process_started.get(id(process), time.monotonic())
            return time.monotonic() - started > self.stall_timeout
        try:
            if hb.get("mono") is not None:
                # 不受系统时间修改影响；休眠唤醒后也不易误判。
                age = time.monotonic() - float(hb["mono"])
                if age < 0:
                    return False
            else:
                age = time.time() - float(hb.get("ts") or 0)
        except (TypeError, ValueError):
            return True
        return age > self.stall_timeout

    def _web_healthy(self):
        import urllib.request

        try:
            with urllib.request.urlopen(
                    f"http://127.0.0.1:{WEB_PORT}/health", timeout=5) as resp:
                return resp.status == 200
        except Exception:
            return False

    def _watch_processes(self):
        """守护崩溃、同步卡死和 Web 假活；正常退出时不再重启。"""
        while not getattr(self, "_stopping", False):
            time.sleep(20)
            if getattr(self, "_stopping", False):
                return
            try:
                from sub import runtime_state
                runtime_state.write_main_heartbeat("watchdog")
            except Exception:
                pass
            for index, process in enumerate(list(self.processes)):
                if not process.is_alive():
                    code = process.exitcode
                    print(f"[main] 子进程 {process.name} 退出（code={code}），"
                          "5s 后自动重启", flush=True)
                    time.sleep(5)
                    if not getattr(self, "_stopping", False):
                        self._replace_process(index, f"exit={code}")
                    continue
                if process.name == "weread-sync" and self._sync_stalled(process):
                    self._replace_process(
                        index,
                        f"超过 {self.stall_timeout}s 无进展（心跳过期）",
                        terminate=True,
                    )
            # Web 端口可连接但 Flask 假死时，进程存活检查无法发现。
            now = time.monotonic()
            if now - self._last_web_health >= 60:
                self._last_web_health = now
                if self._web_healthy():
                    self._web_health_failures = 0
                else:
                    self._web_health_failures += 1
                    print("[main] Web /health 连续失败 "
                          f"{self._web_health_failures} 次", flush=True)
                    if self._web_health_failures >= 3:
                        for index, process in enumerate(self.processes):
                            if process.name == "wechat-web":
                                self._replace_process(
                                    index, "health 连续 3 次失败", terminate=True)
                                break
                        self._web_health_failures = 0

    def start(self):
        signal.signal(signal.SIGINT, self._on_signal)
        signal.signal(signal.SIGTERM, self._on_signal)
        try:
            from sub import runtime_state
            runtime_state.write_main_heartbeat("starting")
        except Exception:
            pass
        for process in self.processes:
            process.start()
        print(f"[main] Web 已启动：http://127.0.0.1:{WEB_PORT}", flush=True)
        threading.Thread(target=self._watch_processes, daemon=True).start()

        def _install_supervisor():
            try:
                from sub.supervisor import ensure_installed
                if ensure_installed():
                    print("[main] 异常退出看护已启用", flush=True)
            except Exception as exc:
                print(f"[main] 异常退出看护未启用：{exc}", flush=True)

        threading.Thread(target=_install_supervisor, daemon=True).start()
        if run_floating(
            self.status_queue, self.wake_event, self.processes, WEB_PORT,
            owner=self,
        ):
            return
        try:
            for process in self.processes:
                process.join()
        except KeyboardInterrupt:
            self._shutdown()


if __name__ == "__main__":
    lock = acquire_single_instance_lock()
    if lock is None:
        print(
            "[main] 已有实例在运行（旧进程未退出），本次启动中止。"
            "请先确认旧实例已退出，或执行：pkill -f '微信公众号.app'",
            file=sys.stderr,
        )
        sys.exit(1)

    # 拿到锁的才是真正的新实例：用户手动打开后恢复异常保活语义。
    try:
        from sub import runtime_state
        runtime_state.consume_clean_quit()
    except Exception:
        pass

    # 启动数据库定时备份（每小时，最多 10 份）
    from weread_crawler import backup

    backup.start_background()

    # 启动 DB 看门狗：运行期自动检测断连并恢复容器
    import threading

    threading.Thread(target=db_watchdog, name="db-watchdog", daemon=True).start()

    # MySQL 未运行时自动通过 docker compose 安装启动
    ensure_mysql_container()

    # 隐私权限自检（打包成 .app 后需单独授权，用于风控自动处理）：
    # 辅助功能（AX 点击）+ 屏幕录制（验证码截图识别）
    # TCC 权限检测：签名变化 / TCC 重置后强制重新引导
    #
    # 旧版只看 tcc_state 里 "是否提醒过"（key 存在即跳过）——一旦写过
    # ax_prompted: ts，无论签名重打包多少次、TCC 被重置多少次，都不再弹窗。
    # 新版把"当前权限是否 OK"也存进快照（recorded.ok），每次启动对比：
    #   current_ok != recorded.ok  → 状态变了 → 重引导
    #   以及 recorded.ok=True 但 current_ok=False → 权限被重置（最常见场景）
    try:
        import json
        from pathlib import Path

        from Quartz import CGPreflightScreenCaptureAccess

        from ApplicationServices import (
            AXIsProcessTrusted,
            AXIsProcessTrustedWithOptions,
        )

        state_path = Path.home() / ".config" / "weread-crawler" / "tcc_state.json"
        state_path.parent.mkdir(parents=True, exist_ok=True)
        try:
            tcc_state = json.loads(state_path.read_text() or "{}")
        except Exception:
            tcc_state = {}

        def _record_ok(key: str, ok: bool) -> bool:
            """返回 True 表示当前状态与记录不同（需要重引导）。"""
            prev = tcc_state.get(key) or {}
            prev_ok = prev.get("ok")
            changed = prev_ok is not None and bool(prev_ok) != bool(ok)
            # 存新快照（首次检测也记一份）
            tcc_state[key] = {"ok": bool(ok), "checked_at": time.time()}
            try:
                state_path.write_text(json.dumps(tcc_state))
            except OSError:
                pass
            return changed  # True=状态变了；False=首次检测或状态一致

        def _notify(message: str, pane: str, legacy_pane: str,
                     always_open: bool = False) -> None:
            try:
                from sub import notifications
                notifications.notify(title="微信公众号", message=message)
            except Exception:
                pass
            subprocess.run(["open", pane], capture_output=True)
            # 万一新 URL 格式不生效，再试一次旧格式
            subprocess.run(["open", legacy_pane], capture_output=True)

        def _try_ax_prompt() -> None:
            """主动触发 AX 授权弹窗（首次或签名变了才会弹系统框）。"""
            try:
                AXIsProcessTrustedWithOptions({
                    "AXTrustedCheckOptionPrompt": True,
                })
            except Exception as exc:
                print(f"[main] AX 授权弹窗不可用：{exc}", flush=True)

        # ─── 辅助功能 ────────────────────────────────────────────────
        ax_ok = bool(AXIsProcessTrusted())
        ax_changed = _record_ok("accessibility", ax_ok)
        if not ax_ok:
            print("[main] ⚠ 缺少辅助功能权限：AX 导航/识图不可用"
                  "（签名变更或 TCC 重置后会再次提醒）", flush=True)
            _try_ax_prompt()
            _notify(
                "缺少辅助功能权限，请在 系统设置→隐私与安全性→辅助功能 中勾选本应用",
                "x-apple.systempreferences:com.apple.settings.privacy"
                "?Privacy_Accessibility",
                "x-apple.systempreferences:com.apple.preference.security"
                "?Privacy_Accessibility",
            )
        elif ax_changed:
            print("[main] ✅ 辅助功能权限已恢复（与上次快照状态不同）", flush=True)

        # ─── 屏幕录制 ────────────────────────────────────────────────
        sc_ok = bool(CGPreflightScreenCaptureAccess())
        sc_changed = _record_ok("screen_capture", sc_ok)
        if not sc_ok:
            print("[main] ⚠ 缺少屏幕录制权限：验证码截图识别将跳过"
                  "（签名变更或 TCC 重置后会再次提醒）", flush=True)
            # 不调 CGRequestScreenCaptureAccess：签名变了后可能反复弹系统框
            _notify(
                "屏幕录制未授权：验证码截图识别已跳过；需要时请在系统设置中手动授权",
                "x-apple.systempreferences:com.apple.settings.privacy"
                "?Privacy_ScreenCapture",
                "x-apple.systempreferences:com.apple.preference.security"
                "?Privacy_ScreenCapture",
            )
        elif sc_changed:
            print("[main] ✅ 屏幕录制权限已恢复（与上次快照状态不同）", flush=True)
    except ImportError:
        pass

    if not wait_for_mysql():
        print(
            "[main] MySQL 未就绪，请先执行：docker compose up -d",
            file=sys.stderr,
        )
        sys.exit(1)

    # 提前建表，避免 Web 先于同步进程访问空库
    from weread_crawler.mysql_store import MySqlStore

    MySqlStore().close()
    print("[main] MySQL 已就绪", flush=True)
    CrawlApp().start()
