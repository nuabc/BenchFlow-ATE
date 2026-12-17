# -*- coding: utf-8 -*-
"""Modbus RTU 驱动入口（**再导出层**）。

★ 为什么这个文件必须存在而不是删掉（审查确认的文档/代码不一致）：
  `docs/01-框架架构.md` 与 `docs/02-技术路线.md` 都把 **`framework/driver_modbus.py`**
  列为"Modbus RTU 驱动"的框架产出物，而它原先是一个**空文件**（仅 1 行空行）——
  维护者按文档找驱动会找到空文件，实际实现却在 `driver_modbus_impl.py`。
  两种改法（改文档 / 让文件名副其实）里选**后者**：文档已经是对外承诺，
  改文档会让所有引用它的说明失效；补一个入口层成本最低。

★ 这里**只做再导出**，不写任何协议逻辑：
  串口帧处理（CRC16、FC01/02/03/04/05/06/16、超时重试、异常响应）全部在
  `driver_modbus_impl.py` —— 单一实现，避免"两份 Modbus 各写一半"这种最难查的分裂。
"""
from __future__ import annotations

from framework.driver_modbus_impl import SerialTransport   # noqa: F401  (再导出)

__all__ = ['SerialTransport']