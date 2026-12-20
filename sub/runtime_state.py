# -*- coding: utf-8 -*-
"""跨进程运行状态：同步心跳、用户启动意图和正常退出标记。

文件放在 ~/.wechat_crawler/run/，不包含文章、Cookie 或密钥。
原子写入避免主进程读到半份 JSON；心跳允许短暂过期，由守护进程判定。
"""
import json
import os
import tempfile
import time
from pathlib import Path

RUN_DIR = Path(os.getenv("WEREAD_RUN_DIR")
               or (Path.home() / ".wechat_crawler" / "run"))
HEARTBEAT_PATH = RUN_DIR / "sync_heartbeat.json"
MAIN_HEARTBEAT_PATH = RUN_DIR / "main_heartbeat.json"
INTENT_PATH = RUN_DIR / "sync_intent.json"
QUIT_PATH = RUN_DIR / "clean_quit"
LOCK_PATH = RUN_DIR / "supervisor.lock"
AI_WATERMARK_PATH = RUN_DIR / "ai_candidate_watermark.json"


def _write_json(path, payload):
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        fd, tmp = tempfile.mkstemp(prefix=path.name + ".", dir=str(path.parent))
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(payload, f, ensure_ascii=False)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
        finally:
            try:
                os.unlink(tmp)
            except FileNotFoundError:
                pass
    except OSError as exc:
        print(f"[runtime-state] 写入 {path.name} 失败：{exc}", flush=True)


def _read_json(path):
    try:
        data = json.loads(path.read_text(encoding="utf-8") or "{}")
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


def mark_sync_requested(source="user"):
    """记住用户要持续同步；app/子进程异常重启后据此自动续爬。"""
    _write_json(INTENT_PATH, {"requested": True, "source": source,
                              "updated_at": time.time()})


def sync_intent_updated_at():
    try:
        return float(_read_json(INTENT_PATH).get("updated_at") or 0)
    except (TypeError, ValueError):
        return 0.0


def sync_requested(max_age=None):
    data = _read_json(INTENT_PATH)
    if not data.get("requested"):
        return False
    if max_age is not None:
        try:
            if time.time() - float(data.get("updated_at") or 0) > max_age:
                return False
        except (TypeError, ValueError):
            return False
    return True


def clear_sync_requested():
    try:
        INTENT_PATH.unlink()
    except FileNotFoundError:
        pass
    except OSError as exc:
        print(f"[runtime-state] 清除同步意图失败：{exc}", flush=True)


def save_backoff(until, code, streak):
    """持久化风控退避截止时间，进程重启后不能立刻又撞限流。"""
    _write_json(RUN_DIR / "risk_backoff.json", {
        "until": float(until), "code": code, "streak": int(streak),
        "updated_at": time.time(),
    })


def read_backoff():
    return _read_json(RUN_DIR / "risk_backoff.json")


def clear_backoff():
    try:
        (RUN_DIR / "risk_backoff.json").unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass


def save_manual_required(code=-2014, detail=""):
    _write_json(RUN_DIR / "manual_verification.json", {
        "required": True, "code": code, "detail": detail[:300],
        "since": time.time(),
    })


def read_manual_required():
    data = _read_json(RUN_DIR / "manual_verification.json")
    return bool(data.get("required"))


def manual_required_since():
    try:
        return float(_read_json(RUN_DIR / "manual_verification.json").get("since") or 0)
    except (TypeError, ValueError):
        return 0.0


def clear_manual_required():
    try:
        (RUN_DIR / "manual_verification.json").unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass


def save_ai_watermark(last_id, scanned=0, source="ai_candidate_job", scan_mode="full"):
    """完整扫完一轮未读后，记录 keyset 游标水位，供「仅新增」任务使用。

    只允许在任务自然扫完（未触发篇数上限）后调用；被停止/异常/试点上限
    截断的任务不能推进水位，否则会永久跳过尚未评估的旧未读。
    """
    previous = read_ai_watermark()
    payload = {
        "last_id": int(last_id or 0),
        "scanned": int(scanned or 0),
        "source": source,
        "scan_mode": scan_mode,
        "updated_at": time.time(),
        "finished_at": time.strftime("%Y-%m-%d %H:%M:%S"),
        "previous_last_id": int(previous.get("last_id") or 0),
    }
    _write_json(AI_WATERMARK_PATH, payload)
    return payload


def read_ai_watermark():
    return _read_json(AI_WATERMARK_PATH)


def clear_ai_watermark():
    try:
        AI_WATERMARK_PATH.unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass


def write_heartbeat(phase="idle", **extra):
    payload = {"pid": os.getpid(), "ts": time.time(),
               "mono": time.monotonic(), "phase": phase}
    payload.update(extra)
    _write_json(HEARTBEAT_PATH, payload)


def read_heartbeat():
    return _read_json(HEARTBEAT_PATH)


def write_main_heartbeat(phase="watchdog"):
    payload = {"pid": os.getpid(), "ts": time.time(),
               "mono": time.monotonic(), "phase": phase}
    _write_json(MAIN_HEARTBEAT_PATH, payload)


def read_main_heartbeat():
    return _read_json(MAIN_HEARTBEAT_PATH)


def mark_clean_quit():
    try:
        QUIT_PATH.parent.mkdir(parents=True, exist_ok=True)
        QUIT_PATH.write_text(str(time.time()), encoding="ascii")
    except OSError as exc:
        print(f"[runtime-state] 写入正常退出标记失败：{exc}", flush=True)


def clean_quit_active():
    """用户已主动退出；下次手动启动前，看护进程不得自动拉起。"""
    return QUIT_PATH.exists()


def consume_clean_quit(max_age=None):
    """app 启动时清除正常退出标记，恢复“异常退出自动保活”语义。"""
    try:
        raw = QUIT_PATH.read_text(encoding="ascii").strip()
        if max_age is not None:
            if time.time() - float(raw) > max_age:
                return False
        QUIT_PATH.unlink()
        return True
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        try:
            QUIT_PATH.unlink()
        except OSError:
            pass
        return False
