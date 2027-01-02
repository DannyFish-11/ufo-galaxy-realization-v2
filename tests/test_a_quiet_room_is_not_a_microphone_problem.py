"""开机后 20 秒里没人说话 —— 那是正常的,不该在控制台上念一条 WARNING。

所有者真机日志(每次开机一条)::

    WARNING | 🎙️ 麦克风在收音,但 20s 内(170 块)【VAD 从未判定为说话】——这段时间没人说话就属正常;……

诊断(``tests/test_voice_input_watchdog.py``)仍然要能说出「说了话却没听见」—— 区分靠响度:有人声那么响的块、VAD 却没判成说话,才告诉人。
"""

from __future__ import annotations

import numpy as np
import pytest

import core.multimodal.audio_capture_service as acs


@pytest.mark.parametrize(
    "samples,loud",
    [
        (np.zeros(1600, dtype=np.float32), False),
        (np.full(1600, 0.003, dtype=np.float32), False),
        (np.full(1600, 0.1, dtype=np.float32), True),
    ],
)
def test_voice_level_is_told_apart_from_room_noise(samples, loud):
    assert (acs._rms(samples) >= acs._VOICE_LEVEL_RMS) is loud
