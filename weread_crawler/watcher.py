import json
import os
import plistlib
import subprocess
import sys
import time

from . import config
from .crawler import Crawler, FileLock
from .session import WeReadSession
from .store import open_store

STATE_PATH = config.CONFIG_DIR / "watch_state.json"


def _log(message):
    line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {message}"
    print(line, flush=True)


def _last_run_at():
    try:
        data = json.loads(STATE_PATH.read_text("utf-8"))
        return float(data.get("last_run_at") or 0)
    except (OSError, ValueError):
        return 0.0


def _mark_run():
    try:
        STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
        STATE_PATH.write_text(json.dumps({"last_run_at": time.time()}), "utf-8")
    except OSError:
        pass


def is_app_running():
    # 只按进程名精确匹配，避免把命令行里带 "WeRead" 的其它进程误判为 App 已启动。
    result = subprocess.run(
        ["pgrep", "-x", config.WEREAD_APP_NAME],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    return result.returncode == 0


def _run_once(reason, cooldown_minutes=5, max_pages=1, with_content=True, account=None,
              max_new_articles=config.DEFAULT_MAX_NEW_ARTICLES, full=False):
    last = _last_run_at()
    if cooldown_minutes and last and time.time() - last < cooldown_minutes * 60:
        _log(f"距上次同步不足 {cooldown_minutes} 分钟，跳过本次触发")
        return False, False
    session = WeReadSession()
    store = open_store()
    crawler = Crawler(session, store=store)
    cap_hit = False
    failed = False
    try:
        with FileLock():
            _log(f"触发同步：{reason}")
            result = crawler.sync(
                account_filter=account,
                max_pages=max_pages,
                with_content=with_content,
                full=full,
                interactive=True,
                max_new_articles=max_new_articles,
            )
            _mark_run()
            cap_hit = bool(result.get("cap_hit"))
            _log(f"同步结束：新增 {result['new_articles']} 篇")
    except RuntimeError as exc:
        _log(f"跳过本次触发：{exc}")
    except Exception as exc:
        _log(f"同步失败：{exc}")
        failed = True
    finally:
        store.close()
    return cap_hit, failed


def _run_until_done(reason, cooldown_minutes, max_pages, with_content, account,
                    max_new_articles, full=False):
    """单次触发先跑一轮；若因单次上限提前结束，则后台继续，直到补完。"""
    rounds = 0
    failures = 0
    while True:
        cap_hit, failed = _run_once(
            reason if rounds == 0 else f"{reason}（续跑 {rounds}）",
            cooldown_minutes if rounds == 0 else 0,
            max_pages, with_content, account, max_new_articles, full,
        )
        if failed:
            failures += 1
            if failures >= 3:
                _log("连续 3 次同步失败，等待下次触发")
                return
            delay = 60 * failures
            _log(f"同步失败，{delay} 秒后重试（{failures}/3）")
            time.sleep(delay)
            continue
        failures = 0
        if not cap_hit:
            return
        rounds += 1
        time.sleep(60)


def watch(interval=2.0, run_on_start=False, cooldown_minutes=5, max_pages=1,
          with_content=True, account=None, max_new_articles=config.DEFAULT_MAX_NEW_ARTICLES,
          full=False):
    _log(f"开始监听「微信读书」App 启动（间隔 {interval}s）")
    running = is_app_running()
    if running and run_on_start:
        # 显式启动/安装后立即同步一次，不受冷却时间影响
        _run_until_done("App 已在运行", 0, max_pages, with_content, account,
                        max_new_articles, full)
    while True:
        try:
            current = is_app_running()
            if current != running:
                _log(f"App 状态：{'运行中' if current else '未运行'}")
            if current and not running:
                _run_until_done("检测到微信读书启动", cooldown_minutes, max_pages,
                                with_content, account, max_new_articles, full)
            running = current
            time.sleep(max(interval, 0.5))
        except KeyboardInterrupt:
            _log("监听已停止")
            return
        except Exception as exc:
            _log(f"监听循环异常：{exc}")
            time.sleep(5)


def install_agent(interval=2.0, cooldown_minutes=5, max_pages=1, with_content=True,
                  account=None, max_new_articles=config.DEFAULT_MAX_NEW_ARTICLES,
                  full=False):
    config.LAUNCH_AGENT_PATH.parent.mkdir(parents=True, exist_ok=True)
    arguments = [
        sys.executable,
        "-m",
        "weread_crawler",
        "watch",
        "--interval",
        str(interval),
        "--cooldown",
        str(cooldown_minutes),
        "--max-pages",
        str(max_pages),
        "--max-new",
        str(max_new_articles),
        "--run-on-start",
    ]
    if not with_content:
        arguments.append("--no-content")
    if account:
        arguments.extend(["--account", str(account)])
    if full:
        arguments.append("--full")
    payload = {
        "Label": config.LAUNCH_AGENT_LABEL,
        "ProgramArguments": arguments,
        "WorkingDirectory": str(config.PROJECT_ROOT),
        "EnvironmentVariables": {
            "PYTHONPATH": str(config.PROJECT_ROOT),
            "PYTHONUNBUFFERED": "1",
            "PATH": os.environ.get("PATH", "/usr/local/bin:/opt/homebrew/bin:/usr/bin:/bin"),
        },
        "RunAtLoad": True,
        "KeepAlive": True,
        "StandardOutPath": str(config.LOG_PATH),
        "StandardErrorPath": str(config.LOG_PATH),
    }
    config.LAUNCH_AGENT_PATH.write_bytes(plistlib.dumps(payload))
    uid = os.getuid()
    subprocess.run(
        ["launchctl", "bootout", f"gui/{uid}", str(config.LAUNCH_AGENT_PATH)],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    result = subprocess.run(
        ["launchctl", "bootstrap", f"gui/{uid}", str(config.LAUNCH_AGENT_PATH)],
        capture_output=True,
        text=True,
    )
    if not config.LAUNCH_AGENT_PATH.exists():
        config.LAUNCH_AGENT_PATH.write_bytes(plistlib.dumps(payload))
    subprocess.run(
        ["launchctl", "enable", f"gui/{uid}/{config.LAUNCH_AGENT_LABEL}"],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    if result.returncode != 0:
        raise RuntimeError(f"launchctl bootstrap 失败：{result.stderr.strip()}")
    return config.LAUNCH_AGENT_PATH


def uninstall_agent():
    uid = os.getuid()
    if config.LAUNCH_AGENT_PATH.exists():
        subprocess.run(
            ["launchctl", "bootout", f"gui/{uid}", str(config.LAUNCH_AGENT_PATH)],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        config.LAUNCH_AGENT_PATH.unlink()
        return True
    return False
