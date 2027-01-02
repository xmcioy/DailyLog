"""统一日志时间戳。

服务进程的日志由 supervisord 重定向到 ``logs/server.log`` 并负责轮转
（``stdout_logfile_maxbytes`` / ``stdout_logfile_backups``），但输出内容本身
没有时间信息 —— 合并改名后，同一个文件里既有旧仓库历史异常又有当前运行信息，
排查时只能靠堆栈里的路径反推时代。

本模块在进程启动时给 ``sys.stdout`` / ``sys.stderr`` 套一层轻量包装，
在**每个逻辑行起始处**插入 ``YYYY-MM-DD HH:MM:SS `` 前缀：

* 覆盖 ``print``、第三方库输出、以及未捕获异常的多行 traceback；
* 不改变调用点，也不需要把每一处 ``print`` 换成日志函数；
* 只在服务进程的入口调用 ``install()``，命令行工具的输出保持原样。

设计约束：
* 幂等 —— 重复 ``install()`` 不会叠加包装；
* 线程安全 —— HTTP 服务多线程写同一个流，加锁保证前缀不串行；
* 透明 —— 其余属性（``buffer`` / ``encoding`` / ``fileno`` 等）通过
  ``__getattr__`` 转发给底层流，避免破坏依赖这些属性的库。
"""

from __future__ import annotations

import sys
import threading
import time

__all__ = ["install", "uninstall", "StampedStream", "STAMP_FORMAT"]

STAMP_FORMAT = "%Y-%m-%d %H:%M:%S"

_MARKER = "_dailylog_stamped"


class StampedStream:
    """给底层文本流加行首时间戳的透明包装。"""

    def __init__(self, stream):
        self._stream = stream
        self._lock = threading.Lock()
        self._at_line_start = True
        setattr(self, _MARKER, True)

    # --- 写入 ---------------------------------------------------------
    def write(self, text):
        if not isinstance(text, str) or not text:
            return 0
        with self._lock:
            stamp = None
            if self._at_line_start:
                stamp = time.strftime(STAMP_FORMAT) + " "
                text = stamp + text
            # 一次 write 里可能夹着多个换行（traceback / 多行 print）：
            # 这些后续行同样需要前缀，否则历史上的多行异常仍然没有时间信息。
            if "\n" in text[:-1]:
                if stamp is None:
                    stamp = time.strftime(STAMP_FORMAT) + " "
                parts = text.split("\n")
                text = "\n".join(
                    part if (i == 0 or not part) else stamp + part
                    for i, part in enumerate(parts)
                )
                # 末尾是空段说明文本以换行收尾，下一条写入从新行开始
                self._at_line_start = parts[-1] == ""
            else:
                self._at_line_start = text.endswith("\n")
            return self._stream.write(text)

    def writelines(self, lines):
        for line in lines:
            self.write(line)

    # --- 流接口转发 ---------------------------------------------------
    def flush(self):
        flush = getattr(self._stream, "flush", None)
        if flush:
            flush()

    def isatty(self):
        return False

    def writable(self):
        return True

    def close(self):
        # 不真正关闭底层流：service 退出时由解释器收尾
        self.flush()

    def __getattr__(self, name):
        return getattr(self._stream, name)

    def __repr__(self):
        return f"<StampedStream {self._stream!r}>"


def install():
    """给当前进程的 stdout/stderr 套上时间戳，幂等。"""
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is None or getattr(stream, _MARKER, False):
            continue
        setattr(sys, name, StampedStream(stream))


def uninstall():
    """还原原始流（主要供测试使用）。"""
    for name in ("stdout", "stderr"):
        stream = getattr(sys, name, None)
        if stream is not None and getattr(stream, _MARKER, False):
            setattr(sys, name, stream._stream)