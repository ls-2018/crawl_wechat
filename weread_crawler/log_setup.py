# -*- coding: utf-8 -*-
"""应用日志轮转。必须在主进程打开 app.log 之前调用。"""
import os
from pathlib import Path


def rotate_file(path, max_bytes=20 * 1024 * 1024, backups=3):
    """超过阈值时依次重命名为 .1/.2...，不复制、不截断打开中的文件。

    只在 launcher 启动、尚未打开新日志 fd 前调用；子进程继承 fd，不轮转。
    """
    path = Path(path)
    try:
        if not path.exists() or path.stat().st_size < max_bytes:
            return False
        for index in range(max(0, backups - 1), 0, -1):
            src = path.with_name(f"{path.name}.{index}")
            dst = path.with_name(f"{path.name}.{index + 1}")
            if src.exists():
                os.replace(src, dst)
        os.replace(path, path.with_name(path.name + ".1"))
        return True
    except OSError:
        # 日志轮转失败不能阻止应用启动；继续追加写。
        return False
