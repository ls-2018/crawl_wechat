# -*- coding: utf-8 -*-
"""给所有 print / 日志输出统一加 [HH:MM:SS] 时间前缀。

multiprocessing 的 spawn 子进程不会继承父进程包装过的 sys.stdout，
因此 server / crawl 子进程在模块导入时各自调用 install()（幂等）。
已带时间前缀的行（如 werkzeug 访问日志 [21:05:08] GET ...）不重复添加。
"""
import datetime
import re
import sys

_TS_PREFIX = re.compile(r"^\[\d{2}:\d{2}:\d{2}\]")


class _Stamped:
    def __init__(self, stream):
        self._stream = stream
        self._bol = True  # 是否位于行首

    def write(self, text):
        if isinstance(text, (bytes, bytearray)):
            # click/werkzeug 等库对流对象没有 encoding 属性时会直接写字节，
            # 此时原样透传（不做时间戳包装），避免破坏其编码假设
            self._stream.write(text)
            return len(text)
        if not text:
            return 0
        segs = text.split("\n")
        out = []
        bol = self._bol
        for i, seg in enumerate(segs):
            last = i == len(segs) - 1
            if (bol and (seg or not last)
                    and not _TS_PREFIX.match(seg)):
                out.append(
                    f"[{datetime.datetime.now().strftime('%H:%M:%S')}] {seg}")
            else:
                out.append(seg)
            if not last:
                out.append("\n")
                bol = True
        self._bol = text.endswith("\n")
        self._stream.write("".join(out))
        return len(text)

    def flush(self):
        self._stream.flush()

    def __getattr__(self, name):
        return getattr(self._stream, name)


def install():
    for attr in ("stdout", "stderr"):
        stream = getattr(sys, attr)
        if isinstance(stream, _Stamped):
            continue
        setattr(sys, attr, _Stamped(stream))
