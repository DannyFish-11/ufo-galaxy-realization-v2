"""不花钱的实时对话:几个开源小件在本机拼出来的那种(``core.voice_local_talk``)。

听写、模型、合成都换成替身,真跑的是:切句、说没说完、什么时候开口、插话、看画面,以及自动挑哪一家。
"""

from __future__ import annotations

import asyncio
import itertools
import types

import pytest

np = pytest.importorskip("numpy")

import core.voice_duplex_session as vds  # noqa: E402
import core.voice_local_talk as vlt  # noqa: E402
from core.voice_duplex_adapters import DuplexEventType as T  # noqa: E402
from core.voice_duplex_capability import duplex_capability  # noqa: E402
from core.voice_duplex_session import DuplexSessionConfig, open_realtime  # noqa: E402

ENV = (
    "GALAXY_REALTIME_PROVIDER",
    "GALAXY_REALTIME_API_KEY",
    "GALAXY_REALTIME_URL",
    "GALAXY_REALTIME_MODEL",
    "GALAXY_NATIVE_AUDIO",
    "GALAXY_VOICE_EAGERNESS",
)


@pytest.fixture(autouse=True)
def _clean(monkeypatch):
    for k in ENV:
        monkeypatch.delenv(k, raising=False)
    for layer in ("_from_panel", "_from_vault"):
        monkeypatch.setattr(f"core.secret_resolution.{layer}", lambda _k: "")
    monkeypatch.setattr(vds, "_native_audio_on", lambda: False)
    monkeypatch.setattr(vlt, "why_not", lambda: "")


# ── 自动挑哪一家 ──────────────────────────────────────────────────────────


def test_a_cloud_key_alone_never_starts_a_paid_service(monkeypatch):
    for k in ("OPENAI_API_KEY", "QWEN_API_KEY", "GOOGLE_API_KEY", "STEP_API_KEY"):
        monkeypatch.setenv(k, "sk-" + "7" * 40)
    cap = duplex_capability()
    assert cap.available and cap.source == "local_talk" and not cap.metered
    monkeypatch.setenv("GALAXY_REALTIME_PROVIDER", "qwen_realtime")
    assert duplex_capability().metered


def test_nothing_free_and_nothing_chosen_means_turn_based(monkeypatch):
    monkeypatch.setattr(vlt, "why_not", lambda: "缺件")
    monkeypatch.setenv("OPENAI_API_KEY", "sk-" + "7" * 40)
    assert DuplexSessionConfig.from_env() is None and not duplex_capability().available


async def test_the_omni_model_comes_first_and_ours_takes_over_when_it_fails(parts, monkeypatch):
    async def _refuse(ws):
        await ws.close()

    websockets = pytest.importorskip("websockets")
    async with websockets.serve(_refuse, "127.0.0.1", 0) as srv:
        url = f"ws://127.0.0.1:{srv.sockets[0].getsockname()[1]}/v1/realtime"
        monkeypatch.setattr(vds, "_native_audio_on", lambda: True)
        monkeypatch.setattr(vds, "native_realtime_url", lambda: url)
        assert DuplexSessionConfig.from_env().url == url
        told = []
        sess = await open_realtime(lambda cfg: told.append(cfg.provider))
        assert isinstance(sess, vlt.LocalTalk) and told == ["openai_realtime", "local_talk"]
        await sess.close()


# ── 一场对话 ──────────────────────────────────────────────────────────────


class Parts:
    """听写按顺序给出 ``heard``;模型按顺序给出 ``replies``;每个字念 ``pace`` 秒。"""

    def __init__(self):
        self.heard, self.replies, self.asked, self.pace, self.slow = [], [], [], 0.01, 0.0

    async def chat(self, messages, *, stream, task_type, **_):
        assert task_type == "fast_response"
        self.asked.append(messages)
        reply = self.replies.pop(0)
        await asyncio.sleep(self.slow)
        for ch in reply:
            stream.feed(ch)
            await asyncio.sleep(0)
        return types.SimpleNamespace(content=reply)


@pytest.fixture
def parts(monkeypatch, tmp_path):
    p = Parts()
    monkeypatch.setattr("core.modality_bridge._get_asr", lambda: object())
    monkeypatch.setattr(
        "core.modality_bridge.transcribe_quickly", lambda _pcm, _rate: p.heard.pop(0) if p.heard else ""
    )

    async def ready():
        return object()

    names = itertools.count()  # 不能按现有文件数取名:念完的会删,后一句就和前一句重名、互相删掉

    async def synth(text):
        path = tmp_path / f"{next(names)}.pcm"
        path.write_text(text, encoding="utf-8")
        return str(path)

    monkeypatch.setattr("core.speech_output.speech_engine_ready", ready)
    monkeypatch.setattr("core.speech_output.synthesize_to_file", synth)
    monkeypatch.setattr(
        "core.modality_bridge._decode_audio_to_pcm",
        lambda raw, rate: np.full(int(len(raw.decode()) * p.pace * rate), 0.1, "f4"),
    )
    monkeypatch.setattr("core.llm.route_authority.get_llm_route_authority", lambda: p)
    return p


class Ear:
    """麦克风:按块喂,快于真实时间;``fast`` 秒真实时间走一块(0.1 秒的声音)。"""

    def __init__(self, sess):
        self.sess, self.rng = sess, np.random.default_rng(0)
        self.sess._vad.process_frame = lambda f: types.SimpleNamespace(is_speaking=bool(np.abs(f).max() > 0.1))

    async def hears(self, seconds, loud, fast=0.004):
        for _ in range(round(seconds * 10)):
            x = self.rng.normal(0, 3000 if loud else 5, 1600).clip(-20000, 20000).astype("<i2")
            await self.sess.send_audio(x.tobytes())
            await asyncio.sleep(fast)


async def _open(instructions="你是 Galaxy"):
    sess = await open_realtime(lambda cfg: setattr(cfg, "instructions", instructions))
    assert isinstance(sess, vlt.LocalTalk)
    return sess, Ear(sess)


async def _until(sess, kind, timeout=3.0):
    seen = []
    while not seen or seen[-1].type is not kind:
        ev = await sess.next_event(timeout=timeout)
        assert ev is not None, [e.type for e in seen]
        seen.append(ev)
    return seen


async def test_it_answers_as_soon_as_he_stops(parts):
    parts.heard, parts.replies = ["今天星期几?"], ["今天星期天。要我查日程吗?"]
    sess, ear = await _open()
    await ear.hears(1.0, True)
    await ear.hears(0.3, False)
    kinds = [e.type for e in await _until(sess, T.RESPONSE_DONE)]
    assert kinds[:3] == [T.USER_SPEECH_STARTED, T.USER_SPEECH_STOPPED, T.FINAL_TRANSCRIPT]
    assert kinds[3:-1] == [T.ASSISTANT_TEXT_DELTA, T.ASSISTANT_AUDIO_DELTA] * 2
    assert sess._history == [
        {"role": "user", "content": "今天星期几?"},
        {"role": "assistant", "content": "今天星期天。要我查日程吗?"},
    ]
    await sess.close()


async def test_going_on_before_it_has_spoken_makes_one_sentence(parts):
    parts.heard, parts.replies, parts.slow = ["帮我看看天气。", "明天的。"], ["今天晴。", "明天晴。"], 0.2
    sess, ear = await _open()
    await ear.hears(0.6, True)
    await ear.hears(0.2, False, fast=0.02)
    await ear.hears(0.6, True)  # 它还在想,他又接着说
    await ear.hears(0.2, False, fast=0.02)
    said = "".join(e.text for e in await _until(sess, T.RESPONSE_DONE) if e.type is T.ASSISTANT_TEXT_DELTA)
    assert said == "明天晴。" and sess._history[0]["content"] == "帮我看看天气。\n明天的。"
    await sess.close()


async def test_calling_again_while_it_thinks_does_not_start_it_over(parts, monkeypatch):
    """慢的机器上想一句要半分钟:他等急了再喊一声,不把想了一半的扔掉 —— 扔了就永远没有回答。答完接着答后一句。"""
    monkeypatch.setattr(vlt, "_SAME_BREATH_S", 0.1)
    parts.heard, parts.replies, parts.slow = ["今天星期几?", "听得见吗?"], ["今天星期天。", "听得见。"], 0.6
    sess, ear = await _open()
    await ear.hears(0.6, True)
    await ear.hears(0.3, False, fast=0.06)
    await ear.hears(0.6, True)
    await ear.hears(0.3, False, fast=0.02)
    for _ in range(2):
        await _until(sess, T.RESPONSE_DONE)
    assert [m["content"] for m in sess._history] == ["今天星期几?", "今天星期天。", "听得见吗?", "听得见。"]
    assert len(parts.asked) == 2
    await sess.close()


async def test_it_does_not_start_talking_while_he_is_talking(parts, monkeypatch):
    monkeypatch.setattr(vlt, "_SAME_BREATH_S", 0.1)
    parts.heard, parts.replies, parts.slow = ["今天星期几?", "听得见吗?"], ["今天星期天。", "听得见。"], 0.4
    sess, ear = await _open()
    await ear.hears(0.6, True)
    await ear.hears(0.3, False, fast=0.06)
    await ear.hears(1.0, True, fast=0.06)  # 它想好的时候他正说着
    await ear.hears(0.3, False, fast=0.02)
    kinds = [e.type for e in await _until(sess, T.RESPONSE_DONE)]
    assert kinds.index(T.ASSISTANT_AUDIO_DELTA) > [i for i, k in enumerate(kinds) if k is T.USER_SPEECH_STOPPED][1]
    await sess.close()


async def test_it_waits_when_he_is_obviously_not_done(parts, monkeypatch):
    monkeypatch.setattr("core.voice_dialog_policy.end_of_turn_wait", lambda _t: 0.3)
    parts.heard, parts.replies = ["帮我把。", "帮我把灯打开。"], ["好,我去开。"]
    sess, ear = await _open()
    await ear.hears(0.6, True)
    await ear.hears(0.3, False, fast=0.02)  # 停了一下,话明显没完:不交出去
    await ear.hears(0.6, True)
    await ear.hears(0.3, False, fast=0.02)
    heard = [e.text for e in await _until(sess, T.RESPONSE_DONE) if e.type is T.FINAL_TRANSCRIPT]
    assert heard == ["帮我把灯打开。"]
    await sess.close()


async def test_a_nod_lets_it_go_on_and_real_words_stop_it(parts):
    parts.pace = 0.05
    parts.heard, parts.replies = ["嗯", "换一个。"], [
        "第一句话讲完。第二句话讲完。第三句话讲完。第四句话讲完。",
        "好,换了。",
    ]
    sess, ear = await _open()
    await sess.send_text("讲个故事")
    await _until(sess, T.ASSISTANT_AUDIO_DELTA)
    await ear.hears(0.3, True)
    await ear.hears(0.2, False, fast=0.02)
    assert sess.responding  # 「嗯」不是打断
    await ear.hears(0.3, True)
    await ear.hears(0.2, False, fast=0.02)
    await _until(sess, T.RESPONSE_DONE)
    await _until(sess, T.RESPONSE_DONE)
    told = sess._history[1]["content"]
    assert told.startswith("第一句话讲完。") and "第四句" not in told  # 没说出口的不记成说过
    assert [m["content"] for m in sess._history[2:]] == ["换一个。", "好,换了。"]
    await sess.close()


async def test_a_picture_is_only_sent_when_it_asks_to_look(parts):
    parts.replies = ["二。", "[看]", "一个红色的圆。"]
    sess, _ = await _open()
    assert sess.supports_video_uplink() and await sess.send_video_frame(b"jpeg", "image/jpeg")
    await sess.send_text("一加一等于几")
    await _until(sess, T.RESPONSE_DONE)
    await sess.send_text("屏幕上是什么")
    said = "".join(e.text for e in await _until(sess, T.RESPONSE_DONE) if e.type is T.ASSISTANT_TEXT_DELTA)
    assert said == "一个红色的圆。"
    pictures = ["image_url" in str(m) for m in parts.asked]
    assert pictures == [False, False, True]
    await sess.close()


async def test_a_report_is_told_not_acknowledged(parts):
    parts.replies = ["北京明天晴。"]
    sess, _ = await _open()
    await sess.send_note("【回报】北京明天晴")
    await _until(sess, T.RESPONSE_DONE)
    last = parts.asked[0][-1]["content"]
    assert "【回报】北京明天晴" in last and "说给他听" in last
    await sess.close()


# ── 听写和快答 ────────────────────────────────────────────────────────────


def test_sensevoice_runs_without_torch(monkeypatch, tmp_path):
    import sys

    made = {}

    class Recognizer:
        @classmethod
        def from_sense_voice(cls, **kw):
            made.update(kw)
            return cls()

        def create_stream(self):
            return types.SimpleNamespace(accept_waveform=lambda *_: None, result=types.SimpleNamespace(text=" 你好。 "))

        def decode_stream(self, _s):
            pass

    monkeypatch.setitem(sys.modules, "sherpa_onnx", types.SimpleNamespace(OfflineRecognizer=Recognizer))
    monkeypatch.setitem(sys.modules, "funasr", None)
    from core.asr.sensevoice_asr import SenseVoiceASR

    asr = SenseVoiceASR(model=str(tmp_path))
    assert asr.available() and asr.transcribe(np.zeros(1600, "f4")) == "你好。"
    assert made["model"] == str(tmp_path / "model.int8.onnx") and made["use_itn"]


@pytest.mark.parametrize("local, quick, off", [(True, True, True), (True, False, False), (False, True, False)])
async def test_a_quick_answer_does_not_think_out_loud(local, quick, off, monkeypatch):
    """小模型不关掉「先想一遍」,会把想的过程当成回答念出来,还慢十倍。"""
    from core.llm_adapters import OpenAIAdapter
    from core.llm_types import ProviderConfig

    adapter = OpenAIAdapter(
        ProviderConfig(name="x", base_url="http://127.0.0.1:9", api_key="", models=["m"], default_model="m")
    )
    adapter.local = local
    sent = {}

    async def post(_url, headers, body, **_):
        sent.update(body)
        raise RuntimeError("到此为止")

    monkeypatch.setattr(adapter, "_post_with_retry", post)
    with pytest.raises(RuntimeError):
        await adapter.chat([{"role": "user", "content": "你好"}], "m", quick=quick)
    assert (sent.get("chat_template_kwargs") == {"enable_thinking": False}) is off


@pytest.mark.parametrize("task, first", [("fast_response", "local_openai"), ("reasoning", "openai")])
def test_talking_stays_on_the_model_running_here(task, first):
    """自己起的 llama-server 不在偏好表里:说话的每一句曾经都绕去云端。做事的照旧按原来的顺序。"""
    from core.llm_types import ProviderConfig, TaskType
    from core.multi_llm_router import MultiLLMRouter

    router = MultiLLMRouter.__new__(MultiLLMRouter)
    here = ProviderConfig(name="local_openai", api_key="", base_url="http://x/v1", models=["g"], default_model="g")
    here.source_type = "local"
    cloud = ProviderConfig(name="openai", api_key="k", base_url="https://x", models=["c"], default_model="c")
    router.providers = {"openai": cloud, "local_openai": here}
    router.adapters = {}
    router._bandit_reorder = lambda order, _task: order
    router._order_cloud_by_fit = lambda order, *_: order
    router.select_model_by_complexity = lambda name, *_: router.providers[name].default_model
    assert router.route(TaskType(task)).provider == first
