import os
import random
import signal
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

from weread_crawler.logstamp import install as _install_logstamp

# spawn 子进程不继承父进程包装过的 stdout，导入时自行安装时间戳（幂等）
_install_logstamp()

from weread_crawler.api import WeReadClient
from weread_crawler.crawler import Crawler, FileLock
from weread_crawler.errors import AuthExpired, RiskControl
from weread_crawler.session import WeReadSession
from weread_crawler.store import open_store


def _env_bool(name, default=False):
    value = os.getenv(name)
    if value is None:
        return default
    return value.strip().lower() in {"1", "true", "yes", "on"}


RISK_RETRY_INTERVAL = int(os.getenv("RISK_RETRY_INTERVAL", "180"))
# -2041 解除后低速爬取窗口（秒）：限流按请求速率，单发试探通过不代表
# 正常节奏的连续爬取能通过，恢复后先放慢间隔熬过观察期
RISK_SLOW_RESUME = int(os.getenv("WEREAD_RISK_SLOW_RESUME", "7200"))
# 登录态心跳续期间隔（秒）：默认 30 分钟访问一次 /web/shelf 让服务端持续下发新 wr_skey，
# 防止 24-48h 过期；0 为关闭自动心跳续期
AUTH_RENEW_INTERVAL = int(os.getenv("WEREAD_AUTH_RENEW_INTERVAL", "1800"))
# 定期自动清理间隔（秒）：默认 0=关闭；设为正数（如 600）则按间隔自动清过期 context、
# 图片缓存，清理过程中悬浮条「清理」图标会亮旋转环；也可在设置页手动点「清理」
PERIODIC_CLEANUP_INTERVAL = int(os.getenv("WEREAD_PERIODIC_CLEANUP_INTERVAL", "0"))
# 全部公众号历史补完之后，每轮全量轮扫的间隔（秒），默认 1 小时
DONE_SYNC_INTERVAL = int(os.getenv("WEREAD_DONE_SYNC_INTERVAL", "3600"))
# 深夜安静时段（小时），期间暂停爬取模拟作息；起=止 表示全天不禁用。
# 默认禁用（0/0）；需要时在 .env 设 WEREAD_QUIET_START=1 / WEREAD_QUIET_END=7
QUIET_START = int(os.getenv("WEREAD_QUIET_START", "0"))
QUIET_END = int(os.getenv("WEREAD_QUIET_END", "0"))


def _in_quiet_hours(now=None):
    """是否处于深夜安静时段（支持跨零点，如 23~7）。"""
    if QUIET_START == QUIET_END:
        return False
    now = datetime.now().hour if now is None else now
    if QUIET_START < QUIET_END:
        return QUIET_START <= now < QUIET_END
    return now >= QUIET_START or now < QUIET_END


def _display_asleep():
    """主显示器是否休眠/黑屏。休眠时窗口截图和点击必然失败，视同隐藏，
    否则求解线程会对着锁屏反复截图空转。"""
    try:
        from Quartz import CGDisplayIsAsleep, CGMainDisplayID
        return bool(CGDisplayIsAsleep(CGMainDisplayID()))
    except Exception:
        return False


def _open_weread():
    """确保微信读书运行；已运行时不调用 open，避免抢走前台焦点。

    即使用户已最小化窗口，也保持最小化；需要启动时用 -g 后台打开。
    """
    try:
        result = subprocess.run(
            ["pgrep", "-f", "WeRead.app/|微信读书.app/Contents/MacOS/微信读书"],
            check=False, capture_output=True, timeout=5,
        )
        if result.returncode == 0 and result.stdout.strip():
            return True
    except Exception:
        pass
    for name in ("微信读书", "WeRead"):
        try:
            result = subprocess.run(
                ["open", "-g", "-a", name],
                check=False,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
        except Exception:
            continue
        if result.returncode == 0:
            return True
    return False


def _check_tcc_permissions() -> tuple[bool, bool]:
    """运行时快速确认 TCC 权限状态。

    返回 (ax_ok, screen_ok)。顺便把最新状态写回 tcc_state 快照，
    让 main.py 下次启动不会把"用户已经勾上"误认为是"状态没变"。
    """
    ax_ok = False
    sc_ok = False
    try:
        from ApplicationServices import AXIsProcessTrusted
        ax_ok = bool(AXIsProcessTrusted())
    except Exception:
        pass
    try:
        from Quartz import CGPreflightScreenCaptureAccess
        sc_ok = bool(CGPreflightScreenCaptureAccess())
    except Exception:
        pass
    # 顺手更新快照（不阻塞爬虫主流程）
    try:
        import json as _json
        from pathlib import Path
        import time as _time
        sp = Path.home() / ".config" / "weread-crawler" / "tcc_state.json"
        st = {}
        if sp.exists():
            try:
                st = _json.loads(sp.read_text())
            except Exception:
                pass
        st["accessibility"] = {"ok": ax_ok, "checked_at": _time.time()}
        st["screen_capture"] = {"ok": sc_ok, "checked_at": _time.time()}
        try:
            sp.write_text(_json.dumps(st))
        except OSError:
            pass
    except Exception:
        pass
    return ax_ok, sc_ok


class Crawl:
    """定时把微信读书书架里的公众号文章同步到 MySQL。"""

    def __init__(self, queue=None, status_queue=None, wake_event=None):
        self.queue = queue
        self.status_queue = status_queue
        self.wake_event = wake_event
        self.interval = int(os.getenv("SYNC_INTERVAL", "600"))
        self.risk_hit = False
        self._solving = False
        self._solver_thread = None
        # 连续快速再触发风控的次数：服务端风控窗口热着时指数退避冷却
        self._risk_streak = 0
        # -2041 解除恢复后的低速爬取截止时刻（time.time 秒）
        self._slow_crawl_until = 0.0
        self._last_risk_at = 0.0
        self._hidden_global_hits = 0
        self._cycle_started = 0.0
        # 全部公众号历史补完标记：补完后轮扫间隔切到 DONE_SYNC_INTERVAL
        self._all_done = False
        # 同一账号连续恢复失败（搜索页假点击、无弹窗等）时临时延后，
        # 避免一个账号堵住后面全部公众号；到期后自动重试，不标记完成。
        self._account_failures = {}
        self._deferred_until = {}
        # 自动关注：进行中的 (book_id, 新名字) 集合，防同轮重复
        self._following = set()
        # 程序启动时默认不爬取：等待用户在悬浮条/Web 点「立即同步」后再开始
        self.paused = True
        # 登录态心跳续期：后台线程每 AUTH_RENEW_INTERVAL 访问一次 /web/shelf，
        # 让服务端持续通过 Set-Cookie 下发新的 wr_skey，防止静默过期
        self._last_auth_renew = 0.0
        self._start_auth_heartbeat()
        # 定期自动清理：后台线程每 PERIODIC_CLEANUP_INTERVAL 清一次过期 context、
        # 图片缓存和旧备份，清理过程中悬浮条「清理」图标会亮旋转环
        self._last_cleanup = 0.0
        self._start_periodic_cleanup()

    def _start_auth_heartbeat(self):
        """后台线程定期访问 /web/shelf，让服务端持续下发新的 wr_skey。"""
        if AUTH_RENEW_INTERVAL <= 0:
            return

        def _run():
            from sub import runtime_state
            print(f"[auth] 登录态心跳续期线程已启动，间隔 {AUTH_RENEW_INTERVAL}s",
                  flush=True)
            while True:
                # 先做续期，再从上一轮结束时刻算 interval（上一轮结束后再等）
                try:
                    # WeReadSession() 构造时已自动 _load() session.json；
                    # 旧代码调用不存在的 session.load() 抛 AttributeError，
                    # 被下面的 except 吞掉，导致心跳续期从未生效、
                    # wr_skey 24-48h 过期后被迫重新扫码
                    session = WeReadSession()
                    cookies = dict(session.cookies) if session.cookies else {}
                    wr_rt = cookies.get("wr_rt", "")
                    wr_skey = cookies.get("wr_skey", "")
                    if not wr_rt and not wr_skey:
                        print("[auth] 登录态心跳：无 cookie，跳过续期",
                              flush=True)
                    else:
                        result = session.renew()
                        if result is not None:
                            self._last_auth_renew = time.time()
                            print(f"[auth] 登录态心跳续期成功"
                                  f"（vid={str(result.get('userVid', ''))[:6]}）",
                                  flush=True)
                        else:
                            print("[auth] 登录态心跳续期失败："
                                  "wr_rt/wr_skey 都已过期", flush=True)
                            runtime_state.write_heartbeat("auth-expired")
                except Exception as exc:
                    print(f"[auth] 登录态心跳异常（忽略）：{exc}",
                          flush=True)
                time.sleep(AUTH_RENEW_INTERVAL)

        threading.Thread(target=_run, name="auth-heartbeat", daemon=True).start()

    def _start_periodic_cleanup(self):
        """后台线程每 PERIODIC_CLEANUP_INTERVAL 跑一次自动清理。

        清理动作：
        context_cleanup — 过期正文片段 + 图片缓存（已读 + 未收藏 + 超过 N 天）
        备份过期淘汰由 backup.start_background() 独立定时循环负责（每 1h）

        清理期间通过 status_queue 发 {"type": "cleanup_start"/"cleanup_done"}
        让悬浮条「清理」图标亮旋转环。
        """
        if PERIODIC_CLEANUP_INTERVAL <= 0:
            return

        def _run():
            print(f"[cleanup] 定期自动清理线程已启动，间隔 {PERIODIC_CLEANUP_INTERVAL}s",
                  flush=True)
            while True:
                # 先做清理，再从上一轮结束时刻算 interval（上一轮结束后再等）
                self._status({"type": "cleanup_start"})
                try:
                    result = {}
                    try:
                        from sub import context_cleanup
                        result = context_cleanup.execute_cleanup(
                            include_images=True,
                            progress_callback=None,
                        )
                    except Exception as exc:
                        print(f"[cleanup] context_cleanup 异常（忽略）：{exc}",
                              flush=True)
                        result = {}

                    self._last_cleanup = time.time()
                    html_deleted = result.get("deleted_candidate_html", 0)
                    img_deleted = result.get("deleted_image_files", 0)
                    moved_bytes = result.get("moved_bytes", 0)
                    print(f"[cleanup] 定期清理完成：html={html_deleted} "
                          f"images={img_deleted} moved={moved_bytes}B",
                          flush=True)
                    self._status({
                        "type": "cleanup_done",
                        "message": f"清理完成：{html_deleted} 页 / "
                                   f"{img_deleted} 图 ({moved_bytes}B)",
                    })
                except Exception as exc:
                    print(f"[cleanup] 定期清理总异常（忽略）：{exc}",
                          flush=True)
                    self._status({"type": "cleanup_done",
                                  "message": "自动清理异常已跳过"})
                time.sleep(PERIODIC_CLEANUP_INTERVAL)

        threading.Thread(target=_run, name="periodic-cleanup", daemon=True).start()

    def _status(self, message):
        try:
            from sub import runtime_state
            now = time.time()
            if now - getattr(self, "_last_progress_hb", 0) >= 10:
                self._last_progress_hb = now
                phase = (message.get("type") if isinstance(message, dict)
                         else str(message)[:24]) or "progress"
                runtime_state.write_heartbeat(
                    phase, account=(message.get("account", "")
                                    if isinstance(message, dict) else ""))
        except Exception:
            pass
        if self.status_queue is None:
            return
        try:
            # cleanup_start/done 是关键状态，必须送达 → 用 put(timeout=5)
            # 其他消息（progress 等）丢了不影响大局，继续 put_nowait
            kind = message.get("type") if isinstance(message, dict) else None
            if kind in ("cleanup_start", "cleanup_done",
                        "auth_expired", "start", "done", "error"):
                try:
                    self.status_queue.put(message, timeout=5)
                except Exception:
                    # 真满了就清一下队列再试一次关键消息
                    try:
                        while True:
                            self.status_queue.get_nowait()
                    except Exception:
                        pass
                    try:
                        self.status_queue.put_nowait(message)
                    except Exception:
                        print(f"[status] 队列已满，关键消息丢弃：{kind}",
                              flush=True)
            else:
                self.status_queue.put_nowait(message)
        except Exception:
            pass

    def _wait_with_heartbeat(self, seconds, phase="waiting"):
        """等待事件或超时，同时每 ≤15s 更新心跳；返回是否收到唤醒。"""
        from sub import runtime_state

        deadline = time.monotonic() + max(0.0, seconds)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return False
            runtime_state.write_heartbeat(phase)
            chunk = min(15.0, remaining)
            if self.wake_event is None:
                time.sleep(chunk)
                continue
            if self.wake_event.wait(chunk):
                self.wake_event.clear()
                return True

    def run(self):
        from sub import runtime_state

        # 仅首次安装/用户主动退出后保持暂停；异常重启若已有启动意图则续爬。
        if runtime_state.sync_requested():
            self.paused = False
            print("[sync] 检测到此前的自动同步状态，重启后自动续爬", flush=True)
        while True:
            # 启动默认暂停：阻塞等待「立即同步」唤醒，不发送任何请求
            if self.paused:
                runtime_state.write_heartbeat("paused")
                print("[sync] 爬虫待命：点击悬浮条「立即同步」开始爬取", flush=True)
                self._status("爬虫未启动：点击「立即同步」开始")
                if self.wake_event is not None:
                    while self.paused:
                        # 短周期等待既能响应点击，也能避免永久阻塞且无心跳。
                        if self.wake_event.wait(15):
                            self.wake_event.clear()
                            break
                        runtime_state.write_heartbeat("paused")
                else:
                    while self.paused:
                        time.sleep(15)
                        runtime_state.write_heartbeat("paused")
                self.paused = False
                runtime_state.mark_sync_requested("user")
                print("[sync] 收到启动指令，开始爬取", flush=True)
                continue
            runtime_state.write_heartbeat("cycle")
            # 进程/机器重启后仍保留限流冷却，不能立刻请求书架或文章接口。
            backoff = runtime_state.read_backoff()
            try:
                backoff_remaining = float(backoff.get("until") or 0) - time.time()
            except (TypeError, ValueError):
                backoff_remaining = 0
            if (backoff_remaining > 0
                    and int(backoff.get("streak") or 0) >= 3
                    and not runtime_state.read_manual_required()
                    and int(backoff.get("code") or 0) == -2014):
                # 人工闸门只用于可通过客户端验证解除的 -2014。
                # -2041 的公开含义不明确，不能伪造“验证后即可恢复”的
                # 结论；它走持久化退避，避免高频试探。
                runtime_state.save_manual_required(
                    -2014, "连续 3 次限流，需在微信读书完成验证后手动恢复")
            if runtime_state.read_manual_required():
                print("[sync] 已连续多次限流：暂停自动试探。请在微信读书中"
                      "打开任一公众号文章完成验证/确认可正常阅读，"
                      "然后点击「立即同步」恢复", flush=True)
                self._status({"type": "error",
                              "message": "需在微信读书完成验证后，点击立即同步"})
                required_since = runtime_state.manual_required_since()
                last_stale_log = 0.0
                while runtime_state.read_manual_required():
                    user_retry = (runtime_state.sync_intent_updated_at()
                                  > required_since)
                    if user_retry:
                        if self.wake_event is not None:
                            self.wake_event.clear()
                        runtime_state.clear_manual_required()
                        runtime_state.clear_backoff()
                        self._risk_streak = 0
                        self._last_cycle_risk = False
                        self.risk_hit = False
                        print("[sync] 收到手动恢复指令，重新尝试同步", flush=True)
                        break
                    if self.wake_event is not None:
                        self.wake_event.clear()
                    # 防止用户点击恰好发生在上面的检查与 clear 之间：
                    # clear 后必须再看一次 intent；若已更新，立即回到循环
                    # 顶部解除人工闸门，而不是睡满一小时。
                    if (runtime_state.sync_intent_updated_at()
                            > required_since):
                        continue
                    awakened = self._wait_with_heartbeat(3600, "manual-verification")
                    if awakened and time.time() - last_stale_log > 300:
                        last_stale_log = time.time()
                        print("[sync] 忽略旧的自动重试信号，继续等待人工验证",
                              flush=True)
                continue
            if backoff:
                try:
                    # 只继承近期连续限流；隔天的旧记录不抬高首次退避。
                    if time.time() - float(backoff.get("updated_at") or 0) <= 6 * 3600:
                        self._risk_streak = max(
                            self._risk_streak, int(backoff.get("streak") or 0))
                        self._last_cycle_risk = True
                except (TypeError, ValueError):
                    pass
            try:
                remaining = float(backoff.get("until") or 0) - time.time()
            except (TypeError, ValueError):
                remaining = 0
            if remaining > 0:
                # 只有冷却开始后的新用户点击才能提前重试；旧的定时器
                # 唤醒没有新 intent，必须继续遵守退避。
                intent_at = runtime_state.sync_intent_updated_at()
                backoff_at = 0.0
                try:
                    backoff_at = float(backoff.get("updated_at") or 0)
                except (TypeError, ValueError):
                    pass
                if intent_at > backoff_at:
                    runtime_state.clear_backoff()
                    # 不清零 streak：手动点击只是"现在就重试"，不代表惩罚
                    # 该归零；归零会让反复点击把冷却永远压回 30 分钟不收敛。
                    # 真正爬成功一个账号时 _defer_check 会自然归零
                    self._last_cycle_risk = False
                    self.risk_hit = False
                    self._slow_crawl_until = time.time() + RISK_SLOW_RESUME
                    print("[sync] 收到新的手动同步指令，提前结束风控冷却并重试"
                          f"（低速 {RISK_SLOW_RESUME//60} 分钟）", flush=True)
                    continue
                # 冷却期间不断轻量试探，风控一解除立刻恢复爬；
                # 手动唤醒（wake_event）也能立刻打断。不再傻等整个冷却期。
                # 冷却期间不断轻量试探，风控一解除立刻恢复爬；
                # 手动唤醒（wake_event）也能立刻打断。不再傻等整个冷却期。
                probe_interval = int(os.getenv("WEREAD_RISK_PROBE", "60"))
                probe_interval = max(60, min(probe_interval, 600))
                try:
                    cooldown_code = int(backoff.get("code") or 0) or None
                except (TypeError, ValueError):
                    cooldown_code = None
                try:
                    cooldown_started = float(backoff.get("updated_at") or 0)
                except (TypeError, ValueError):
                    cooldown_started = 0.0
                if cooldown_code == -2041:
                    # 文章接口按端点流控：冷却头 15 分钟内不试探；之后每
                    # 15 分钟一次——试探本身也会打到被限接口，太频繁会把
                    # 服务端滑动窗口一直续热，导致永远不解除
                    probe_interval = max(probe_interval, int(
                        os.getenv("WEREAD_RISK2041_PROBE", "900")))
                    min_wait = int(os.getenv("WEREAD_RISK2041_MIN_WAIT", "900"))
                else:
                    min_wait = 0
                # -2041 实测：单次试探通过就恢复，37 秒后真实爬取又撞限流
                # （限流按请求速率，单发请求过、爬取突发必挂）。
                # 要求连续 2 次试探通过才恢复，恢复后先低速爬一轮。
                required_passes = 2 if cooldown_code == -2041 else 1
                probe_passes = 0
                # 冷却截止用墙钟：服务端限流按真实时间解除，用 monotonic
                # 会被机器休眠冻结，30 分钟冷却被拖成数小时甚至整天。
                deadline = time.time() + remaining
                print(f"[sync] 风控冷却 {remaining/60:.1f} 分钟，"
                      f"每 {probe_interval//60} 分钟试探一次自动解除"
                      + (f"（前 {min_wait//60} 分钟不试探）" if min_wait else ""),
                      flush=True)
                while True:
                    chunk = min(probe_interval, deadline - time.time())
                    if chunk <= 0:
                        break
                    # 支持手动唤醒（wake_event）提前结束冷却
                    if self._wait_with_heartbeat(chunk, "risk-backoff"):
                        print("[sync] 手动唤醒，提前结束风控冷却", flush=True)
                        runtime_state.clear_backoff()
                        # 不清零 streak：清零会让惩罚永远停在第 1 次 30 分钟，
                        # 反复手动点击反而阻止收敛；成功爬完账号会自然归零
                        self._last_cycle_risk = False
                        self._slow_crawl_until = time.time() + RISK_SLOW_RESUME
                        continue
                    # 到点试探一下风控是否已解除
                    if time.time() - cooldown_started < min_wait:
                        continue
                    if self._probe_risk_clear(cooldown_code):
                        probe_passes += 1
                        if probe_passes < required_passes:
                            print(f"[sync] 试探通过（{probe_passes}/"
                                  f"{required_passes}），保持冷却再确认一次",
                                  flush=True)
                            continue
                        print("[sync] 试探请求通过，风控已解除 → 恢复爬取"
                              f"（低速 {RISK_SLOW_RESUME//60} 分钟）", flush=True)
                        runtime_state.clear_backoff()
                        # 不重置 streak：/web/shelf 通过不代表 mp/articles
                        # 已解除（-2041 是按接口的流控）。若恢复后立刻再撞
                        # -2041，streak 累积让冷却 30→60→120 分钟递增收敛；
                        # 真正爬成功一个账号后 _defer_check 会归零。
                        self._last_cycle_risk = True
                        self._slow_crawl_until = time.time() + RISK_SLOW_RESUME
                        break
                    # 试探失败，继续等下一个 chunk
                    probe_passes = 0
                    left = deadline - time.time()
                    if left <= 0:
                        break
                    print(f"[sync] 风控仍热着，剩余 {left/60:.1f} 分钟后再试探",
                          flush=True)
                continue
            if backoff:
                runtime_state.clear_backoff()
            # 深夜安静时段：暂停爬取，模拟人类作息
            if _in_quiet_hours():
                print(f"[sync] 深夜休息（安静时段 {QUIET_START}~{QUIET_END} 点），"
                      "暂停爬取", flush=True)
                while _in_quiet_hours():
                    self._wait_with_heartbeat(300, "quiet-hours")
                print("[sync] 休息结束，继续同步", flush=True)
            try:
                result = self.sync_once()
            except AuthExpired:
                # api._call 里已经尝试过 renew() 自动续期（wr_skey→wr_rt），
                # 走到这里说明 wr_rt 也过期了，必须用户重新扫码
                print("[auth] 登录态已彻底过期（wr_rt + wr_skey 都失效），"
                      "需要重新扫码登录", flush=True)
                self._status({"type": "auth_expired",
                              "message": "登录态过期，请扫码重新登录"})
                try:
                    session = WeReadSession()
                    session.login(timeout=300)
                    print("[auth] 重新扫码登录成功", flush=True)
                    self._last_auth_renew = time.time()
                    continue  # 用新登录态立刻重试本轮同步
                except Exception as exc:
                    print(f"[auth] 扫码登录失败或取消（{exc}），"
                          "本轮跳过，等下次用户点「立即同步」再试",
                          flush=True)
                    self.paused = True
                    continue
            if result and result.get("new_articles") and not self.risk_hit:
                self.repair_pending_links()
            if not self.risk_hit:
                was_done = self._all_done
                self._all_done = self._history_all_backfilled()
                if self._all_done and not was_done:
                    print(f"[sync] 全部公众号历史已补完，转入每 "
                          f"{DONE_SYNC_INTERVAL/60:.0f} 分钟全量轮扫", flush=True)
            timeout = max(60, DONE_SYNC_INTERVAL if self._all_done else self.interval)
            if self.risk_hit:
                # 风控解除前不发任何请求：只等自动作答/人工处理确认通过后唤醒。
                # 忽略过期的延迟唤醒（求解仍在进行时继续等），
                # 避免旧风险周期的重试定时器提前恢复请求
                print("[sync] 风控未解除，暂停所有请求，等待校验通过…", flush=True)
                # 不使用 multiprocessing.Event.wait/set：它的 Condition 信号量
                # 曾在验证完成收尾时卡住，导致心跳停止且不再发请求。
                # 这里只等待本进程求解线程的内存状态，并独立写心跳。
                wait_timeout = max(60, RISK_RETRY_INTERVAL) * 4
                while True:
                    deadline = time.monotonic() + wait_timeout
                    while self._solving and time.monotonic() < deadline:
                        runtime_state.write_heartbeat("risk-wait")
                        time.sleep(min(5.0, max(
                            0.0, deadline - time.monotonic())))
                    if not self._solving:
                        break
                    print(f"[sync] 等待校验结果超过 {wait_timeout}s，"
                          "检查求解线程状态", flush=True)
                    solver = self._solver_thread
                    if solver is not None and solver.is_alive():
                        # 求解仍在进行（不设轮数上限时可能较久）：
                        # 不能启动第二个求解线程，继续等它结束
                        print("[sync] 求解线程仍在运行，继续等待", flush=True)
                        continue
                    print("[sync] 求解线程已结束但未更新状态，"
                          "复位状态并重新同步", flush=True)
                    self._solving = False
                    break
                continue
            if self.wake_event is not None:
                wait_seconds = timeout
                if result and result.get("retry_after"):
                    # 其余账号都已处理，只剩临时延后的账号：睡到最早到期，
                    # 避免每 10 分钟空转一次，也不提前发风控请求。
                    wait_seconds = max(20, min(float(result["retry_after"]) + 3,
                                              timeout))
                    print(f"[sync] 等待 {wait_seconds/60:.1f} 分钟后重试"
                          "临时延后的公众号", flush=True)
                self._wait_with_heartbeat(wait_seconds, "interval-wait")
                continue
            self._wait_with_heartbeat(timeout, "interval-wait")

    def _note_risk_result(self, account, ok):
        """记录某账号的恢复结果；连续失败时临时延后该账号。"""
        if not account:
            return 0.0
        now = time.time()
        if ok:
            # 弹窗通过不等于 API 已恢复；失败计数由“账号实际爬取成功”
            # 清除，避免刚点完验证码又 -2041 时把历史失败抹掉。
            return 0.0
        count = self._account_failures.get(account, 0) + 1
        self._account_failures[account] = count
        if count < 2:
            return 0.0
        delay = min(1800, 300 * 2 ** min(count - 2, 2))  # 5/10/20/30 分钟
        self._deferred_until[account] = now + delay
        print(f"[sync] 「{account}」连续 {count} 次风控恢复失败，"
              f"临时延后 {delay/60:.0f} 分钟，先处理其他公众号"
              "（不标记完成，到期自动重试）", flush=True)
        return delay

    def _sleep_with_heartbeat(self, seconds, phase):
        """工作线程内分段等待；不消费 wake_event，避免抢走用户点击。"""
        from sub import runtime_state

        deadline = time.monotonic() + max(0.0, seconds)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                return
            runtime_state.write_heartbeat(phase)
            time.sleep(min(15.0, remaining))

    def _wait_for_visible_window(self, timeout=600):
        """窗口隐藏时等待其恢复；不主动还原窗口，期间持续写心跳。"""
        deadline = time.monotonic() + max(0.0, timeout)
        while time.monotonic() < deadline:
            self._sleep_with_heartbeat(
                min(15.0, deadline - time.monotonic()), "rate-hidden-wait")
            try:
                from sub.weread_ui import _find_weread_window_number
                if (_find_weread_window_number(onscreen_only=True) is not None
                        and not _display_asleep()):
                    return True
            except Exception:
                pass
        return False

    def _rate_limit_pause(self, delay):
        """-2014 限流退避：期间零请求，并持续给主进程写心跳。"""
        self._sleep_with_heartbeat(delay, "rate-backoff")
        self._solving = False
        if self.wake_event is not None:
            self.wake_event.set()

    def _notify_rate_limit(self, delay):
        """连续多次 -2014 时提醒一次，避免无限静默撞限流。"""
        now = time.time()
        if now - getattr(self, "_last_rate_notify", 0) < 3600:
            return
        self._last_rate_notify = now
        try:
            from sub import notifications

            notifications.notify(
                title="公众号爬虫",
                message=(
                    f"微信读书持续限流，已自动退避 {delay/60:.0f} 分钟；"
                    "无需反复点击立即同步"
                ),
            )
            print("[sync] 已发送持续限流通知", flush=True)
        except Exception:
            pass

    def _probe_risk_clear(self, code=None):
        """冷却期间试探风控是否解除：访问书架页，成功返回 True。

        用 WeReadSession 的 http（已加载同一份 cookie）发最小请求 /web/shelf，
        200 且正文 > 100 字节就算通过；失败（风控码、超时、空壳响应）
        都算「风控未解除」，让外层决定下一步。

        -2041 是按接口（/web/mp/articles）的流控，/web/shelf 通过不代表
        文章接口已解除——必须再探一次文章接口本身，否则会出现
        「试探通过→恢复→立刻又 -2041」的每分钟死循环。
        """
        try:
            from weread_crawler.session import WeReadSession
            # __init__ 已经自动 _load() session.json 并 _apply_cookies()
            s = WeReadSession()
            resp = s.http.get(
                "https://weread.qq.com/web/shelf",
                timeout=(5, 15),
                allow_redirects=True,
            )
            if not (resp.status_code == 200 and len(resp.content) > 100):
                print(f"[sync] 试探请求 200 但内容太短 "
                      f"({len(resp.content)}B)，判定风控未解除", flush=True)
                return False
        except Exception as exc:
            print(f"[sync] 试探请求异常（判定风控未解除）：{exc}", flush=True)
            return False
        if code != -2041:
            return True
        # -2041：追加探测被限流的文章接口
        try:
            book_id = ""
            try:
                store = open_store()
                for a in (store.accounts() or []):
                    if a.get("book_id"):
                        book_id = a["book_id"]
                        break
            except Exception as exc:
                print(f"[sync] -2041 试探：读取账号列表失败：{exc}", flush=True)
            if not book_id:
                print("[sync] -2041 试探：无已知 bookId，无法确认文章接口已解除",
                      flush=True)
                return False
            resp = s.http.get(
                "https://weread.qq.com/web/mp/articles",
                params={"bookId": book_id, "offset": 0},
                timeout=(5, 15),
                allow_redirects=True,
            )
            try:
                payload = resp.json() or {}
            except ValueError:
                payload = {}
            errcode = int(payload.get("errCode", payload.get("errcode", 0)) or 0)
            if errcode == -2041:
                print("[sync] -2041 试探：文章接口仍被限流，风控未解除", flush=True)
                return False
            if errcode != 0:
                print(f"[sync] -2041 试探：文章接口返回 {errcode}，"
                      "同样视为未解除", flush=True)
                return False
            return True
        except Exception as exc:
            print(f"[sync] -2041 文章接口试探异常（视为未解除）：{exc}", flush=True)
            return False

    def _rate_backoff_delay(self):
        base = max(300, int(os.getenv("RATE_LIMIT_BACKOFF", "900")))
        exponent = min(max(0, self._risk_streak - 1), 3)
        delay = min(7200, base * (2 ** exponent))
        return int(delay + random.uniform(0, min(60, delay * 0.05)))

    def _finish_rate_recovery(self, account, delay, reason, detail=""):
        """恢复线程唯一收尾口：复位状态、更新账号延后并唤醒主循环。"""
        if delay > 0 and reason not in ("manual", "solved", "no_dialog"):
            if account:
                until = time.time() + delay
                self._deferred_until[account] = until
                self._account_failures[account] = \
                    self._account_failures.get(account, 0) + 1
        self._solving = False
        if self.wake_event is not None:
            self.wake_event.set()

    def _start_rate_limit_recovery(self, account, code):
        """-2014：先验证一次，再决定退避、低速重试或等待人工。"""
        self._solving = True
        self._solver_thread = threading.Thread(
            target=self._rate_limit_recovery_worker,
            args=(account, code), name="weread-rate-recovery", daemon=True)
        self._solver_thread.start()

    def _rate_limit_recovery_worker(self, account, code):
        from sub import runtime_state

        nav = {}
        solve = {}
        try:
            if not _open_weread():
                print(f"[sync] {code}：无法打开微信读书，不能确认是否存在校验；"
                      "60s 后重试", flush=True)
                self._status({"type": "error",
                              "message": "无法打开微信读书，稍后重试"})
                self._sleep_with_heartbeat(60, "rate-open-retry")
                self._finish_rate_recovery(account, 60, "open_failed")
                return

            hidden = _display_asleep()
            if not hidden:
                try:
                    from sub.weread_ui import _find_weread_window_number
                    hidden = _find_weread_window_number(onscreen_only=True) is None
                except Exception:
                    hidden = False
            if hidden:
                self._hidden_global_hits += 1
                print(f"[sync] {code}：微信读书最小化/不在当前桌面或屏幕休眠，"
                      "不恢复窗口、不导航、不点击；10 分钟后再检查", flush=True)
                self._status({"type": "error",
                              "message": "请打开微信读书窗口完成验证；保持最小化时不会自动操作"})
                self._notify_manual_once(
                    "请打开微信读书窗口并确认文章可正常阅读；完成后点击立即同步")
                hidden_until = time.time() + 600
                runtime_state.save_backoff(hidden_until, code, self._risk_streak)
                if account:
                    self._account_failures[account] = \
                        self._account_failures.get(account, 0) + 1
                    self._deferred_until[account] = hidden_until
                if self._wait_for_visible_window(600):
                    print(f"[sync] {code}：微信读书窗口已恢复可见；"
                          "先做弹窗检查，不直接重放文章请求", flush=True)
                    # 窗口刚恢复时页面可能仍在重建，且接口侧冷却尚未结束。
                    self._sleep_with_heartbeat(15, "rate-window-stabilize")
                    # 接口冷却在确认无弹窗后执行；若已有弹窗，下面的
                    # 检测和作答仍然立即进行，不被冷却 delays 阻塞。
                else:
                    self._finish_rate_recovery(account, 0, "hidden")
                    return

            # 关键：弹窗可能已经盖在当前页面。先只读检测并直接作答，
            # 绝不能先执行“返回首页/搜索公众号”，否则会与求解器抢鼠标。
            existing_captcha = False
            try:
                from sub.captcha_solver import captcha_visible_now
                existing_captcha = captcha_visible_now()
            except Exception as exc:
                print(f"[sync] {code}：现有弹窗预检异常，继续有界导航：{exc}",
                      flush=True)
            if existing_captcha:
                nav.update(reason="captcha", captcha=True, captcha_seen=True,
                           navigation_ok=False, page_reached=False)
                print(f"[sync] {code}：检测到当前已有人机校验，跳过导航并直接作答",
                      flush=True)
            elif _env_bool("WEREAD_AUTO_NAVIGATE", True):
                try:
                    from sub.weread_ui import navigate_to_verification
                    if account:
                        print(f"[sync] {code}：未发现现有弹窗，导航到公众号"
                              f"「{account}」检查验证入口", flush=True)
                    navigate_to_verification(account_name=account, outcome=nav)
                except Exception as exc:
                    nav.update(reason="navigation_failed", detail=str(exc)[:300])
                    print(f"[sync] {code}：导航异常：{exc}", flush=True)
            else:
                nav.update(reason="navigate_disabled", navigation_ok=True)

            if nav.get("reason") == "captcha" or nav.get("captcha"):
                print(f"[sync] {code}：开始自动识别并提交人机校验", flush=True)

            navigation_ok = bool(nav.get("navigation_ok")) \
                or nav.get("reason") == "navigate_disabled"
            # 即使导航未完成，也被动检测已有弹窗；但导航失败时不再主动
            # 点击“重试/阅读”等入口，避免在页面/AX 状态不明时扩大操作。
            if _env_bool("WEREAD_AUTO_CAPTCHA", True):
                from sub.captcha_solver import solve_once
                wait_first = float(os.getenv("WEREAD_RATE_CHECK_WAIT", "75"))
                ok = solve_once(
                    wait_first=wait_first, account_name=account,
                    outcome=solve, trigger_entry=bool(
                        nav.get("page_reached")
                        or nav.get("reason") == "navigate_disabled"))
            else:
                ok = False
                solve["reason"] = "captcha_disabled"

            if ok:
                delay = min(random.uniform(30, 60), 60)
                print(f"[sync] {code}：验证已通过，{delay:.0f}s 后尝试同步；"
                      "连续风控计数待实际爬取成功后清零", flush=True)
                self._status({"type": "done",
                              "message": "验证已通过，稍后继续同步"})
                self._sleep_with_heartbeat(delay, "rate-verified-cooldown")
                self._finish_rate_recovery(account, delay, "solved")
                return

            # 导航失败比 solver 的 no_dialog 更有解释力：搜索页/首页也
            # 可能截图正常，但那里没有弹窗不代表目标文章页无需验证。
            if not navigation_ok and nav.get("reason") not in (
                    "captcha", "navigate_disabled"):
                reason = nav.get("reason") or "navigation_failed"
                detail = nav.get("detail") or ""
            else:
                reason = solve.get("reason") or nav.get("reason") or "unknown"
                detail = solve.get("detail") or nav.get("detail") or ""
            no_dialog = (reason == "no_dialog" and navigation_ok
                         and bool(nav.get("page_reached")))
            if no_dialog:
                if code == -2014 and self._risk_streak >= 3:
                    self._enter_manual_verification(
                        code, "连续 3 次 -2014；已完成导航和截图检查，未发现弹窗")
                    return
                if code == -2041:
                    # -2041 也可能由进入公众号后才出现的验证弹窗解除；
                    # 只有真实完成导航/截图且无弹窗，才使用长冷却。
                    exponent = min(max(0, self._risk_streak - 1), 4)
                    delay = min(21600, 1800 * (2 ** exponent))
                    delay = int(delay + random.uniform(0, 30))
                else:
                    delay = self._rate_backoff_delay()
                    since_risk = time.time() - self._last_risk_at
                    delay += max(0, RISK_RETRY_INTERVAL - since_risk)
                until = time.time() + delay
                runtime_state.save_backoff(until, code, self._risk_streak)
                if account:
                    self._deferred_until[account] = until
                    self._account_failures[account] = \
                        self._account_failures.get(account, 0) + 1
                print(f"[sync] {code}：导航及截图检查正常，未检测到校验弹窗；"
                      f"第 {self._risk_streak} 次连续限制，退避 "
                      f"{delay/60:.1f} 分钟，期间零请求，到期自动重试", flush=True)
                if self._risk_streak >= 3:
                    self._notify_rate_limit(delay)
                self._status({"type": "error",
                              "message": f"未发现弹窗；限流退避 {delay/60:.0f} 分钟"})
                self._sleep_with_heartbeat(delay, "rate-backoff")
                self._finish_rate_recovery(account, delay, "no_dialog")
                return

            if reason == "blank_capture":
                # 截图"成功"但内容为空：屏幕录制权限对重打包后的新二进制
                # 实际失效（preflight 缓存仍报 True）。这不是"无弹窗"，
                # 也不按普通限流掩盖；明确提示重新授权并打开设置页，
                # 不计入"3 次转人工"闸门——授权重启后即可自动恢复。
                delay = 300
                until = time.time() + delay
                runtime_state.save_backoff(until, code, self._risk_streak)
                if account:
                    self._deferred_until[account] = until
                print(f"[sync] {code}：截图内容为空，屏幕录制权限实际失效"
                      f"（{detail}）；请在 系统设置→隐私与安全性→屏幕录制 "
                      f"关闭再开启「微信公众号」后重启 app；{delay}s 后重试",
                      flush=True)
                self._status({"type": "error",
                              "message": "屏幕录制权限失效：截图为空，请重新授权后重启 app"})
                self._notify_manual_once(
                    "屏幕录制权限失效，验证码截图为空。请在 系统设置→隐私与安全性"
                    "→屏幕录制 中关闭再开启「微信公众号」，然后重启 app")
                now = time.time()
                if now - getattr(self, "_screen_settings_opened_at", 0) >= 1800:
                    self._screen_settings_opened_at = now
                    subprocess.Popen([
                        "open",
                        "x-apple.systempreferences:com.apple.settings.privacy"
                        "?Privacy_ScreenCapture",
                    ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                    print("[sync] 已打开屏幕录制设置页，请关闭再开启「微信公众号」",
                          flush=True)
                self._sleep_with_heartbeat(delay, "rate-blank-capture")
                self._finish_rate_recovery(account, delay, "blank_capture")
                return

            # 权限/导航/截图失败：不能写成“无弹窗”，也不能按普通频率
            # 限流睡 30~60 分钟后掩盖问题。低速重试，并在连续失败后
            # 进入人工验证闸门。
            if self._risk_streak >= 3:
                self._enter_manual_verification(
                    code, f"自动验证未确认（{reason}）：{detail}")
                return
            if code == -2041 and reason == "no_dialog":
                # 理论上不会进入：-2041 的 no_dialog 已在上面长冷却分支处理。
                delay = min(21600, 1800 * 2 ** min(
                    max(0, self._risk_streak - 1), 4))
            else:
                delay = 300
            if reason == "hidden":
                delay = 600
            # 必须持久化冷却：工作线程结束会立刻唤醒主循环；若只在线程内
            # sleep，醒来后仍会马上再请求一次，形成每 5 分钟的无效试探。
            until = time.time() + delay
            runtime_state.save_backoff(until, code, self._risk_streak)
            if account:
                self._deferred_until[account] = until
            print(f"[sync] {code}：未能确认校验状态（原因={reason}"
                  f"{('；' + detail) if detail else ''}），不按“无弹窗”处理；"
                  f"{delay}s 后重试。请检查辅助功能/屏幕录制权限及微信读书窗口",
                  flush=True)
            self._status({
                "type": "error",
                "message": "无法确认微信读书验证状态，请检查窗口及辅助功能/屏幕录制权限",
            })
            self._notify_manual_once(
                "无法自动检查微信读书验证状态，请确认窗口可见，并检查辅助功能与屏幕录制权限")
            if reason in {"navigation_failed", "ax_unavailable",
                          "no AX window", "helper_unavailable"}:
                now = time.time()
                if now - getattr(self, "_ax_settings_opened_at", 0) >= 1800:
                    self._ax_settings_opened_at = now
                    # 主动确认 AX / 屏幕录制权限状态，精准打开对应设置页
                    ax_ok, sc_ok = _check_tcc_permissions()
                    if not ax_ok:
                        subprocess.Popen([
                            "open",
                            "x-apple.systempreferences:com.apple.settings.privacy"
                            "?Privacy_Accessibility",
                        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                        print("[sync] 辅助功能权限未授权，已打开设置页",
                              flush=True)
                    if not sc_ok:
                        subprocess.Popen([
                            "open",
                            "x-apple.systempreferences:com.apple.settings.privacy"
                            "?Privacy_ScreenCapture",
                        ], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                        print("[sync] 屏幕录制权限未授权，已打开设置页",
                              flush=True)
                    if not ax_ok or not sc_ok:
                        self._notify_manual_once(
                            f"TCC 权限缺失（AX={'OK' if ax_ok else '❌'}, "
                            f"ScreenCapture={'OK' if sc_ok else '❌'}），"
                            f"已打开对应设置页；勾选后 App 下次启动会自动检测恢复")
            self._sleep_with_heartbeat(delay, "rate-check-retry")
            self._finish_rate_recovery(account, delay, reason, detail)
        except Exception as exc:
            print(f"[sync] {code} 恢复流程异常：{exc}", flush=True)
            try:
                self._sleep_with_heartbeat(60, "rate-recovery-error")
            except Exception:
                pass
            self._finish_rate_recovery(account, 60, "exception", str(exc))

    def _notify_manual_once(self, text):
        now = time.time()
        if now - getattr(self, "_manual_notified_at", 0) < 600:
            return
        self._manual_notified_at = now
        try:
            from sub import notifications

            notifications.notify(title="公众号爬虫需要检查", message=text)
        except Exception:
            pass

    def _enter_manual_verification(self, code, detail):
        from sub import runtime_state

        runtime_state.clear_backoff()
        runtime_state.save_manual_required(code, detail)
        self._status({"type": "error",
                      "message": "需在微信读书确认验证/文章可加载后，点击立即同步"})
        self._notify_manual_once("多次自动恢复未确认，请在微信读书完成验证后点击立即同步")
        print(f"[sync] 连续 {self._risk_streak} 次 -2014：暂停自动试探，"
              "等待人工确认后点击「立即同步」", flush=True)
        self._solving = False
        if self.wake_event is not None:
            self.wake_event.set()

    def _start_unknown_risk_backoff(self, account, code):
        """-2041：不反复操作 UI，进入持久化、可跨重启的递增冷却。"""
        from sub import runtime_state

        # 该错误在一个账号上连续出现时，_risk_streak 会快速累积；
        # 30 分钟起步，逐次翻倍，最长 2 小时（封顶避免雪球滚到 6h 卡死）。
        exponent = min(max(0, self._risk_streak - 1), 2)
        delay = min(7200, 1800 * (2 ** exponent))
        delay = int(delay + random.uniform(0, 30))
        until = time.time() + delay
        runtime_state.save_backoff(until, code, self._risk_streak)
        if account:
            self._deferred_until[account] = until
        self._status({"type": "error",
                      "message": f"文章接口限制（{code}），冷却 {delay/60:.0f} 分钟"})
        print(f"[sync] {code}：文章接口持续受限，暂停自动导航/识图和高频请求；"
              f"第 {self._risk_streak} 次，冷却 {delay/60:.1f} 分钟，"
              "期间零请求。可在确认客户端文章可读后手动点击「立即同步」提前重试",
              flush=True)
        self._notify_manual_once(
            "微信读书文章接口暂时受限，已自动降低重试频率；无需反复点击立即同步")
        self._solving = False
        # 注意：这里不能 set(wake_event)。本函数由主循环同步调用，
        # 唤醒事件会让刚进入的冷却被主循环误判为"手动唤醒"立即短路，
        # 形成 冷却→撞限流→冷却 的每分钟循环，限流窗口永远热着。

    def _start_risk_recovery(self, account=None, code=None):
        """启动/确保风控恢复流程在跑：打开客户端 -> 导航触发校验 -> 自动作答。

        每次风控触发都调用；求解线程未结束时不重复启动，
        结束后自动置 _solving=False 并唤醒主循环重试。
        """
        if self._solving:
            # 上一轮求解线程已死（异常退出且无回调）时允许重新拉起，
            # 否则会永久卡在"求解中"
            alive = bool(self._solver_thread and self._solver_thread.is_alive())
            if alive:
                print("[sync] 上一轮自动求解仍在进行，不重复启动", flush=True)
                return
            print("[sync] 检测到求解线程已结束但状态未复位，重新拉起",
                  flush=True)
            self._solving = False
        if code == -2041:
            # 文章接口频率限制：-2041 是服务端流量保护，不是人机校验，
            # 不会在客户端弹出任何验证窗。反复导航/识图只会继续撞限流，
            # 直接进入持久化退避；期间零请求、冷却到 30/60/120 分钟递增。
            self._start_unknown_risk_backoff(account, code)
            return
        if code == -2014:
            # 人机校验：可能在进入公众号后才弹出图片滑块，
            # 先检测/导航/识图，只有确认无弹窗或无法确认时才退避。
            self._start_rate_limit_recovery(account, code)
            return
        opened = _open_weread()
        if not opened:
            print("[sync] 打开微信读书失败，60s 后重试", flush=True)
            self._status({"type": "error", "message": "无法打开微信读书，稍后自动重试"})

            def _retry_open():
                time.sleep(60)
                if self.wake_event is not None:
                    self.wake_event.set()

            # _solving 保持 False：主循环收到唤醒后才会退出等待并重新同步
            threading.Thread(target=_retry_open, daemon=True).start()
            return
        if _env_bool("WEREAD_AUTO_NAVIGATE", True):
            hidden = False
            try:
                from sub.weread_ui import _find_weread_window_number
                hidden = _find_weread_window_number(onscreen_only=True) is None
            except Exception:
                hidden = False
            if not hidden and _display_asleep():
                hidden = True
            if hidden:
                # 用户策略（2026-12-08 确认）：保持最小化、绝不弹窗；
                # 触发风控时发 macOS 通知提醒手动验证。期间每 15s 检测
                # 窗口是否恢复可见（用户已打开并验证则立即继续），
                # 每 10 分钟重试一次接口探测风控是否自然解除。
                self._hidden_global_hits += 1
                now_ts = time.time()
                if now_ts - getattr(self, "_hidden_notified_at", 0) > 600:
                    self._hidden_notified_at = now_ts
                    try:
                        from sub import notifications

                        notifications.notify(
                            title="公众号爬虫触发风控",
                            message="请唤醒屏幕并打开微信读书窗口完成验证码，之后自动续爬",
                        )
                        print("[sync] 已发送系统通知：风控需人工验证",
                              flush=True)
                    except Exception as exc:
                        print(f"[sync] 系统通知发送失败：{exc}", flush=True)
                print("[sync] 微信读书最小化或屏幕休眠：跳过 UI 导航和识图，"
                      "10 分钟后重试接口；窗口恢复可见会立即继续", flush=True)
                retry = self.wake_event
                self._solving = True  # 防止唤醒前重复启动多个隐藏退避线程
                # 当前账号无法验证时临时延后，不标记完成，到期自动重试。
                if account:
                    delay = 600
                    self._account_failures[account] = \
                        self._account_failures.get(account, 0) + 1
                    self._deferred_until[account] = time.time() + delay

                def _hidden_later():
                    deadline = time.time() + 600
                    while time.time() < deadline:
                        time.sleep(15)
                        try:
                            from sub.weread_ui import _find_weread_window_number
                            if (_find_weread_window_number(
                                    onscreen_only=True) is not None
                                    and not _display_asleep()):
                                print("[sync] 检测到微信读书窗口恢复可见，"
                                      "提前结束隐藏退避", flush=True)
                                break
                        except Exception:
                            pass
                    if retry is not None:
                        self._solving = False
                        # 允许下一轮 sync_once 重试接口探测风控状态；
                        # 若仍 -2014 会再次走本分支（含节流通知）。
                        self.risk_hit = False
                        retry.set()
                threading.Thread(target=_hidden_later, daemon=True).start()
                return
            existing_captcha = False
            try:
                from sub.captcha_solver import captcha_visible_now
                existing_captcha = captcha_visible_now()
            except Exception:
                pass
            if existing_captcha:
                print("[sync] 检测到当前已有人机校验，跳过导航，直接启动作答",
                      flush=True)
            else:
                try:
                    from sub.weread_ui import navigate_async
                    if account:
                        print(f"[sync] 自动导航将搜索公众号：{account}", flush=True)
                    navigate_async(account_name=account)
                except Exception as exc:
                    print(f"[sync] 自动导航不可用：{exc}", flush=True)
        if _env_bool("WEREAD_AUTO_CAPTCHA", True):
            try:
                from sub.captcha_solver import (
                    manual_mode,
                    solve_async,
                    vision_description,
                    vision_enabled,
                    vision_provider,
                )
                if manual_mode():
                    reason = ("provider=manual，已停用所有视觉模型"
                              if vision_provider() == "manual"
                              else "WEREAD_MANUAL_CAPTCHA=1")
                    print(f"[sync] 校验手动处理模式（{reason}）："
                          "请在微信读书客户端选图，脚本自动点确定", flush=True)
                elif vision_enabled():
                    rounds = os.getenv("WEREAD_CAPTCHA_ROUNDS", "0")
                    limit = "不设上限（弹窗消失+复核通过为准）" if rounds == "0" \
                        else f"{rounds}轮"
                    print(f"[sync] 自动识图作答已启动（{vision_description()}；"
                          f"每轮间隔5~10s，{limit}；"
                          f"第11轮起每10轮自检，连续2次异常停止本轮；"
                          f"模型连续失败3次转人工）", flush=True)
                else:
                    print("[sync] 云端视觉模型未配置 API key，"
                          "选图需人工，选完自动点确定", flush=True)
                wake = self.wake_event

                def _wake_sync(ok):
                    self._solving = False
                    defer = self._note_risk_result(account, bool(ok))
                    if ok and wake is not None:
                        # 弹窗已通过并复核：只做短冷却，真正拿到数据后
                        # 再重置连续风控计数。历史失败次数不能无限累积，
                        # 否则一次正常校验后也要空等 15~20 分钟。
                        base = min(45 * 2 ** min(self._risk_streak - 1, 3), 220)
                        delay = min(random.uniform(base, base * 1.4), 300)
                        print(f"[sync] 校验通过，风控冷却 {delay:.0f}s 后继续同步"
                              f"（本轮连续风控 {self._risk_streak} 次）",
                              flush=True)

                        def _later():
                            time.sleep(delay)
                            wake.set()

                        threading.Thread(target=_later, daemon=True).start()
                    elif defer and wake is not None:
                        # 短暂暂停后重新进入同步：被延后的账号会跳过，
                        # 继续处理后面的公众号，而不是睡到延后到期再卡在
                        # 同一个账号上。全部账号都被延后时，爬虫会返回
                        # retry_after，由主循环睡到最早到期时间。
                        def _deferred_wake():
                            time.sleep(20)
                            wake.set()

                        threading.Thread(target=_deferred_wake,
                                         daemon=True).start()
                    else:
                        # 求解失败（转人工也超时）：定时唤醒重试，避免死等。
                        # 最小化时无法进行真实鼠标选图，降低频率避免反复
                        # 导航/请求；用户恢复窗口后会自动按正常间隔继续。
                        hidden = False
                        try:
                            from sub.captcha_solver import LAST_BLOCKED_HIDDEN
                            hidden = bool(LAST_BLOCKED_HIDDEN)
                        except Exception:
                            pass
                        retry_interval = 600 if hidden else RISK_RETRY_INTERVAL
                        print(f"[sync] 自动作答未通过，{retry_interval}s 后重试"
                              + ("（窗口最小化，暂停鼠标操作）" if hidden else ""),
                              flush=True)
                        retry = self.wake_event

                        def _later():
                            time.sleep(retry_interval)
                            retry.set()

                        threading.Thread(target=_later, daemon=True).start()

                self._solving = True
                self._solver_thread = solve_async(
                    on_success=_wake_sync, account_name=account
                )
            except Exception as exc:
                self._solving = False
                print(f"[sync] 自动作答不可用：{exc}", flush=True)
        else:
            # 未启用自动求解：定时唤醒重试（期间不发请求）
            def _later():
                time.sleep(RISK_RETRY_INTERVAL)
                if self.wake_event is not None:
                    self.wake_event.set()

            threading.Thread(target=_later, daemon=True).start()
            print(
                "[sync] 已打开微信读书等待人机校验，完成后会自动续爬",
                flush=True,
            )
        self._status({
            "type": "error",
            "message": "需人机校验，已打开微信读书；完成后会自动继续",
        })

    def _history_all_backfilled(self):
        """书架公众号历史是否全部补完；补完后轮扫间隔切到 1 小时全量。"""
        store = None
        try:
            store = open_store()
            if not hasattr(store, "pending_backfill"):
                return False
            return store.pending_backfill() == 0
        except Exception:
            return False
        finally:
            if store is not None:
                try:
                    store.close()
                except Exception:
                    pass

    def sync_once(self):
        store = None
        try:
            store = open_store()
            with FileLock():
                print("[sync] 开始同步微信读书公众号", flush=True)
                self._cycle_started = time.time()
                self._status({"type": "start"})
                result = self._sync(store)
                self.risk_hit = False
                self._last_cycle_risk = False
                try:
                    from sub import runtime_state
                    runtime_state.clear_manual_required()
                    runtime_state.clear_backoff()
                except Exception:
                    pass
                self._maybe_follow_accounts()
                return result
        except RiskControl as exc:
            first_hit = not self.risk_hit
            print(f"[sync] 触发风控，暂停同步：{exc}", flush=True)
            self.risk_hit = True
            # 同一轮快速失败，或上一轮已处于风控冷却，都算连续限流；
            # 否则 15 分钟退避后会被误重置为第 1 次，永远固定 15 分钟。
            if (time.time() - self._cycle_started < 120
                    or getattr(self, "_last_cycle_risk", False)):
                self._risk_streak += 1
            else:
                self._risk_streak = 1
            self._last_cycle_risk = True
            self._last_risk_at = time.time()
            crawler = getattr(self, "_crawler", None)
            account = getattr(crawler, "current_account", None) if crawler else None
            if first_hit:
                self._start_risk_recovery(account, code=exc.code)
            else:
                # 再次触发：上次判定"通过"过早或又出了新校验，
                # 重新拉起导航+求解（上一轮线程已结束才会走到这里）
                print("[sync] 风控再次触发，重新拉起校验流程", flush=True)
                self._start_risk_recovery(account, code=exc.code)
                self._status({"type": "error", "message": str(exc)})
            return {"new_articles": 0}
        except RuntimeError as exc:
            print(f"[sync] 跳过本次同步：{exc}", flush=True)
            self._status({"type": "idle", "message": str(exc)})
            return {"new_articles": 0}
        except Exception as exc:
            print(f"[sync] 同步失败：{exc}", flush=True)
            self._status({"type": "error", "message": str(exc)})
            return {"new_articles": 0}
        finally:
            if store is not None:
                store.close()

    def _defer_check(self, title, success=False):
        """传给 Crawler：返回账号剩余延后秒数；success 时解除延后。"""
        if success:
            self._account_failures[title] = 0
            self._deferred_until.pop(title, None)
            self._risk_streak = 0
            self._last_cycle_risk = False
            self._hidden_global_hits = 0
            try:
                from sub import runtime_state
                runtime_state.clear_backoff()
            except Exception:
                pass
            return 0.0
        until = self._deferred_until.get(title, 0.0)
        return max(0.0, until - time.time())

    def _sync(self, store):
        from sub import runtime_state

        crawler_kwargs = {}
        if time.time() < self._slow_crawl_until:
            # 风控刚解除的观察期：把请求间隔整体放慢，避免恢复后
            # 连续爬取立刻再撞 -2041（限流按速率，试探单发过≠爬取过）
            from weread_crawler import config as wr_config
            factor = float(os.getenv("WEREAD_RISK_SLOW_FACTOR", "3"))
            crawler_kwargs = dict(
                page_interval=wr_config.DEFAULT_PAGE_INTERVAL * factor,
                account_interval=wr_config.DEFAULT_ACCOUNT_INTERVAL * factor,
                content_interval=max(
                    2.0, wr_config.DEFAULT_CONTENT_INTERVAL * min(factor, 2)),
            )
            print(f"[sync] 风控恢复低速模式：请求间隔 x{factor}"
                  f"（剩余 {int((self._slow_crawl_until - time.time()) / 60)} 分钟）",
                  flush=True)
        crawler = Crawler(WeReadSession(), store=store, **crawler_kwargs)
        self._crawler = crawler

        def _activity(phase, **fields):
            now = time.time()
            # 请求开始/每页完成都更新；高频文章回调由 _status 节流。
            if phase == "articles-request" or now - getattr(self, "_last_activity_hb", 0) >= 10:
                self._last_activity_hb = now
                runtime_state.write_heartbeat(phase, **fields)

        crawler.on_activity = _activity
        result = crawler.sync(
            max_pages=int(os.getenv("WEREAD_MAX_PAGES", "0")),
            with_content=_env_bool("WEREAD_WITH_CONTENT", False),
            full=_env_bool("WEREAD_FULL", True),
            interactive=True,
            max_new_articles=int(os.getenv("WEREAD_MAX_NEW", "0")),
            on_progress=self._progress,
            defer_check=self._defer_check,
            on_article=self._article,
        )
        if result.get("deferred"):
            waits = [
                until - time.time()
                for until in self._deferred_until.values()
                if until > time.time()
            ]
            result["retry_after"] = min(waits) if waits else 30.0
        added = int(result.get("new_articles") or 0)
        if added and self.queue is not None:
            try:
                self.queue.put_nowait(added)
            except Exception:
                pass
        print(f"[sync] 同步结束：新增 {added} 篇", flush=True)
        self._status({"type": "done", "added": added})
        return result

    def _load_follow_targets(self):
        """dead_accounts.log 第三列填了新名字的行 = 待自动关注。

        行格式：旧名\tbook_id\t新名字（新名字留空则只记录不执行）。
        """
        path = Path.home() / ".wechat_crawler" / "logs" / "dead_accounts.log"
        targets = []
        try:
            for line in path.read_text(encoding="utf-8").splitlines():
                parts = [p.strip() for p in line.split("\t")]
                if len(parts) >= 3 and parts[1] and parts[2]:
                    targets.append((parts[0], parts[1], parts[2]))
        except OSError:
            pass
        return targets

    def _mark_followed(self, book_id, new_name):
        """关注成功：移除该行的新名字列，避免每轮同步重复执行。"""
        path = Path.home() / ".wechat_crawler" / "logs" / "dead_accounts.log"
        try:
            lines = path.read_text(encoding="utf-8").splitlines()
            out = []
            for line in lines:
                parts = [p.strip() for p in line.split("\t")]
                if (len(parts) >= 3 and parts[1] == book_id
                        and parts[2] == new_name):
                    out.append("\t".join(parts[:2]))
                else:
                    out.append(line)
            path.write_text("\n".join(out) + "\n", encoding="utf-8")
        except OSError as exc:
            print(f"[follow] 更新 dead_accounts.log 失败：{exc}", flush=True)

    def _maybe_follow_accounts(self):
        """同步成功后检查映射表，后台线程执行自动关注。"""
        pending = [t for t in self._load_follow_targets()
                   if (t[1], t[2]) not in self._following]
        if not pending:
            return

        def _run():
            try:
                from sub.weread_ui import follow_account
            except Exception as exc:
                print(f"[follow] 自动关注不可用：{exc}", flush=True)
                return
            for old, book_id, new in pending:
                self._following.add((book_id, new))
                print(f"[follow] 自动关注：{old} -> {new}", flush=True)
                if follow_account(new):
                    self._mark_followed(book_id, new)
                    print(f"[follow] 完成：已关注「{new}」，"
                          "下轮同步会自动发现并爬取", flush=True)
                else:
                    print(f"[follow] 未能关注「{new}」，"
                          "映射保留，下轮同步后重试", flush=True)
                time.sleep(3.0)

        threading.Thread(target=_run, daemon=True).start()

    def repair_pending_links(self):
        """同步结束后，分批补齐入库时暂未写入的文章链接。"""
        limit = int(os.getenv("WEREAD_LINK_REPAIR_BATCH", "200"))
        if limit <= 0:
            return
        store = None
        try:
            store = open_store()
            ids = store.bad_link_articles(limit)
            if not ids:
                return
            session = WeReadSession()
            session.ensure(interactive=False)
            client = WeReadClient(session)
            print(f"[sync] 补录文章链接 {len(ids)} 篇", flush=True)
            fixed = 0
            for index, aid in enumerate(ids, 1):
                if index % 10 == 0:
                    from sub import runtime_state
                    runtime_state.write_heartbeat("repair-links", index=index)
                try:
                    link = client.article_link(aid)
                except RiskControl as exc:
                    self.risk_hit = True
                    print(f"[sync] 补链接触发风控，暂停：{exc}", flush=True)
                    self._status({"type": "error", "message": "补链接触发风控，需人机校验"})
                    return
                if link:
                    store.set_article_link(aid, link)
                    fixed += 1
                    print(f"[sync]   补链接 [{fixed}] {link}", flush=True)
                if index % 20 == 0 or index == len(ids):
                    print(f"[sync] 补链接进度 [{index}/{len(ids)}] 已补 {fixed} 篇", flush=True)
                time.sleep(1.0)
        except Exception as exc:
            print(f"[sync] 补链接失败：{exc}", flush=True)
        finally:
            if store is not None:
                store.close()

    def _article(self, account, title, position="", added=0):
        self._status({
            "type": "article",
            "account": account,
            "text": title,
            "position": position,
            "added": added,
        })

    def _progress(self, index, total, added, title=""):
        self._status({
            "type": "progress",
            "index": index,
            "total": total,
            "added": added,
            "account": title,
        })


def _watch_sync_intent(local_event):
    """把用户的新同步意图转为进程内事件，避免使用跨进程 Condition 锁。"""
    from sub import runtime_state

    last = runtime_state.sync_intent_updated_at()
    while True:
        time.sleep(1.0)
        try:
            updated = runtime_state.sync_intent_updated_at()
            if updated > last:
                last = updated
                local_event.set()
        except Exception:
            # 状态文件偶发读写失败不应终止监听；下一秒继续。
            pass


def run_crawl(queue=None, status_queue=None, wake_event=None):
    signal.signal(signal.SIGINT, signal.SIG_IGN)
    if wake_event is not None:
        local_event = threading.Event()
        threading.Thread(
            target=_watch_sync_intent, args=(local_event,),
            name="sync-intent-watch", daemon=True).start()
        wake_event = local_event
    Crawl(queue, status_queue=status_queue, wake_event=wake_event).run()


if __name__ == "__main__":
    Crawl().sync_once()
