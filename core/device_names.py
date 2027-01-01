"""core/device_names.py — 你给设备起的名字。

设备每次连上都会重新报自己叫什么(多半是型号);你起的名字存在这里(``$GALAXY_DATA_DIR/device_names.json``),
设备表登记、更新名字时都以它为准,所以面板、智能体、对话里听到的是同一个名字。
"""

from __future__ import annotations

import json
import logging
import os
import threading
from typing import Dict, Optional

logger = logging.getLogger("Galaxy.DeviceNames")

MAX_CHARS = 40
_lock = threading.Lock()
_names: Optional[Dict[str, str]] = None
_read_from = ""


def _load() -> Dict[str, str]:
    global _names, _read_from
    from core.data_paths import data_path

    path = data_path("device_names.json")
    if _names is None or path != _read_from:
        _read_from = path
        try:
            with open(path, "r", encoding="utf-8") as fh:
                _names = {str(k): str(v) for k, v in json.load(fh).items()}
        except FileNotFoundError:
            _names = {}
        except (OSError, ValueError, AttributeError) as exc:
            logger.warning("设备名字读不出来(%s): %s", path, exc)
            _names = {}
    return _names


def given(device_id: str) -> str:
    """你给它起的名字;没起过为空串。"""
    with _lock:
        return _load().get(device_id, "")


def give(device_id: str, name: str) -> str:
    """起名(空串 = 用回它自己报的)。返回存下的名字。"""
    name = " ".join(name.split())[:MAX_CHARS]
    with _lock:
        names = _load()
        if name:
            names[device_id] = name
        elif names.pop(device_id, None) is None:
            return ""
        os.makedirs(os.path.dirname(os.path.abspath(_read_from)), exist_ok=True)
        tmp = f"{_read_from}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(names, fh, ensure_ascii=False)
        os.replace(tmp, _read_from)
    return name
