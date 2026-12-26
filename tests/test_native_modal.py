"""tests/test_native_modal.py
================================
全模态模型自己听和说:接上它的服务、跟着档位开关、失败落回桥。

服务是**真起的 HTTP 服务**,接口与回包的形状照 vLLM-Omni / SGLang-Omni 的来(``/v1/models``、
``/v1/chat/completions``,声音在 ``message.audio.data``,可能单独放在第二个 choice 里)。从前这里注入的是
假的收发函数,于是代码请求了一个没有任何服务提供的地址,测试也全绿。
"""

from __future__ import annotations

import asyncio
import base64
import io
import json
import os
import threading
import wave
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

import core.model_catalog as mc
import core.native_modal as nm
import core.speech_output as so
from core.native_modal import MiniCPMNativeBackend


def _wav(seconds=0.1, rate=24000):
    buf = io.BytesIO()
    with wave.open(buf, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(rate)
        w.writeframes(b"\x10\x00" * int(seconds * rate))
    return buf.getvalue()


class _Omni:
    """按真实接口应答的全模态服务。"""

    def __init__(self, model="openbmb/MiniCPM-o-4_5", port=0):
        self.model = model
        self.asked = []
        self.heard_as = "今天天气怎么样"
        self.reads_as = None  # None = 照稿念
        self.gives_audio = True
        omni = self

        class _H(BaseHTTPRequestHandler):
            def log_message(self, *a):
                pass

            def _send(self, code, obj):
                raw = json.dumps(obj).encode()
                self.send_response(code)
                self.send_header("Content-Length", str(len(raw)))
                self.end_headers()
                self.wfile.write(raw)

            def do_GET(self):
                if self.path == "/v1/models":
                    self._send(200, {"object": "list", "data": [{"id": omni.model, "object": "model"}]})
                else:
                    self._send(404, {"detail": "Not Found"})

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                omni.asked.append((self.path, body))
                if self.path != "/v1/chat/completions":
                    return self._send(404, {"detail": "Not Found"})
                if "audio" not in body.get("modalities", []):
                    return self._send(200, {"choices": [{"index": 0, "message": {"content": omni.heard_as}}]})
                text = omni.reads_as if omni.reads_as is not None else body["messages"][-1]["content"]
                choices = [{"index": 0, "message": {"role": "assistant", "content": text, "audio": None}}]
                if omni.gives_audio:
                    data = base64.b64encode(_wav()).decode()
                    choices.append({"index": 0, "message": {"content": None, "audio": {"id": "a", "data": data}}})
                self._send(200, {"choices": choices})

        self._srv = ThreadingHTTPServer(("127.0.0.1", port), _H)
        self.port = self._srv.server_address[1]
        self.url = f"http://127.0.0.1:{self.port}"
        threading.Thread(target=self._srv.serve_forever, daemon=True).start()

    def close(self):
        self._srv.shutdown()
        self._srv.server_close()


@pytest.fixture
def omni():
    s = _Omni()
    yield s
    s.close()


@pytest.fixture(autouse=True)
def _isolate(tmp_path, monkeypatch):
    """档位记录重定向到临时目录;激活会直接写 os.environ、换掉全局引擎,用完还原,不漏进后面的用例。"""
    monkeypatch.setattr(mc, "_STATE_FILE", tmp_path / "runtime" / "model_state.json")
    monkeypatch.setattr(mc, "_LEGACY_TIER_FILE", tmp_path / ".galaxy_tier")
    monkeypatch.setattr(mc, "_LEGACY_MODEL_FILE", tmp_path / ".galaxy_model")
    monkeypatch.setattr(so, "warm_speech_engine", lambda: None)
    monkeypatch.setattr(so, "_failed_engine_types", set())
    watched = ("GALAXY_MODEL_TIER", "OLLAMA_MODEL", "GALAXY_NATIVE_AUDIO", "GALAXY_PERCEPTION_MODEL")
    saved = {k: os.environ.get(k) for k in watched}
    for k in watched:
        os.environ.pop(k, None)
    try:
        yield
    finally:
        nm.deactivate()
        so._engine, so._engine_failed = None, False
        for k, v in saved.items():
            os.environ.pop(k, None)
            if v is not None:
                os.environ[k] = v


# ── 在不在 ────────────────────────────────────────────────────────────────────


def test_reachable_asks_what_the_server_runs(omni):
    be = MiniCPMNativeBackend(omni.url)
    assert be.reachable() is True
    assert be.model == omni.model  # 之后请求里报的就是服务自己的名字


def test_a_text_only_server_on_that_port_is_not_ears_and_mouth():
    s = _Omni(model="qwen3:8b")
    try:
        assert MiniCPMNativeBackend(s.url).reachable() is False
    finally:
        s.close()


def test_nothing_there():
    assert MiniCPMNativeBackend("http://127.0.0.1:9").reachable() is False


# ── 听 ────────────────────────────────────────────────────────────────────────


def _connected(omni):
    be = MiniCPMNativeBackend(omni.url)
    assert nm.activate(be, wait=False) is True
    return be


def test_hears_wav_through_the_real_interface(omni):
    omni.heard_as = '今天天气怎么样\n||{"wer": 0.0}'
    be = _connected(omni)
    wav = base64.b64encode(_wav(rate=16000)).decode()
    assert be.understand_audio(wav, mime="audio/wav") == "今天天气怎么样"  # 后面附的自评不是人说的
    path, body = omni.asked[-1]
    assert path == "/v1/chat/completions" and body["model"] == omni.model
    part = body["messages"][0]["content"][0]
    assert part == {"type": "input_audio", "input_audio": {"data": wav, "format": "wav"}}


def test_browser_recordings_are_turned_into_wav(omni):
    av = pytest.importorskip("av")
    import numpy as np

    buf = io.BytesIO()
    with av.open(buf, "w", format="webm") as c:
        st = c.add_stream("libopus", rate=48000, layout="mono")
        tone = (np.sin(np.arange(48000) / 48000 * 2 * np.pi * 440) * 9000).astype("<i2")
        for i in range(0, 48000, 960):
            f = av.AudioFrame.from_ndarray(tone[None, i : i + 960], format="s16", layout="mono")
            f.sample_rate = 48000
            c.mux(st.encode(f))
        c.mux(st.encode(None))
    be = _connected(omni)
    assert be.understand_audio(base64.b64encode(buf.getvalue()).decode(), mime="audio/webm")
    sent = omni.asked[-1][1]["messages"][0]["content"][0]["input_audio"]
    with wave.open(io.BytesIO(base64.b64decode(sent["data"]))) as w:
        assert w.getframerate() == 16000 and 0.9 < w.getnframes() / 16000 < 1.1


def test_transcribe_uses_native_and_falls_back_when_it_hears_nothing(omni, monkeypatch):
    import core.modality_bridge as mb

    _connected(omni)
    wav = base64.b64encode(_wav()).decode()
    assert mb.transcribe_b64(wav, mime="audio/wav") == "今天天气怎么样"
    omni.heard_as = ""
    monkeypatch.setattr(mb, "_get_asr", lambda: type("A", (), {"transcribe": lambda *a, **k: "听写的"})())
    monkeypatch.setattr(mb, "_decode_audio_to_pcm", lambda raw: [0.0])
    assert mb.transcribe_b64(wav, mime="audio/wav") == "听写的"


# ── 说 ────────────────────────────────────────────────────────────────────────


def test_speaks_through_the_real_interface(omni):
    be = _connected(omni)
    audio = be.synthesize("你好,今天有什么安排?")
    assert audio[:4] == b"RIFF"
    body = omni.asked[-1][1]
    assert body["modalities"] == ["text", "audio"]
    assert body["messages"][-1] == {"role": "user", "content": "你好,今天有什么安排?"}


def test_answering_instead_of_reading_is_not_played(omni):
    be = _connected(omni)
    omni.reads_as = "我今天没有什么安排,你呢?想去哪里玩?"
    with pytest.raises(RuntimeError):
        be.synthesize("你好,今天有什么安排?")


def test_no_audio_back_is_a_failure(omni):
    be = _connected(omni)
    omni.gives_audio = False
    with pytest.raises(RuntimeError):
        be.synthesize("你好")


# ── 接上 / 断开 ───────────────────────────────────────────────────────────────


def test_connecting_opens_the_gate_and_leaving_closes_it(omni):
    be = _connected(omni)
    assert nm.get_active_backend() is be
    assert os.environ["GALAXY_NATIVE_AUDIO"] == "1"
    nm.on_tier_changed("A")
    assert nm.get_active_backend() is None
    assert "GALAXY_NATIVE_AUDIO" not in os.environ


def test_a_gate_set_by_hand_is_left_alone(monkeypatch):
    monkeypatch.setenv("GALAXY_NATIVE_AUDIO", "1")
    nm.deactivate()
    assert os.environ["GALAXY_NATIVE_AUDIO"] == "1"


def _until(cond, seconds=5.0):
    done = threading.Event()
    for _ in range(int(seconds / 0.02)):
        if cond():
            return True
        done.wait(0.02)
    return False


def test_it_is_picked_up_when_the_server_starts_later(monkeypatch):
    monkeypatch.setattr(nm, "_RETRY_S", 0.05)
    s = _Omni()
    port = s.port
    s.close()
    assert nm.activate(MiniCPMNativeBackend(f"http://127.0.0.1:{port}")) is False
    assert nm.activate(MiniCPMNativeBackend("http://127.0.0.1:9")) is False  # 已经有一个在等,不重复
    s = _Omni(port=port)
    try:
        assert _until(lambda: nm.get_active_backend() is not None)
    finally:
        s.close()


def test_leaving_the_tier_stops_the_waiting(monkeypatch):
    monkeypatch.setattr(nm, "_RETRY_S", 0.05)
    up = threading.Event()

    class _Late(MiniCPMNativeBackend):
        def reachable(self, timeout=2.0):
            return up.is_set()

    nm.activate(_Late("http://x"))
    nm.deactivate()
    up.set()
    assert not _until(lambda: nm.get_active_backend() is not None, 0.4)


def test_leaving_while_connecting_wins():
    class _Race(MiniCPMNativeBackend):
        def reachable(self, timeout=2.0):
            nm.deactivate()  # 试探的这一刻人切走了
            return True

    assert nm.activate(_Race("http://x"), wait=False) is False
    assert nm.get_active_backend() is None
    assert "GALAXY_NATIVE_AUDIO" not in os.environ


def test_a_server_that_dies_is_dropped_and_picked_up_again(omni, monkeypatch):
    monkeypatch.setattr(nm, "_RETRY_S", 0.05)
    be = _connected(omni)
    omni.close()
    with pytest.raises(Exception):
        be.synthesize("你好")
    assert nm.get_active_backend() is None  # 不再假装原生
    back = _Omni(port=omni.port)
    try:
        assert _until(lambda: nm.get_active_backend() is be)
    finally:
        back.close()


def test_startup_reconnects_for_the_saved_tier(omni, monkeypatch):
    """档位是上次选的:重启之后没有人会再点一遍,得自己接上。"""
    monkeypatch.setenv("GALAXY_MINICPM_SERVER_URL", omni.url)
    monkeypatch.setattr(nm, "_auto_activation_allowed", lambda: True)
    mc.save_tier("A")
    nm.resume_for_saved_tier()
    assert nm.get_active_backend() is None
    mc._write_state("B", "openbmb/minicpm-o4.5", "")
    nm.resume_for_saved_tier()
    assert nm.get_active_backend() is not None


def test_nothing_is_contacted_automatically_during_tests():
    nm.on_tier_changed("B", background=False)
    mc.save_tier("B", main_brain="openbmb/minicpm-o4.5")
    assert nm._active_backend is None and nm._waiting is None


# ── 判据:看档位构成,不看档位字母 ────────────────────────────────────────────


def test_tier_wants_native_reads_the_tier_composition_not_the_letter(monkeypatch):
    """含 MiniCPM-o 的档都要原生 —— 复合档(C)也算。

    原来这里写死 ``key == "B"``。B 档确实只有它一个模型,所以当时不错;但一旦
    出现**含 MiniCPM-o 的复合档**,写死字母那一支会走 deactivate(),
    于是能力表(``tier_effective_io("C")`` 判 audio_out=native)说"说=原生"、
    后端却被注销 —— 协商层照着能力表去用一条已经关掉的通路。判据分家的形状。

    感知位**选中的是谁**必须安排出来再断言:选择会被生产代码导出到
    ``GALAXY_PERCEPTION_MODEL``(见 ``core/model_catalog.py``),同进程里只要先跑过
    任何一条走模型选择的用例,这里读到的就不再是默认值 —— 判据会随执行顺序变红。
    """
    from core import model_catalog as mc

    monkeypatch.setenv("GALAXY_PERCEPTION_MODEL", nm.SERVED_MODEL_TAG)
    assert nm.tier_wants_native("B") is True
    assert nm.tier_wants_native("C") is True, "复合档里的感知位就是 MiniCPM-o,却被判成不需要原生"
    assert nm.tier_wants_native("A") is False
    assert nm.tier_wants_native("Z") is False
    # 与能力表同口径:说"说=原生"的档,必须也判"需要原生后端"。
    for key in ("A", "B", "C"):
        speaks_native = mc.tier_effective_io(key).audio_out == "native"
        assert nm.tier_wants_native(key) == speaks_native, f"{key} 档:能力表与后端激活判据分家了"


def test_tier_wants_native_follows_the_swapped_perception_model(monkeypatch):
    """感知位换成别的型号后,C 档就不该再要原生后端。

    上一条钉的是"档里有它就要",这一条钉的是判据的另一半:看的是**这一位上真正
    选中的那个**,不是候选表里挂没挂着。两条各钉一个方向,``auto`` 落到哪边就不
    再由"谁先跑过什么"决定。
    """
    monkeypatch.setenv("GALAXY_PERCEPTION_MODEL", "gemma4:12b")
    assert nm.tier_wants_native("C") is False, "感知位已经换成 Gemma,却仍判要原生后端"


def test_composite_tier_does_not_deactivate_the_native_backend(omni, monkeypatch):
    """切到 C 档不许把已接上的原生后端断掉。"""
    monkeypatch.setenv("GALAXY_PERCEPTION_MODEL", nm.SERVED_MODEL_TAG)
    _connected(omni)
    nm.on_tier_changed("C")
    assert nm._active_backend is not None, "切 C 档把原生听/说关掉了 —— 感知位的耳朵嘴巴就哑了"


def test_auto_activation_disabled_by_env(monkeypatch):
    monkeypatch.setenv("GALAXY_NATIVE_MODAL_AUTO", "0")
    assert nm._auto_activation_allowed() is False
