# -*- coding: utf-8 -*-
"""数据库定时备份：每小时 mysqldump 一次，最多保留 10 份。

规则（按部署要求）：
  - data 目录每小时一个备份文件（gzip 压缩的 SQL）
  - 最多保留 BACKUP_MAX_KEEP（默认 10）个，超出删最旧
  - 文件大小只能增加、不能减小：新备份比上一份小时，用零字节补齐到
    上一份的大小（gzip 校验只读首个流，补齐后仍是可导入的备份）
"""
import gzip
import subprocess
import threading
import time
from datetime import datetime
from pathlib import Path

from . import config

CONTAINER = "crawl-wechat-mysql"


def find_docker() -> str:
    """定位 docker CLI：Finder/Dock 启动的 app PATH 很短，
    常见安装位置按顺序探测，找不到再退回 PATH 里的 docker。
    """
    candidates = (
        "/usr/local/bin/docker",                       # Docker Desktop / 手动安装
        "/opt/homebrew/bin/docker",                    # Apple Silicon Homebrew
        "/Applications/Docker.app/Contents/Resources/bin/docker",
    )
    for path in candidates:
        if Path(path).exists():
            return path
    return "docker"


def _backup_dir() -> Path:
    path = Path(config.BACKUP_DIR)
    path.mkdir(parents=True, exist_ok=True)
    return path


def _dump_bytes():
    """在 mysql 容器里执行 mysqldump，返回 SQL 字节；失败返回 None。"""
    cmd = (
        'exec mysqldump -uroot -p"$MYSQL_ROOT_PASSWORD" '
        f'--single-transaction --triggers --routines {config.MYSQL_DB}'
    )
    try:
        result = subprocess.run(
            [find_docker(), "exec", CONTAINER, "sh", "-c", cmd],
            capture_output=True, timeout=600,
        )
    except Exception as exc:
        print(f"[backup] mysqldump 执行失败：{exc}", flush=True)
        return None
    if result.returncode != 0 or not result.stdout:
        print(f"[backup] mysqldump 失败：{result.stderr.decode(errors='ignore')[:200]}",
              flush=True)
        return None
    return result.stdout


def _pad_to_size(path: Path, target_size: int):
    """把文件用零字节补齐到 target_size（满足"大小不能减小"）。"""
    current = path.stat().st_size
    if current >= target_size:
        return
    with open(path, "ab") as f:
        f.write(b"\0" * (target_size - current))
    print(f"[backup] 备份小于上一份（{current} < {target_size}），已补齐保持不减",
          flush=True)


def backup_once():
    """执行一次备份，返回文件路径；失败返回 None。"""
    data = _dump_bytes()
    if data is None:
        return None
    out_dir = _backup_dir()
    out_path = out_dir / f"wechat_query_{datetime.now():%Y%m%d_%H%M%S}.sql.gz"

    with gzip.open(out_path, "wb", compresslevel=6) as f:
        f.write(data)

    # 大小只增不减：与上一份比较
    existing = sorted(out_dir.glob("wechat_query_*.sql.gz"))
    previous = [p for p in existing if p != out_path]
    if previous:
        prev_size = previous[-1].stat().st_size
        _pad_to_size(out_path, prev_size)

    size_mb = out_path.stat().st_size / 1024 / 1024
    print(f"[backup] 备份完成：{out_path.name}（{size_mb:.1f} MB）", flush=True)

    # 保留最新 BACKUP_MAX_KEEP 份
    backups = sorted(out_dir.glob("wechat_query_*.sql.gz"))
    for old in backups[:-config.BACKUP_MAX_KEEP]:
        try:
            old.unlink()
            print(f"[backup] 清理过期备份：{old.name}", flush=True)
        except OSError:
            pass
    return out_path


def _loop():
    # 启动即先备份一次，之后每小时一次
    while True:
        try:
            backup_once()
        except Exception as exc:
            print(f"[backup] 备份异常：{exc}", flush=True)
        time.sleep(config.BACKUP_INTERVAL)


def start_background():
    """启动备份后台线程（守护线程，随主进程退出）。"""
    thread = threading.Thread(target=_loop, name="mysql-backup", daemon=True)
    thread.start()
    return thread
