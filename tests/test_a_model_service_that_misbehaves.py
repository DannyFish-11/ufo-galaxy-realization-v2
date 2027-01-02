"""模型接口出毛病时,人的事不停:真的 HTTP 服务、真的选路。首选 a 会出毛病,b 是备用。"""

from __future__ import annotations

import asyncio
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from core import llm_trouble
from core.llm_adapters import OpenAIAdapter
from core.llm_stream import TokenStream
from core.multi_llm_router import MultiLLMRouter, ProviderCircuitBreaker, ProviderConfig

WHOLE = "这是完整的回答,一共说完了。"


@pytest.fixture
def service():
    """``service.a(第几次, 是不是流式)`` 返回这次怎么答;``service.asked`` 是谁在什么时候被问过。"""

    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *_a):
            pass

        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            who = self.path.split("/")[1]
            server.asked.append(who)
            how = server.a(server.asked.count("a"), body.get("stream")) if who == "a" else "whole"
            if how == "hang":
                server.closing.wait(20)
            elif how == "drop":
                self.connection.close()
            elif isinstance(how, tuple):
                self._send(how[0], json.dumps({"error": {"message": "x", "code": how[1]}}), how[2])
            elif not body.get("stream"):
                said = {"role": "assistant", "content": "" if how == "blank" else WHOLE}
                self._send(200, json.dumps({"choices": [{"message": said, "finish_reason": "stop"}]}), {})
            else:
                self._send(200, "".join(self._events(how)), {})

        def _events(self, how):
            words = {"whole": WHOLE, "cut": WHOLE[:4], "blank": ""}[how]
            yield from (f'data: {json.dumps({"choices": [{"delta": {"content": w}}]})}\n\n' for w in words)
            if how != "cut":
                yield "data: [DONE]\n\n"

        def _send(self, code, text, headers):
            self.send_response(code)
            for k, v in headers.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(text.encode())

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    server.daemon_threads, server.handle_error = True, lambda *_a: None
    server.asked, server.closing, server.a = [], threading.Event(), lambda n, stream: "whole"
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server
    server.closing.set()
    server.shutdown()
    server.server_close()


@pytest.fixture
def ask(service, monkeypatch):
    monkeypatch.setattr(OpenAIAdapter, "RETRY_BASE_DELAY", 0.01)
    monkeypatch.setattr("core.routing_tail.right_seat", lambda _self, candidates, *_a: candidates)
    router = MultiLLMRouter()

    def _ask(*names, stream=False, timeout=5.0, said="你好", **more):
        if set(names) != set(router.providers):
            router.providers.clear(), router.adapters.clear(), router.circuit_breakers.clear()
            for name in names:
                cfg = ProviderConfig(name, "k", f"http://127.0.0.1:{service.server_port}/{name}", ["m"], "m")
                cfg.timeout = timeout
                router.providers[name], router.adapters[name] = cfg, OpenAIAdapter(cfg)
                router.circuit_breakers[name] = ProviderCircuitBreaker(name)
            real = MultiLLMRouter.route

            def a_first(*a, **kw):
                decision = real(router, *a, **kw)
                decision.provider, decision.model, decision.alternatives = "a", "m", [f"{n}:m" for n in names[1:]]
                return decision

            monkeypatch.setattr(router, "route", a_first)

        async def go():
            kw = more | {"stream": TokenStream(lambda *_a: None)} if stream else more
            try:
                return await router.chat([{"role": "user", "content": said}], **kw)
            finally:
                for adapter in router.adapters.values():
                    await (await adapter._get_client()).aclose()

        return asyncio.run(go())

    _ask.router = router
    return _ask


def test_one_that_hangs_is_left_for_the_next_soon(service, ask, monkeypatch):
    monkeypatch.setattr(llm_trouble, "SILENT_WITH_BACKUP_S", 0.3)
    service.a = lambda n, stream: "hang"
    began = time.monotonic()
    assert ask("a", "b", stream=True).content == WHOLE
    assert service.asked == ["a", "b"] and time.monotonic() - began < 3, "卡住的不问第二遍"
    service.asked.clear()
    assert ask("a", "b", "c", timeout=0.3).provider == "b"
    assert service.asked == ["a", "b"]


def test_when_he_is_waiting_to_hear_it_a_slow_local_model_hands_over(service, ask, monkeypatch):
    """说话时本机的模型几秒没出第一个字,换别家答;接下来说话先找别家。做事、带画面的照旧先问本机 —— 慢不是坏。"""
    monkeypatch.setattr(llm_trouble, "FIRST_WORD_S", 0.4)
    monkeypatch.setattr("core.multi_llm_router.is_local_provider", lambda name, *_a: name == "a")
    service.a = lambda n, stream: "hang" if n == 1 else "whole"
    talk = {"stream": True, "task_type": "fast_response"}
    began = time.monotonic()
    assert ask("a", "b", **talk).provider == "b" and time.monotonic() - began < 3
    assert ask("a", "b", **talk).provider == "b" and service.asked == ["a", "b", "b"]
    assert ask("a", "b", stream=True, task_type="reasoning").provider == "a"
    picture = [{"type": "image_url", "image_url": {"url": "data:image/png;base64,iVBORw0KGgo="}}]
    assert ask("a", "b", said=picture, **talk).provider == "a", "画面不因为本机慢就发出去"
    a = ask.router.providers["a"]
    assert a.error_count == 0 and ask.router.circuit_breakers["a"].allow_request()
    a.talks_slow_until = 0.0  # 过一阵再试它
    assert ask("a", "b", **talk).provider == "a"


def test_a_slow_local_model_is_waited_for_when_there_is_no_other(service, ask, monkeypatch):
    monkeypatch.setattr(llm_trouble, "FIRST_WORD_S", 0.0)
    monkeypatch.setattr("core.multi_llm_router.is_local_provider", lambda *_a: True)
    assert ask("a", stream=True, task_type="fast_response").provider == "a"


def test_half_a_reply_is_not_a_reply(service, ask):
    service.a = lambda n, stream: "cut" if stream else "whole"
    assert ask("a", stream=True).content == WHOLE


@pytest.mark.parametrize("stream", [True, False])
def test_a_blank_reply_goes_to_the_next_and_does_not_count_against_it(service, ask, stream):
    service.a = lambda n, stream: "blank"
    for _ in range(6):
        assert ask("a", "b", stream=stream).content == WHOLE
    assert service.asked.count("a") >= 6, "空的不等于坏了,下次照样先问它"
    alone = ask("a", stream=stream)
    assert alone.provider == "none" and "a 回答是空的" in alone.content, "不留一片空白"


@pytest.mark.parametrize("stream", [True, False])
def test_it_waits_as_long_as_it_was_asked_to_only_when_there_is_no_other(service, ask, stream):
    waited = {}
    service.a = lambda n, stream: (429, "rate_limit", {"Retry-After": "1"}) if n == 1 else "whole"
    began = time.monotonic()
    assert ask("a", stream=stream).content == WHOLE
    waited["alone"] = time.monotonic() - began
    assert waited["alone"] >= 1 and service.asked == ["a", "a"]
    service.asked.clear()
    service.a = lambda n, stream: (429, "rate_limit", {"Retry-After": "30"})
    for _ in range(3):
        assert ask("a", "b", stream=stream).provider == "b"
    assert service.asked == ["a", "b", "b", "b"], "它说 30 秒后再来,这期间不去撞"


@pytest.mark.parametrize("trouble", ["drop", (529, "overloaded", {})])
@pytest.mark.parametrize("stream", [True, False])
def test_a_blip_is_asked_again(service, ask, trouble, stream):
    service.a = lambda n, stream: trouble if n == 1 else "whole"
    assert ask("a", stream=stream).content == WHOLE


@pytest.mark.parametrize(
    "trouble, said",
    [
        ((402, "x", {}), "额度用完了"),
        ((429, "insufficient_quota", {}), "额度用完了"),
        ((401, "x", {}), "钥匙不对"),
    ],
)
@pytest.mark.parametrize("stream", [True, False])
def test_what_waiting_cannot_fix_is_said_and_not_hammered(service, ask, trouble, said, stream):
    service.a = lambda n, stream: trouble
    assert said in ask("a", stream=stream).content
    assert service.asked == ["a"], "再问也没用,不重发"
    service.asked.clear()
    for _ in range(3):
        assert ask("a", "b", stream=stream).provider == "b"
    assert service.asked == ["a", "b", "b", "b"]


def test_running_out_of_words_while_thinking_is_not_blank():
    from core.llm_types import LLMResponse

    raw = {"choices": [{"finish_reason": "length", "message": {"content": ""}}]}
    cut = LLMResponse(content="", provider="a", model="m", raw_response=raw)
    assert llm_trouble.must_say_something(cut) is cut
    with pytest.raises(llm_trouble.Blank):
        llm_trouble.must_say_something(LLMResponse(content=" ", provider="a", model="m"))
