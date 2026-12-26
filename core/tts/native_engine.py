"""core/tts/native_engine.py — 由本机的全模态模型自己发声(MiniCPM-o),接口与其它 TTS 引擎一样。

做成引擎链上的一员而不是另开一条路:分句流式、边生成边念、人一开口就停、说话时的声波与桌宠、
失败换下一个引擎,全部沿用同一套。播放与打断继承 Piper 的(同样是 WAV)。
"""

from __future__ import annotations

import asyncio
import os
import tempfile
from typing import Optional

from core.tts.piper_engine import PiperTTSEngine


class NativeOmniEngine(PiperTTSEngine):
    def __init__(self) -> None:
        self._active_proc = None

    def available(self) -> bool:
        from core.modality_bridge import resolve_audio_out
        from core.native_modal import get_active_backend

        return get_active_backend() is not None and resolve_audio_out() == "native"

    async def synthesize(self, text: str, voice: Optional[str] = None, output_path: Optional[str] = None) -> str:
        from core.native_modal import get_active_backend

        backend = get_active_backend()
        if backend is None:
            raise RuntimeError("全模态服务已断开")
        wav = await asyncio.to_thread(backend.synthesize, text)
        if output_path is None:
            fd, output_path = tempfile.mkstemp(suffix=".wav", prefix="galaxy_native_")
            os.close(fd)
        with open(output_path, "wb") as f:
            f.write(wav)
        return output_path
