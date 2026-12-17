# -*- coding: utf-8 -*-
"""ATS922 日志配置 —— 让 `logging` 真的有一个去处

★★ 为什么需要这个模块（真实缺陷，不是"规范建议"）★
  全工程已有的报警调用点（实测 4 处，且都是**安全相关**的级别）：
      `framework/executor.py`   : error   'WRITE FAILED …'（写命令失败）
      `framework/executor.py`   : critical（关断失败）
      `framework/safety.py`     : critical（安全联锁）
      `framework/supervisor.py` : warning （日志归档失败）
  而全工程 **`basicConfig` / `addHandler` / `FileHandler` 命中数 = 0**
  ⇒ 这些消息走的是 Python 的 **lastResort handler**：只有 WARNING 及以上、
    只写 **stderr**、无格式、无时间戳、**不落盘**。
  后果：以 GUI/服务方式启动（无控制台）时，**安全联锁的 critical 完全不可见**，
  而且事后无从追查 —— 出事时最需要的那条记录恰好不存在。

★★ 设计口径 ★
  1. **不劫持 root logger 的级别**：只加 handler，不改 `setLevel`。
     理由：库代码擅自改全局级别会静默吞掉调用方的日志（经典的"日志消失了"故障）。
     级别由**本模块创建的那一个 logger**（`ats922`）显式设定。
  2. **幂等**：重复调用不会叠加 handler（否则每调一次日志多写一份）。
     服务重启、测试里多次构造 server 都会触发这里。
  3. **双出口**：文件（留证，带轮转）+ stderr（现场看得见）。
     ★ 文件轮转**不用** `logging.handlers.RotatingFileHandler` 的默认行为，
       而是复用本工程的 `retention` 纪律：日志文件也**只归档不删除**。
       `RotatingFileHandler` 默认 `backupCount` 到点就 **unlink 旧文件**，
       与本工程"证据不消失"的口径冲突。
  4. **失败不致命**：日志目录建不出来（只读盘/权限）时降级为仅 stderr，
     绝不因为"日志写不了"就让设备起不来。
"""
from __future__ import annotations

import logging
import os
import sys

LOGGER_NAME = 'ats922'
_configured = False


class _ArchiveRotatingHandler(logging.Handler):
    """按大小轮转，但**归档而不是删除**（与 framework/retention.py 同口径）。

    ★ 为什么不直接用 `RotatingFileHandler`：它到 `backupCount` 就删最旧的那个。
      日志（尤其安全事件）属于证据，本工程的纪律是**只归档不删除**。
      这里保留 N 个历史文件后，把最旧的**改名为 `.gz`** 留在原地。
    """

    def __init__(self, path: str, max_bytes: int, keep: int = 5):
        super().__init__()
        self.path = path
        self.max_bytes = max(0, int(max_bytes))
        self.keep = max(1, int(keep))
        self._stream = None

    def _open(self):
        if self._stream is None:
            os.makedirs(os.path.dirname(self.path), exist_ok=True)
            self._stream = open(self.path, 'a', encoding='utf-8')

    def _roll(self):
        """把当前文件压成 .gz 存档，然后开新文件。"""
        try:
            if self._stream:
                self._stream.close()
            self._stream = None
            if os.path.isfile(self.path):
                import gzip
                import shutil
                import time as _t
                stamp = _t.strftime('%Y%m%d_%H%M%S')
                dst = f'{self.path}.{stamp}.gz'
                n = 0
                while os.path.exists(dst):        # 同一秒内多次轮转不覆盖
                    n += 1
                    dst = f'{self.path}.{stamp}_{n}.gz'
                with open(self.path, 'rb') as fi, gzip.open(dst, 'wb') as fo:
                    shutil.copyfileobj(fi, fo)
                os.remove(self.path)
                self._prune()
        except OSError:
            pass                                   # 轮转失败不该影响记录
        finally:
            self._open()

    def _prune(self):
        """超过 keep 个存档时，把最旧的**再压一层保留**（仍不删除）。

        ★ 这里刻意只做"合并成一个长期档案"而不是删除：
          超过 5 个的历史日志会累积成 `*.old.gz`。现场真要把它们清走，
          属于运维决策，不该由库悄悄做。
        """
        try:
            d = os.path.dirname(self.path)
            base = os.path.basename(self.path)
            arch = sorted(f for f in os.listdir(d)
                          if f.startswith(base + '.') and f.endswith('.gz'))
            if len(arch) <= self.keep:
                return
            import gzip
            import shutil
            old = os.path.join(d, base + '.old.gz')
            with gzip.open(old, 'ab') as fo:
                for f in arch[:len(arch) - self.keep]:
                    p = os.path.join(d, f)
                    with gzip.open(p, 'rb') as fi:
                        shutil.copyfileobj(fi, fo)
                    os.remove(p)
        except OSError:
            pass

    def emit(self, record):
        try:
            self._open()
            if self.max_bytes and self._stream.tell() >= self.max_bytes:
                self._roll()
            self._stream.write(self.format(record) + '\n')
            self._stream.flush()
        except Exception:                                     # noqa: BLE001
            self.handleError(record)

    def close(self):
        try:
            if self._stream:
                self._stream.close()
        except OSError:
            pass
        finally:
            self._stream = None
            super().close()


def setup(log_dir: str | None = None, level: str = 'INFO',
          max_bytes: int = 8 * 1024 * 1024, console: bool = True) -> logging.Logger:
    """配置 `ats922` logger。**幂等**，重复调用只生效一次。

    :param log_dir: 日志目录；None ⇒ 不写文件（仅 stderr）
    :param level: 本 logger 的级别
    :param max_bytes: 单文件轮转阈值（0 = 不轮转）
    :param console: 是否同时输出到 stderr
    """
    global _configured
    log = logging.getLogger(LOGGER_NAME)
    if _configured:
        return log
    log.setLevel(getattr(logging, str(level).upper(), logging.INFO))
    # ★ 不设 propagate=False：保留向上传播，方便宿主（如测试框架）自行收集。
    #   但由于本 logger 已有 handler，不会重复输出（root 无 handler 时）。
    fmt = logging.Formatter(
        '%(asctime)s %(levelname)-7s %(name)s %(message)s',
        datefmt='%Y-%m-%d %H:%M:%S')

    if log_dir:
        try:
            fh = _ArchiveRotatingHandler(
                os.path.join(log_dir, 'ats922.log'), max_bytes)
            fh.setFormatter(fmt)
            log.addHandler(fh)
        except Exception:                                     # noqa: BLE001
            pass                                              # 写不了盘也要能跑
    if console:
        sh = logging.StreamHandler(sys.stderr)
        sh.setFormatter(fmt)
        log.addHandler(sh)

    _configured = True
    return log


def reset_for_tests():
    """仅供测试：拆掉已装 handler，让下一次 `setup()` 能重新生效。"""
    global _configured
    log = logging.getLogger(LOGGER_NAME)
    for h in list(log.handlers):
        try:
            h.close()
        except Exception:                                     # noqa: BLE001
            pass
        log.removeHandler(h)
    _configured = False


def get(name: str = '') -> logging.Logger:
    """取子 logger：`get('retention')` → `ats922.retention`。"""
    return logging.getLogger(f'{LOGGER_NAME}.{name}' if name else LOGGER_NAME)
