"""这台机器有没有能用的 NVIDIA 显卡 —— 不为了问这一句去 ``import torch``。

``import torch`` 要占近 500 MB 内存、几秒钟。以前开机时只为问一句 ``torch.cuda.is_available()`` 就把它整个
载进主进程：没有独立显卡的笔记本白付这笔钱，而答案永远是「没有」。现在先问驱动自带的 ``nvidia-smi``：
没有 N 卡就直接答没有；真有 N 卡，才值得载 torch 去确认它带不带 CUDA。
"""

from __future__ import annotations

import logging
import shutil
import subprocess
import sys
import time
from typing import Any, Dict, List, Optional, Tuple

logger = logging.getLogger("Galaxy.GpuProbe")

_QUERY = "index,name,memory.total,memory.free,memory.used,utilization.gpu,temperature.gpu"
_KEEP_S = 30.0
_last: Optional[Tuple[float, List[Dict[str, Any]]]] = None


def _num(text: str) -> float:
    try:
        return float(text)
    except ValueError:  # 有的卡某几项报 [N/A]
        return 0.0


def nvidia_gpus() -> List[Dict[str, Any]]:
    """``nvidia-smi`` 报的每一块卡；没有驱动 / 没有卡是空表。结果留 30 秒。"""
    global _last
    if _last is not None and time.monotonic() - _last[0] < _KEEP_S:
        return _last[1]
    rows: List[Dict[str, Any]] = []
    exe = shutil.which("nvidia-smi")
    if exe:
        try:
            out = subprocess.run(
                [exe, f"--query-gpu={_QUERY}", "--format=csv,noheader,nounits"],
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=8,
            )
            for line in out.stdout.splitlines() if out.returncode == 0 else ():
                cells = [c.strip() for c in line.split(",")]
                if len(cells) == 7:
                    rows.append(
                        {
                            "index": int(_num(cells[0])),
                            "name": cells[1],
                            "total_mb": int(_num(cells[2])),
                            "free_mb": int(_num(cells[3])),
                            "used_mb": int(_num(cells[4])),
                            "utilization": _num(cells[5]),
                            "temperature": _num(cells[6]),
                        }
                    )
        except (OSError, subprocess.SubprocessError) as exc:
            logger.debug("nvidia-smi 问不出来,按没有 N 卡: %s", exc)
    _last = (time.monotonic(), rows)
    return rows


def cuda_ready() -> bool:
    """torch 能不能用 CUDA。没有 N 卡时不载 torch。"""
    if "torch" not in sys.modules and not nvidia_gpus():
        return False
    try:
        import torch

        return bool(torch.cuda.is_available())
    except Exception as exc:  # noqa: BLE001 — 没装 / 装坏了都是「用不了」
        logger.debug("torch 不可用: %s", exc)
        return False


__all__ = ["cuda_ready", "nvidia_gpus"]
