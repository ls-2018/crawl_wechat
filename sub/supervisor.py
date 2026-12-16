# -*- coding: utf-8 -*-
"""launchd 用户级看护：主 app 崩溃/卡死後自动恢复。

正常退出通过 runtime_state.QUIT_PATH 阻止自动重开；用户再次手动打开
app 时清除该标记。看护自身由 launchd 在异常退出后重启。
"""
import os
import plistlib
import subprocess
import sys
import time
import urllib.request
from pathlib import Path

LABEL = "com.local.wechat-mp-crawler.supervisor"
PLIST_PATH = Path.home() / "Library" / "LaunchAgents" / f"{LABEL}.plist"
LOG_PATH = Path.home() / ".wechat_crawler" / "logs" / "supervisor.log"
APP_PATH = Path("/Applications/微信公众号.app")
APP_BIN = APP_PATH / "Contents" / "MacOS" / "微信公众号"
HEALTH_URL = "http://127.0.0.1:13001/health"
INTERVAL = 45
FAIL_LIMIT = 3
START_GRACE = 120


def _log(message):
    print(f"[supervisor] {message}", flush=True)


def _plist_payload():
    return {
        "Label": LABEL,
        "ProgramArguments": [
            str(APP_BIN), "-c",
            "from sub.supervisor import run_forever; run_forever()",
        ],
        "WorkingDirectory": str(APP_PATH / "Contents" / "Resources" / "app"),
        "EnvironmentVariables": {
            "WEREAD_LAUNCH": "1",
            "PYTHONUNBUFFERED": "1",
            "PATH": "/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin",
        },
        "RunAtLoad": True,
        "KeepAlive": {"SuccessfulExit": False},
        "ThrottleInterval": 30,
        "ProcessType": "Background",
        "StandardOutPath": str(LOG_PATH),
        "StandardErrorPath": str(LOG_PATH),
    }


def ensure_installed():
    """幂等安装/更新 LaunchAgent；已加载时不重启看护进程。"""
    if not APP_BIN.exists():
        return False
    try:
        PLIST_PATH.parent.mkdir(parents=True, exist_ok=True)
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        payload = plistlib.dumps(_plist_payload())
        changed = (not PLIST_PATH.exists()
                   or PLIST_PATH.read_bytes() != payload)
        if changed:
            tmp = PLIST_PATH.with_suffix(".plist.tmp")
            tmp.write_bytes(payload)
            os.replace(tmp, PLIST_PATH)
        uid = os.getuid()
        loaded = subprocess.run(
            ["launchctl", "print", f"gui/{uid}/{LABEL}"],
            capture_output=True, timeout=10,
        ).returncode == 0
        if not loaded:
            result = subprocess.run(
                ["launchctl", "bootstrap", f"gui/{uid}", str(PLIST_PATH)],
                capture_output=True, text=True, timeout=20,
            )
            if result.returncode != 0 and "already bootstrapped" not in result.stderr:
                _log(f"launchd 加载失败：{result.stderr.strip()[:200]}")
                return False
        else:
            # 每次 app 启动重启看护，确保替换 .app 后不会继续运行旧代码。
            subprocess.run(["launchctl", "kickstart", "-k",
                            f"gui/{uid}/{LABEL}"],
                           capture_output=True, timeout=20)
        subprocess.run(["launchctl", "enable", f"gui/{uid}/{LABEL}"],
                       capture_output=True, timeout=10)
        return True
    except Exception as exc:
        _log(f"安装看护失败：{exc}")
        return False


def uninstall():
    uid = os.getuid()
    subprocess.run(["launchctl", "bootout", f"gui/{uid}/{LABEL}"],
                   capture_output=True, timeout=20)
    try:
        PLIST_PATH.unlink()
    except FileNotFoundError:
        pass


def _healthy():
    from sub import runtime_state

    try:
        with urllib.request.urlopen(HEALTH_URL, timeout=8) as response:
            if response.status != 200:
                return False
    except Exception:
        return False
    # Web 子进程可能在主 app 崩溃后仍存活；必须同时确认主进程在写心跳。
    hb = runtime_state.read_main_heartbeat()
    if not hb or hb.get("pid") == os.getpid():
        return False
    try:
        if not _pid_alive(int(hb["pid"])):
            return False
        return time.monotonic() - float(hb["mono"]) <= 180
    except (KeyError, TypeError, ValueError):
        return False


def _app_pids():
    """只匹配本 app 的主/子进程，排除看护自身和导出脚本。"""
    try:
        out = subprocess.run(["/bin/ps", "-axo", "pid=,command="],
                             capture_output=True, text=True, timeout=10).stdout
    except Exception:
        return []
    pids = []
    for line in out.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2:
            continue
        pid, command = int(parts[0]), parts[1]
        if pid == os.getpid() or "sub.supervisor" in command:
            continue
        is_main = command == str(APP_BIN)
        is_worker = (command.startswith(str(APP_BIN) + " ")
                     and "multiprocessing." in command)
        if is_main or is_worker:
            pids.append(pid)
    return pids


def _terminate_unresponsive():
    from sub import runtime_state

    was_sync_requested = runtime_state.sync_requested()
    pids = _app_pids()
    if not pids:
        return
    _log(f"结束无响应 app 进程：{pids}")
    for pid in pids:
        try:
            os.kill(pid, 15)
        except ProcessLookupError:
            pass
        except OSError:
            pass
    deadline = time.time() + 10
    while time.time() < deadline:
        alive = [pid for pid in pids if _pid_alive(pid)]
        if not alive:
            break
        time.sleep(0.5)
    for pid in pids:
        if _pid_alive(pid):
            try:
                os.kill(pid, 9)
            except OSError:
                pass
    # 这是故障恢复，不是用户退出：恢复同步意图并移除正常退出标记。
    runtime_state.consume_clean_quit()
    if was_sync_requested:
        runtime_state.mark_sync_requested("supervisor-recovery")


def _pid_alive(pid):
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True


def _launch():
    try:
        result = subprocess.run(["/usr/bin/open", "-g", str(APP_PATH)],
                                capture_output=True, text=True, timeout=20)
        if result.returncode == 0:
            _log("已拉起微信公众号 app")
            return True
        _log(f"open 失败：{result.stderr.strip()[:200]}")
    except Exception as exc:
        _log(f"open 异常：{exc}")
    return False


def run_forever():
    from sub import runtime_state

    # 单实例，避免重复 bootstrap/手动运行造成多个看护同时重启 app。
    import fcntl

    runtime_state.RUN_DIR.mkdir(parents=True, exist_ok=True)
    lock_handle = open(runtime_state.LOCK_PATH, "w")
    try:
        fcntl.flock(lock_handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        _log("已有看护实例，退出")
        return

    failures = 0
    last_launch = 0.0
    _log("看护已启动")
    while True:
        try:
            if runtime_state.clean_quit_active():
                failures = 0
                time.sleep(INTERVAL)
                continue
            if _healthy():
                failures = 0
                time.sleep(INTERVAL)
                continue
            if time.monotonic() - last_launch < START_GRACE:
                time.sleep(INTERVAL)
                continue
            failures += 1
            _log(f"健康检查失败 {failures}/{FAIL_LIMIT}")
            if failures >= FAIL_LIMIT:
                _terminate_unresponsive()
                time.sleep(2)
                if _launch():
                    last_launch = time.monotonic()
                failures = 0
        except Exception as exc:
            _log(f"看护循环异常：{exc}")
        time.sleep(INTERVAL)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "--install":
        print("installed" if ensure_installed() else "failed")
    elif len(sys.argv) > 1 and sys.argv[1] == "--uninstall":
        uninstall()
        print("uninstalled")
    else:
        run_forever()
