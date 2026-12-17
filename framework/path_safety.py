# -*- coding: utf-8 -*-
"""Constrain user-supplied artifact names to their configured directory."""
from __future__ import annotations

import os
import re

_SAFE_STEM = re.compile(r'^[A-Za-z0-9][A-Za-z0-9_.-]{0,127}$')


def confined_file(directory: str, name: str, extension: str) -> str:
    """Return a path beneath directory; reject traversal, absolute paths and bad suffixes."""
    if not isinstance(name, str) or not name or name in ('.', '..'):
        raise ValueError('文件名无效')
    if os.path.basename(name) != name or '/' in name or '\\' in name:
        raise ValueError('文件名不得包含目录')
    if not name.endswith(extension):
        raise ValueError(f'文件扩展名必须为 {extension}')
    stem = name[:-len(extension)]
    if not _SAFE_STEM.fullmatch(stem):
        raise ValueError('文件名仅允许字母、数字、点、下划线和连字符')
    base = os.path.realpath(directory)
    target = os.path.realpath(os.path.join(base, name))
    if os.path.commonpath((base, target)) != base:
        raise ValueError('文件路径越界')
    return target
