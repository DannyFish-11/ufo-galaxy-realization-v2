"""手表真的能和中心智能体说上话 —— 在真实的规范入口上,不替换任何一环。

为什么要这道门
==============
手表是分布式系统里的一个"成员"(只响应、不发起),它和中心智能体之间只有几件事:
人说的话交给智能体、智能体的提问送到手表上、手表登记并回应、通话。

此前这几件事每一件都有各自的单元测试,却没有一条测试从手表的真实帧一路走到智能体、
再走回手表。结果是各自都绿,合起来却一条也没通:

  * 手表的认证帧把令牌放在 ``payload.token``,规范入口只读顶层 ``token``;
  * 手表的配对令牌过不了这个入口的认证;
  * ``command`` 帧(语音提问、回答决策、可打扰性……)在规范入口上没有处理器,只被回一个
    "No specific handler registered" 的通用 ack;
  * ``voice_call_*`` 同样只被 ack;
  * 智能体"在手表上问人"靠 ``_discover_target_devices`` 找收件人,它读的是旧管理器的
    本地表,规范入口的设备不在其中 —— 一律退回"在对话里问";而旧的测试恰恰是把这个
    函数替换掉的(``monkeypatch.setattr(pdr, "_discover_target_devices", ...)``)。
  * 回复的 ``correlation_id`` 填的是网关自己生成的 message_id,而手表按它自己发的
    ``cmd_N`` 认领回复 —— 配不上,语音回复从不进会话记录。

本文件只用手表真实发出的帧形状(与 galaxy-wearos 的 ``AIPClient`` 一致:信封里没有
``message_id``,相关 id 在 ``correlation_id``;``command`` 的内层是
``{id, command, payload}``),并且**不替换发现函数**。
"""

from __future__ import annotations

import threading
import time
import uuid
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace

import pytest
from starlette.testclient import TestClient

STATIC_TOKEN = "static-api-token-for-watch-tests-0123456789"
REPO = Path(__file__).resolve().parent.parent


# ---------------------------------------------------------------------------
# 夹具
# ---------------------------------------------------------------------------


@pytest.fixture
def gateway(tmp_path, monkeypatch):
    monkeypatch.setenv("GALAXY_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("GALAXY_API_TOKEN", STATIC_TOKEN)
    monkeypatch.delenv("GALAXY_AUTH_ENABLED", raising=False)
    monkeypatch.setenv("GALAXY_VOICE_CALL", "1")

    from galaxy_gateway.app import app

    @asynccontextmanager
    async def _no_bootstrap(_app):  # 网关启动流程会联网下载模型,与这里要证明的事无关
        yield

    monkeypatch.setattr(app.router, "lifespan_context", _no_bootstrap)
    with TestClient(app) as client:
        yield client


@pytest.fixture
def watch_id():
    return f"wear-{uuid.uuid4().hex[:12]}"


def _recv(ws, timeout=6.0):
    """带超时的接收:没有回应就是缺陷,不能让测试挂死。"""
    box = {}

    def run():
        try:
            box["m"] = ws.receive_json()
        except Exception as exc:  # noqa: BLE001
            box["e"] = repr(exc)

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(timeout)
    if t.is_alive():
        return {"__timeout__": True}
    return box.get("m", {"__error__": box.get("e")})


def _watch_auth_frame(device_id, token):
    # galaxy-wearos AIPClient: AuthMessage 被编进 payload,信封只有 type/device_id/timestamp
    return {
        "type": "auth",
        "device_id": device_id,
        "timestamp": int(time.time() * 1000),
        "payload": {"token": token, "device_id": device_id, "device_type": "wearos"},
    }


def _watch_register_frame(device_id, token=""):
    """与 galaxy-wearos ``WatchMember.registerFrame`` 同形:令牌在顶层,自报 AIP v3,
    不报 capabilities 位图(动作清单走 capability_report)。"""
    return {
        "version": "3.0",
        "type": "device_register",
        "device_id": device_id,
        "timestamp": int(time.time() * 1000),
        "token": token,
        "device_type": "wearos",
        "platform": "wearos",
        "device_name": "OPPO Watch 3",
        "app_version": "2.0.1",
        "payload": {"device_type": "wearos", "platform": "wearos", "device_name": "OPPO Watch 3"},
    }


def _watch_capability_report_frame(device_id, answers_decisions=True):
    """与 ``WatchMember.capabilityReportFrame`` 同形:supported_actions 在顶层,带设备自述;手表声明能回答提问。"""
    from tests.device_self_frames import watch_self

    actions = ["notify", "haptic", "get_status"]
    frame = {
        "version": "3.0",
        "type": "capability_report",
        "device_id": device_id,
        "timestamp": int(time.time() * 1000),
        "platform": "wearos",
        "supported_actions": actions,
        "self_description": watch_self(actions, answers_decisions=answers_decisions),
    }
    if answers_decisions:
        frame["answers_decisions"] = True
    return frame


def _watch_command_frame(device_id, command, inner, corr, n=1):
    # sendCommand: payload = {id, command, payload?};信封没有 message_id,相关 id 在 correlation_id
    return {
        "type": "command",
        "device_id": device_id,
        "correlation_id": corr,
        "timestamp": int(time.time() * 1000),
        "payload": {"id": n, "command": command, "payload": inner},
    }


def _connect(client, device_id):
    return client.websocket_connect(f"/ws/device/{device_id}", headers={"X-Device-ID": device_id})


def _register(ws, device_id, token=STATIC_TOKEN):
    ws.send_json(_watch_register_frame(device_id, token))
    # 进程里第一次登记要把登记链路上的模块全 import 一遍(CI 上没有 .pyc 缓存),冷启动能过 6 秒;
    # 这里的期限只为不挂死,给足。
    ack = _recv(ws, timeout=30.0)
    assert ack.get("type") == "device_register_ack" and ack.get("success") is True, ack
    return ack


def _report(ws, frame):
    """报能力,读掉它的 ack(后面的测试按顺序读帧)。"""
    ws.send_json(frame)
    ack = _recv(ws, timeout=10.0)
    assert ack.get("type") == "capability_report_ack", ack
    return ack


def _join_as_member(ws, device_id):
    """和手表一样:登记,再报能力(其中声明能回答提问)。"""
    _register(ws, device_id)
    _report(ws, _watch_capability_report_frame(device_id))


# ---------------------------------------------------------------------------
# 一、认证:手表的帧形状 + 它在配对时拿到的令牌
# ---------------------------------------------------------------------------


def test_the_watch_authenticates_with_the_token_in_its_payload(gateway, watch_id):
    with _connect(gateway, watch_id) as ws:
        ws.send_json(_watch_auth_frame(watch_id, STATIC_TOKEN))
        r = _recv(ws)
    assert r.get("type") == "auth_ok", r
    assert r.get("auth_enforced") is True


def test_the_watch_authenticates_with_the_token_it_got_when_it_paired(gateway, watch_id):
    from core.capability_token import issue_token

    paired = issue_token(watch_id, ["device:status"], ttl_s=3600)
    with _connect(gateway, watch_id) as ws:
        ws.send_json(_watch_auth_frame(watch_id, paired))
        r = _recv(ws)
    assert r.get("type") == "auth_ok", r


def test_a_paired_token_issued_to_another_device_is_refused(gateway, watch_id):
    """令牌绑设备:泄露的令牌换个 device_id 不能冒充。"""
    from core.capability_token import issue_token

    someone_elses = issue_token("some-other-device", ["device:status"], ttl_s=3600)
    with _connect(gateway, watch_id) as ws:
        ws.send_json(_watch_auth_frame(watch_id, someone_elses))
        r = _recv(ws)
    assert r.get("type") == "auth_failed", r
    assert r.get("reason") == "invalid_token"


@pytest.mark.parametrize(
    "token,reason",
    [("", "missing_token"), ("not-a-real-token", "invalid_token")],
)
def test_no_token_or_a_wrong_token_is_still_refused(gateway, watch_id, token, reason):
    with _connect(gateway, watch_id) as ws:
        ws.send_json(_watch_auth_frame(watch_id, token))
        r = _recv(ws)
    assert r.get("type") == "auth_failed", r
    assert r.get("reason") == reason


# ---------------------------------------------------------------------------
# 二、智能体找得到手表(不替换发现函数)
# ---------------------------------------------------------------------------


def _eventually(predicate, timeout=4.0, step=0.05):
    """等一个条件成立。注册 ack 发出和「连接登记进 UCM」不在同一个瞬间，冷启动的机器上差得出来；
    断言「立刻」成立会把一次慢机器上的调度抖动当成缺陷。"""
    deadline = time.monotonic() + timeout
    while True:
        value = predicate()
        if value or time.monotonic() >= deadline:
            return value
        time.sleep(step)


def test_the_agent_finds_a_registered_watch_when_it_looks_for_someone_to_ask(gateway, watch_id):
    from core.interaction.pending_decision_registry import _discover_target_devices

    async def look():
        return await _discover_target_devices()

    with _connect(gateway, watch_id) as ws:
        _join_as_member(ws, watch_id)
        assert _eventually(lambda: watch_id in gateway.portal.call(look))


def test_a_watch_that_left_is_no_longer_asked(gateway, watch_id):
    from core.interaction.pending_decision_registry import _discover_target_devices

    async def look():
        return await _discover_target_devices()

    with _connect(gateway, watch_id) as ws:
        _join_as_member(ws, watch_id)
        # 先证明在线时找得到，下面的"找不到"才有意义
        assert _eventually(lambda: watch_id in gateway.portal.call(look))
    assert _eventually(lambda: watch_id not in gateway.portal.call(look))


# ---------------------------------------------------------------------------
# 三、智能体在手表上问人,人在手表上答 —— 一整圈
# ---------------------------------------------------------------------------


def test_the_agent_asks_on_the_watch_and_the_answer_comes_back(gateway, watch_id):
    from core.interaction.pending_decision_registry import _discover_target_devices, request_human_decision

    async def look():
        return await _discover_target_devices()

    with _connect(gateway, watch_id) as ws:
        _join_as_member(ws, watch_id)
        # 注册 ack 和「登记进 UCM」不在同一瞬间；等到找得到手表再问，否则慢机器上会退回「在对话里问」
        assert _eventually(lambda: watch_id in gateway.portal.call(look))

        async def ask():
            return await request_human_decision(
                title="要接入这台灯吗",
                summary="客厅的灯",
                options=[{"id": "approve", "label": "接入"}, {"id": "deny", "label": "不接"}],
                timeout_s=8.0,
            )

        pending = gateway.portal.start_task_soon(ask)

        asked = _recv(ws)
        assert asked.get("type") == "decision_request", asked
        decision_id = asked["payload"]["decision_id"]

        ws.send_json(
            _watch_command_frame(
                watch_id,
                "human_input",
                {"decision_id": decision_id, "selected_option": "approve", "device": "wear_os"},
                "cmd_9",
                9,
            )
        )
        reply = _recv(ws)
        assert reply.get("type") == "command_result", reply

        outcome = pending.result(timeout=10)
    assert outcome.status.value == "resolved"
    assert outcome.selected_option == "approve"
    assert outcome.source == watch_id, "谁答的 = 这条连接认证过的设备号(撤回时据此不给答了的那台发撤回)"


def test_a_device_that_was_not_asked_cannot_answer(gateway, watch_id):
    """问题只发给了 A;B 拿着决策号回「批准」不算 —— 照实拒绝,也不当成一句话交给智能体。A 答了才算。"""
    from core.interaction.pending_decision_registry import get_pending_decision_registry, request_human_decision

    other = f"wear-{uuid.uuid4().hex[:12]}"
    with _connect(gateway, watch_id) as ws_a, _connect(gateway, other) as ws_b:
        _register(ws_a, watch_id)
        _register(ws_b, other)

        async def ask():
            return await request_human_decision(
                title="删掉 /a.txt 吗",
                options=[{"id": "approve", "label": "批准"}, {"id": "deny", "label": "不要"}],
                timeout_s=8.0,
                devices=[watch_id],
            )

        pending = gateway.portal.start_task_soon(ask)
        asked = _recv(ws_a)
        assert asked.get("type") == "decision_request", asked
        decision_id = asked["payload"]["decision_id"]

        inner = {"decision_id": decision_id, "selected_option": "approve", "device": "wear_os"}
        ws_b.send_json(_watch_command_frame(other, "human_input", inner, "cmd_7", 7))
        refused = _recv(ws_b)
        assert refused.get("type") == "command_result", refused
        body = refused.get("payload") or refused.get("data") or {}
        assert body.get("success") is False and "没有问这台设备" in str(body.get("error")), refused
        assert get_pending_decision_registry().get(decision_id) is not None, "没问它的回答不能把决定收掉"

        ws_a.send_json(_watch_command_frame(watch_id, "human_input", inner, "cmd_8", 8))
        assert _recv(ws_a).get("type") == "command_result"
        outcome = pending.result(timeout=10)
    assert outcome.status.value == "resolved" and outcome.source == watch_id


# ---------------------------------------------------------------------------
# 四、上行:人说的话到智能体,回复能被手表认领
# ---------------------------------------------------------------------------


@pytest.fixture
def agent(monkeypatch):
    """替换的只有"智能体的大脑"(要联网调模型);入口、分流、回包都是真的。"""
    calls = []

    class _Runtime:
        async def handle_request(self, **kwargs):
            calls.append(kwargs)
            return {"success": True, "response": "好的,已经记下了", "runtime_session_id": "rs-1"}

    import core.desktop_presence_runtime as dpr

    monkeypatch.setattr(dpr, "get_desktop_presence_runtime", lambda: _Runtime())
    return SimpleNamespace(calls=calls)


def test_what_the_wearer_says_reaches_the_agent_and_the_reply_pairs_with_the_question(gateway, watch_id, agent):
    with _connect(gateway, watch_id) as ws:
        _register(ws, watch_id)
        ws.send_json(
            _watch_command_frame(
                watch_id, "voice_query", {"text": "帮我记一下明天开会", "source": "wear_os"}, "cmd_7", 7
            )
        )
        r = _recv(ws)

    assert r.get("type") == "command_result", r
    # 手表按自己发的 correlation_id 认领回复(ConversationRecorder.recordCommandResult)
    assert r.get("correlation_id") == "cmd_7", r
    assert r["data"]["text"] == "好的,已经记下了"
    assert r["success"] is True

    assert len(agent.calls) == 1
    call = agent.calls[0]
    assert call["message"] == "帮我记一下明天开会"
    assert call["source"] == "device_voice"
    assert call["device_id"] == watch_id


@pytest.mark.parametrize("why, says", [("asked_to_stop", "停下了"), ("start_over", "重新做")])
def test_a_job_that_was_stopped_ends_with_words_on_the_wrist(gateway, watch_id, monkeypatch, why, says):
    """原先是一条空的失败,手表上什么都看不到。"""
    import core.desktop_presence_runtime as dpr

    class _Stopped:
        async def handle_request(self, **_):
            return {"success": False, "response": "", "stopped": True, "stop_reason": why}

    monkeypatch.setattr(dpr, "get_desktop_presence_runtime", lambda: _Stopped())
    with _connect(gateway, watch_id) as ws:
        _register(ws, watch_id)
        ws.send_json(_watch_command_frame(watch_id, "voice_query", {"text": "大活"}, "cmd_6", 6))
        r = _recv(ws)
    assert r["success"] is True and says in r["data"]["text"], r


def test_the_wearers_words_do_not_enter_the_desktop_tri_state(gateway, watch_id, agent):
    from core.presence_line import decide_presence_line

    with _connect(gateway, watch_id) as ws:
        _register(ws, watch_id)
        ws.send_json(_watch_command_frame(watch_id, "voice_query", {"text": "你好"}, "cmd_1", 1))
        _recv(ws)
    assert decide_presence_line(agent.calls[0]["source"], watch_id).host_bound is False


def test_an_empty_transcript_is_answered_as_a_failure_not_dropped(gateway, watch_id, agent):
    with _connect(gateway, watch_id) as ws:
        _register(ws, watch_id)
        ws.send_json(_watch_command_frame(watch_id, "voice_query", {"text": "  "}, "cmd_2", 2))
        r = _recv(ws)
    assert r.get("type") == "command_result", r
    assert r["success"] is False
    assert agent.calls == []


def test_the_watch_can_ask_which_devices_exist(gateway, watch_id):
    with _connect(gateway, watch_id) as ws:
        _register(ws, watch_id)
        ws.send_json(_watch_command_frame(watch_id, "query_devices", {}, "cmd_3", 3))
        r = _recv(ws)
    assert r.get("type") == "command_result", r
    assert r.get("correlation_id") == "cmd_3"
    # 手表读 ``data``。名单以前只放在 ``payload`` 里,它的设备页就一直是「没有回应」。
    assert r["success"] is True and watch_id in [d["device_id"] for d in r["data"]["devices"]], r


@pytest.mark.parametrize(
    "state,heard,expected",
    [
        ("ready", "明早几点出门", {"success": True, "text": "明早几点出门"}),
        ("ready", None, {"success": False, "error": "没听清"}),
        ("warming", "用不到", {"success": False, "error": "电脑的听写还没准备好,过几分钟再试"}),
        ("failed", "用不到", {"success": False, "error": "电脑的听写没起来,先打字"}),
    ],
)
def test_a_watch_without_its_own_dictation_gets_its_recording_as_text(
    gateway, watch_id, agent, monkeypatch, state, heard, expected
):
    """只转成文字还给手表,不当成一句话交给智能体 —— 手表自己决定这句话用来提问还是回答决定。"""
    from core import modality_bridge

    got = []
    monkeypatch.setattr(modality_bridge, "asr_state", lambda: state)
    monkeypatch.setattr(modality_bridge, "can_listen_now", lambda: state == "ready")
    monkeypatch.setattr(modality_bridge, "transcribe_b64", lambda b, mime="": got.append((b, mime)) or heard)
    with _connect(gateway, watch_id) as ws:
        _register(ws, watch_id)
        ws.send_json(_watch_command_frame(watch_id, "transcribe", {"audio_b64": "AAAA", "mime": "audio/mp4"}, "asr_1"))
        r = _recv(ws)
    assert r["type"] == "command_result" and r["correlation_id"] == "asr_1", r
    assert expected.items() <= r["data"].items(), r
    assert got == ([("AAAA", "audio/mp4")] if state == "ready" else [])
    assert agent.calls == []


def test_interruptibility_reports_reach_the_agents_attention(gateway, watch_id):
    from core.interruptibility_registry import get_interruptibility_registry

    report = {
        "score": 0.82,
        "band": "free",
        "reasons": ["wrist_raised"],
        "confidence": 0.7,
        "device": "wear_os",
        "timestamp": int(time.time() * 1000),
    }
    with _connect(gateway, watch_id) as ws:
        _register(ws, watch_id)
        ws.send_json(_watch_command_frame(watch_id, "interruptibility", report, "cmd_4", 4))
        r = _recv(ws)
    assert r.get("type") == "command_result", r
    assert r["data"].get("success") is True, r
    assert watch_id in str(get_interruptibility_registry().snapshot_all())


def test_a_command_that_fails_inside_is_answered_not_swallowed(gateway, watch_id, monkeypatch):
    """网关内部出错时手表要收到失败的 command_result,而不是永远等不到回包。"""
    import core.desktop_presence_runtime as dpr

    class _Boom:
        async def handle_request(self, **_):
            raise RuntimeError("model backend down")

    monkeypatch.setattr(dpr, "get_desktop_presence_runtime", lambda: _Boom())
    with _connect(gateway, watch_id) as ws:
        _register(ws, watch_id)
        ws.send_json(_watch_command_frame(watch_id, "voice_query", {"text": "你好"}, "cmd_5", 5))
        r = _recv(ws)
    assert r.get("type") == "command_result", r
    assert r["success"] is False
    assert r.get("correlation_id") == "cmd_5"


def test_the_watch_can_read_the_same_conversation_as_the_computer(gateway, watch_id):
    """电脑上说过的话,手表的会话页也翻得到;每句的 id 不变,手表靠它去重。工具、系统消息不给人看。"""
    from core.conversation_mainline import mainline_session_id
    from core.session_manager import get_session_manager

    async def talk():
        sid, sm = mainline_session_id(create=True), get_session_manager()
        await sm.add_message(sid, "system", "内部提示")
        await sm.add_message(sid, "user", "把周报改成表格")
        await sm.add_message(sid, "assistant", "好" * 3000)

    gateway.portal.call(talk)
    with _connect(gateway, watch_id) as ws:
        _register(ws, watch_id)
        rounds = []
        for n in (7, 8):
            ws.send_json(_watch_command_frame(watch_id, "conversation_recent", {}, f"recent_{n}", n))
            r = _recv(ws)
            assert r.get("correlation_id") == f"recent_{n}", r
            rounds.append(r["data"]["lines"][-2:])
    asked, answered = rounds[0]
    assert (asked["role"], asked["text"]) == ("user", "把周报改成表格")
    assert answered["role"] == "assistant" and len(answered["text"]) == 2000 and answered["text"].endswith("…")
    assert asked["ts_ms"] > 1_600_000_000_000
    assert rounds[0] == rounds[1]


def test_every_answer_says_which_question_it_answers(gateway, watch_id, monkeypatch):
    """后台先做完的那件会插在别的提问后面:断过线的手表凭 ``in_reply_to`` 认回答,不凭谁挨着谁。"""
    import core.desktop_presence_runtime as dpr
    from core.session_memory_facade import record_session_turn

    asked: list = []

    class _Runtime:
        async def handle_request(self, *, message, session_id, **_):
            import asyncio

            asked.append(message)
            if message == "写周报":  # 慢的那件:等后一句问完了才答
                while len(asked) < 2:
                    await asyncio.sleep(0.01)
            for role, text in (("user", message), ("assistant", f"{message}:好了")):
                await record_session_turn(
                    conversation_session_id=session_id, role=role, content=text, device_id=watch_id
                )
            return {"success": True, "response": f"{message}:好了"}

    monkeypatch.setattr(dpr, "get_desktop_presence_runtime", lambda: _Runtime())
    with _connect(gateway, watch_id) as ws:
        _register(ws, watch_id)
        ws.send_json(_watch_command_frame(watch_id, "voice_query", {"text": "写周报"}, "say_a", 1))
        ws.send_json(_watch_command_frame(watch_id, "voice_query", {"text": "订会议室"}, "say_b", 2))
        assert {_recv(ws)["correlation_id"], _recv(ws)["correlation_id"]} == {"say_a", "say_b"}
        ws.send_json(_watch_command_frame(watch_id, "conversation_recent", {}, "recent_1", 3))
        lines = _recv(ws)["data"]["lines"]
    answers = {line["in_reply_to"]: line["text"] for line in lines if line["in_reply_to"]}
    assert answers == {"say_a": "写周报:好了", "say_b": "订会议室:好了"}
    assert all(line["role"] == "assistant" for line in lines if line["in_reply_to"])


def test_a_stranger_cannot_read_the_conversation(gateway, watch_id):
    with _connect(gateway, watch_id) as ws:
        ws.send_json(_watch_command_frame(watch_id, "conversation_recent", {}, "recent_9", 9))
        r = _recv(ws)
    assert r["data"].get("error") == "unauthenticated"
    assert "lines" not in r["data"]


# ---------------------------------------------------------------------------
# 五、通话:信令到达通话路由,不是通用 ack
# ---------------------------------------------------------------------------


def test_call_signalling_reaches_the_call_route(gateway, watch_id, monkeypatch):
    monkeypatch.setenv("GALAXY_VOICE_CALL", "0")  # 确定性:运维关闭时路由会说清原因
    with _connect(gateway, watch_id) as ws:
        _register(ws, watch_id)
        ws.send_json(
            {
                "type": "voice_call_start",
                "device_id": watch_id,
                "timestamp": int(time.time() * 1000),
                "payload": {"sdp": "v=0\r\n", "sdp_type": "offer", "sample_rate": 48000, "locale": "zh-CN"},
            }
        )
        r = _recv(ws)
    assert r.get("type") == "voice_call_end", r
    assert "GALAXY_VOICE_CALL=0" in str(r.get("reason"))


def test_the_call_route_goes_away_with_the_connection(gateway, watch_id, monkeypatch):
    from galaxy_gateway import voice_call_route as vcr

    monkeypatch.setenv("GALAXY_VOICE_CALL", "0")
    with _connect(gateway, watch_id) as ws:
        _register(ws, watch_id)
        ws.send_json(
            {
                "type": "voice_call_start",
                "device_id": watch_id,
                "timestamp": int(time.time() * 1000),
                "payload": {"sdp": "v=0\r\n", "sdp_type": "offer"},
            }
        )
        _recv(ws)
        assert [k for k, r in vcr._ROUTES.items() if r.device_id == watch_id]  # 通话是连接级资源，此刻存在
    time.sleep(0.5)
    assert not [k for k, r in vcr._ROUTES.items() if r.device_id == watch_id]  # 连接没了，它也要收掉


# ---------------------------------------------------------------------------
# 六、没认证过的连接不能借道进智能体
# ---------------------------------------------------------------------------


def test_an_unauthenticated_connection_cannot_talk_to_the_agent(gateway, watch_id, agent):
    with _connect(gateway, watch_id) as ws:  # 既没发 auth 帧，也没登记
        ws.send_json(_watch_command_frame(watch_id, "voice_query", {"text": "替我批准"}, "cmd_6", 6))
        r = _recv(ws)
    assert r.get("type") == "command_result", r
    assert r["success"] is False
    assert r["data"].get("error") == "unauthenticated"
    assert agent.calls == []


def test_an_unauthenticated_connection_cannot_answer_a_decision(gateway, watch_id):
    from core.interaction.pending_decision_registry import get_pending_decision_registry

    async def open_a_decision():  # 在网关自己的事件循环里登记，future 才和回答处在同一个循环
        return get_pending_decision_registry().register(
            options=["approve"], default_option=None, on_timeout=None, urgency="normal", timeout_s=5, devices=[]
        )

    record = gateway.portal.call(open_a_decision)
    intruder = "intruder-" + watch_id
    with _connect(gateway, intruder) as ws:  # 没认证、没登记
        ws.send_json(
            _watch_command_frame(
                intruder, "human_input", {"decision_id": record.decision_id, "selected_option": "approve"}, "cmd_8", 8
            )
        )
        r = _recv(ws)
    assert r.get("type") == "command_result", r
    assert r["success"] is False
    assert r["data"].get("error") == "unauthenticated"

    async def still_open():
        return not record.future.done()

    assert gateway.portal.call(still_open)  # 没认证的连接回答不了，这条决策还悬着


def test_a_second_connection_cannot_borrow_the_first_ones_authentication(gateway, watch_id, agent):
    """认证按连接对象判：另开一条连接自报同一个 device_id，借不到别人的认证结果。"""
    with _connect(gateway, watch_id) as honest:
        honest.send_json(_watch_auth_frame(watch_id, STATIC_TOKEN))
        assert _recv(honest).get("type") == "auth_ok"
        with _connect(gateway, watch_id) as impostor:
            impostor.send_json(_watch_command_frame(watch_id, "voice_query", {"text": "冒充"}, "cmd_66", 66))
            r = _recv(impostor)
    assert r["success"] is False
    assert agent.calls == []


# ---------------------------------------------------------------------------
# 七、三态是电脑上的东西：手表不上报，网关也不往手表推
# ---------------------------------------------------------------------------


def test_a_phase_report_from_an_old_watch_is_ignored_not_routed_as_a_device_command(gateway, watch_id):
    with _connect(gateway, watch_id) as ws:
        _register(ws, watch_id)
        ws.send_json(
            _watch_command_frame(watch_id, "phase_report", {"phase": "manifest", "device": "wear_os"}, "cmd_11", 11)
        )
        r = _recv(ws)
    assert r.get("type") == "command_result", r
    assert r.get("correlation_id") == "cmd_11"
    assert r["data"].get("ignored") == "phase_report is retired"


def test_the_gateway_has_no_path_that_pushes_the_tri_state_to_a_watch():
    import importlib.util

    from core import cross_device_sync

    assert not hasattr(cross_device_sync, "_push_phase_to_wearos_devices")
    assert importlib.util.find_spec("galaxy_gateway.android.handlers.wearos_sync") is None


def _look_for_someone_to_ask(gateway):
    from core.interaction.pending_decision_registry import _discover_target_devices

    async def look():
        return await _discover_target_devices()

    return gateway.portal.call(look)


@pytest.mark.parametrize("dtype", ["wearos", "tv", "linux_desktop", "smart_glasses"])
def test_a_device_is_asked_because_it_says_it_can_answer_not_because_of_its_type(gateway, watch_id, dtype):
    """能不能问人看设备自己声明的 ``answers_decisions``,不看类型名:此前只认手表、手机的类型名单。"""
    with _connect(gateway, watch_id) as ws:
        frame = _watch_register_frame(watch_id, STATIC_TOKEN)
        frame["device_type"] = frame["payload"]["device_type"] = dtype
        ws.send_json(frame)
        assert _recv(ws, timeout=30.0).get("type") == "device_register_ack"
        _report(ws, _watch_capability_report_frame(watch_id, answers_decisions=False))
        assert _eventually(lambda: _online(watch_id))
        assert watch_id not in _look_for_someone_to_ask(gateway), "没声明能回答提问,什么类型都不问"
        _report(ws, _watch_capability_report_frame(watch_id))
        assert _eventually(lambda: watch_id in _look_for_someone_to_ask(gateway)), "声明了就问,什么类型都一样"
        _report(ws, _watch_capability_report_frame(watch_id, answers_decisions=False))
        assert _eventually(lambda: watch_id not in _look_for_someone_to_ask(gateway)), "不再声明就不再问"


@pytest.mark.parametrize("what", ["answers_decisions", "shows_request_progress"])
def test_each_declaration_is_recorded_and_taken_back_through_the_real_gateway(gateway, watch_id, what):
    """设备在能力上报里声明的每一项都记下来、不再声明就撤掉;中心按它找设备,不看类型。"""
    from core.device_declarations import declares, online_devices

    async def look():
        return [did for did in await online_devices() if declares(did, what)]

    with _connect(gateway, watch_id) as ws:
        _register(ws, watch_id)
        frame = _watch_capability_report_frame(watch_id, answers_decisions=False)
        declared = {**frame, "self_description": {**frame["self_description"]}}
        declared["self_description"]["declares"] = {**frame["self_description"]["declares"]}
        declared["self_description"]["declares"][what] = True
        _report(ws, declared)
        assert _eventually(lambda: watch_id in gateway.portal.call(look)), what
        _report(ws, frame)
        assert _eventually(lambda: watch_id not in gateway.portal.call(look)), what


def test_the_card_tells_the_agent_whether_a_question_can_be_put_to_the_person_there(gateway, watch_id):
    from core.device_onboarding.agent_tools import _list

    with _connect(gateway, watch_id) as ws:
        _join_as_member(ws, watch_id)
        assert _eventually(lambda: _online(watch_id))
        card = next(c for c in _list({})["members"] if c["device_id"] == watch_id)
    assert card["answers_decisions"] is True and "shows_messages" not in card
    notify = next(a for a in card["actions"] if a["name"] == "notify")
    assert notify["effect"] == "notify", "智能体主动说的话走手表自己的 notify 动作"


# ---------------------------------------------------------------------------
# 六、智能体用手表做事,以及「人在手表上说一句 → 智能体要做的事先问手表上的人」
# ---------------------------------------------------------------------------


def _watch_command_result_frame(watch_id, command_id, success, data, error=None):
    """手表对智能体下发动作的回话 —— 与 galaxy-wearos ``WatchMember.commandResultFrame`` 同形:
    ``command_id`` 在顶层(网关按它唤醒等待中的调用),结果在 ``payload``。"""
    payload = {"success": success, **data}
    if not success:
        payload["error"] = error or "unknown error"
    return {
        # 必须自报 AIP v3:缺 version 的帧被当成 AIP/1.0,而 1.0 里的 command_result 是
        # 「任务结果」(task_result),会被跨仓 schema 闸门以 missing_schema_version_metadata 拒收 ——
        # 手表的回话到不了 UCM,智能体的每一次 devices__invoke 都只能等到超时。
        "version": "3.0",
        "type": "command_result",
        "device_id": watch_id,
        "command_id": command_id,
        "correlation_id": command_id,
        "timestamp": int(time.time() * 1000),
        "success": success,
        "payload": payload,
    }


def test_the_agent_makes_the_watch_do_something_and_hears_back(gateway, watch_id):
    """``devices__invoke`` 的下半段:规范派发 → UCM → 手表收到 ``command`` → 手表回 ``command_result`` → 智能体拿到。"""
    from core.capabilities.canonical_dispatcher import get_canonical_dispatcher

    with _connect(gateway, watch_id) as ws:
        _register(ws, watch_id)
        assert _eventually(lambda: _online(watch_id))

        async def invoke():
            return await get_canonical_dispatcher().dispatch(
                f"device__{watch_id}__notify", {"text": "水开了", "title": "厨房"}, session_id="s-1"
            )

        pending = gateway.portal.start_task_soon(invoke)
        frame = _recv(ws)
        assert frame.get("type") == "command", frame
        assert frame.get("command") == "notify" and frame.get("params") == {"text": "水开了", "title": "厨房"}, frame
        assert frame.get("command_id"), "没有 command_id,手表无法回话,智能体只会等到超时"

        ws.send_json(_watch_command_result_frame(watch_id, frame["command_id"], True, {"shown": True}))
        result = pending.result(timeout=10)

    assert result.success is True, result
    assert result.result.get("shown") is True


def test_a_failure_the_watch_reports_reaches_the_agent_with_its_reason(gateway, watch_id):
    """手表说「做不了」(比如通知权限被拒)时,智能体要拿到失败和原因,而不是「已送达」。"""
    from core.capabilities.canonical_dispatcher import get_canonical_dispatcher

    with _connect(gateway, watch_id) as ws:
        _register(ws, watch_id)
        assert _eventually(lambda: _online(watch_id))

        async def invoke():
            return await get_canonical_dispatcher().dispatch(
                f"device__{watch_id}__notify", {"text": "x"}, session_id="s-2"
            )

        pending = gateway.portal.start_task_soon(invoke)
        frame = _recv(ws)
        ws.send_json(
            _watch_command_result_frame(watch_id, frame["command_id"], False, {}, error="通知权限被拒,通知不会被看到")
        )
        result = pending.result(timeout=10)

    assert result.success is False
    assert "通知权限被拒" in str(result.error)


def _online(device_id):
    """连接权威(UCM)认不认这台设备在线 —— 智能体的 devices__invoke 看的是它。"""
    from core.unified.connection_manager import get_unified_connection_manager

    return get_unified_connection_manager().is_device_connected(device_id)


@pytest.fixture
def local_mode(monkeypatch):
    for k in ("GALAXY_SYSTEM_MODE", "GALAXY_CROSS_DEVICE_ENABLED"):
        monkeypatch.delenv(k, raising=False)


def test_in_local_mode_the_agent_still_makes_the_watch_do_something(gateway, watch_id, local_mode):
    """电脑在本地模式(这台电脑自己没加入设备网络)—— 手表靠配对自己加入了,智能体照样协调它。

    「跨设备」说的是**这台设备**加入,从来不是给智能体上锁:此前本地模式下 ``devices__invoke``
    一律回 ``cross_device_disabled``,配上了的手表智能体却用不了。走的是智能体真正调的工具入口。"""
    from core.device_onboarding.agent_tools import dispatch_devices_tool

    with _connect(gateway, watch_id) as ws:
        _register(ws, watch_id)
        assert _eventually(lambda: _online(watch_id))
        # 真手表登记完就报能力(带设备自述):通知是「打扰人」,引导档下直接做
        ws.send_json(_watch_capability_report_frame(watch_id))
        assert _recv(ws, timeout=10.0).get("type") == "capability_report_ack"

        async def invoke():
            return await dispatch_devices_tool(
                "invoke",
                {"device_id": watch_id, "action": "notify", "params": {"text": "水开了"}},
                session_id="s-local",
            )

        pending = gateway.portal.start_task_soon(invoke)
        frame = _recv(ws)
        assert frame.get("type") == "command" and frame.get("command") == "notify", frame
        ws.send_json(_watch_command_result_frame(watch_id, frame["command_id"], True, {"shown": True}))
        out = pending.result(timeout=10)

    assert out.get("success") is True, out
    assert out.get("error") != "cross_device_disabled"


def test_nothing_asks_the_wearer_to_turn_on_the_computers_cross_device():
    """以前本地模式下有个 ``devices__request_cross_device``,在手表上问人要不要打开电脑的「跨设备」——
    因为智能体被那个开关锁着。锁拆了,这个工具也没了:电脑进不进网络是电脑自己的事,不是智能体用设备的前提。"""
    from core.device_onboarding.agent_tools import DEVICES_BUILTIN_TOOLS

    names = {t["function"]["name"] for t in DEVICES_BUILTIN_TOOLS}
    assert "devices__request_cross_device" not in names
    assert not (REPO / "core" / "device_onboarding" / "mode_request.py").exists()


def test_the_watch_tells_the_agent_what_it_can_do_and_is_not_turned_away(gateway, watch_id):
    """登记之后的 capability_report 不能被协议闸门拒收 —— 拒收的话智能体不知道这块表能做什么。"""
    with _connect(gateway, watch_id) as ws:
        _register(ws, watch_id)
        ws.send_json(_watch_capability_report_frame(watch_id))
        reply = _recv(ws, timeout=3.0)
        # 成功时网关可以回 ack 也可以不回;唯独不能是 error
        assert reply.get("type") != "error", reply


# ---------------------------------------------------------------------------
# 五、手表自己发起的事,在手表上批(第 13 轮真跑)
# ---------------------------------------------------------------------------
#
# 规范入口一帧一帧地读、每帧等处理完。手表说一句话就是智能体的一整轮,遇到危险动作要在手表上问 ——
# 可回答走的是同一条连接,读循环正等着这一轮,读不到:真跑里点了「批准」,15 秒后照样按超时不执行。


@pytest.fixture
def agent_that_asks(monkeypatch):
    """智能体处理手表说的话时要做一件危险的事 → 在发起的那块手表上问(与 approval_gate._ask_devices 同一个调用)。"""
    outcomes = []

    class _Runtime:
        async def handle_request(self, **kwargs):
            from core.interaction.high_risk_confirmation import confirm_high_risk_tool

            device = kwargs["device_id"]
            result = await confirm_high_risk_tool(
                tool_name="删一个文件",
                risk_level="high",
                session_id="s",
                device_id=device,
                timeout_s=8.0,
                devices=[device],
            )
            outcomes.append(result)
            text = "删好了" if result.approved else f"没有删:{result.reason}"
            return {"success": True, "response": text, "runtime_session_id": "rs-ask"}

    import core.desktop_presence_runtime as dpr

    monkeypatch.setattr(dpr, "get_desktop_presence_runtime", lambda: _Runtime())
    return outcomes


@pytest.mark.parametrize("answer, approved", [("approve", True), ("deny", False)])
def test_the_wearer_answers_on_the_watch_while_their_own_request_waits(
    gateway, watch_id, agent_that_asks, answer, approved
):
    t0 = time.time()
    with _connect(gateway, watch_id) as ws:
        _register(ws, watch_id)
        ws.send_json(
            _watch_command_frame(watch_id, "voice_query", {"text": "删一下那个文件", "source": "wear_os"}, "cmd_1", 1)
        )
        asked = _recv(ws, timeout=10.0)
        assert asked.get("type") == "decision_request", asked
        decision_id = asked["payload"]["decision_id"]
        ws.send_json(
            _watch_command_frame(
                watch_id,
                "human_input",
                {"decision_id": decision_id, "selected_option": answer, "device": "wear_os"},
                "cmd_2",
                2,
            )
        )
        got = {}
        for _ in range(6):
            m = _recv(ws, timeout=10.0)
            if m.get("correlation_id") in ("cmd_1", "cmd_2"):
                got[m["correlation_id"]] = m
            if len(got) == 2:
                break
    assert set(got) == {"cmd_1", "cmd_2"}, got
    assert agent_that_asks and agent_that_asks[0].approved is approved, "手表上的回答要被这一轮等到"
    assert ("删好了" in got["cmd_1"]["data"]["text"]) is approved
    assert time.time() - t0 < 8.0, "不是等到超时才收的"


def test_only_agent_turns_leave_the_read_loop():
    from galaxy_gateway.device_turns import runs_an_agent_turn

    def frame(command, inner=None):
        return {"type": "command", "payload": {"id": 1, "command": command, "payload": inner or {}}}

    assert runs_an_agent_turn(frame("voice_query", {"text": "x"}))
    assert runs_an_agent_turn(frame("human_input", {"voice_input": "我想..."})), "主动开口交给智能体"
    assert runs_an_agent_turn(frame("human_input", {"decision_id": "早就过期的"})), "答的不是正在等的,交给智能体"
    for keep_in_order in (frame("query_devices"), frame("voice_call_offer"), frame("interruptibility")):
        assert not runs_an_agent_turn(keep_in_order)
    for other in ({"type": "device_register"}, {"type": "heartbeat"}, {"type": "auth"}, {"type": "capability_report"}):
        assert not runs_an_agent_turn(other)


def test_an_answer_to_a_question_being_waited_on_is_handled_at_once():
    import asyncio

    from core.interaction.pending_decision_registry import get_pending_decision_registry, request_human_decision
    from galaxy_gateway.device_turns import runs_an_agent_turn

    async def go():
        sent = []

        async def emit(did, msg):
            sent.append(msg)

        task = asyncio.ensure_future(
            request_human_decision(title="t", summary="s", options=[], timeout_s=5.0, devices=["d"], emit=emit)
        )
        for _ in range(50):
            await asyncio.sleep(0.01)
            if sent:
                break
        did = sent[0]["payload"]["decision_id"]
        inline = not runs_an_agent_turn(
            {"type": "command", "payload": {"command": "human_input", "payload": {"decision_id": did}}}
        )
        get_pending_decision_registry().resolve(did, selected_option="approve", source="wear")
        await task
        return inline

    assert asyncio.run(go()) is True
