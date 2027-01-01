"""
core/audio_pipeline.py
======================
原生音频理解管道 —— 把麦克风音频「原生」送给具备音频能力的模型。

设计与 ``core/vision_pipeline.py`` 对齐：统一路由的 chat() 只收文本 messages、
不携带原生媒体 content block；图像是经各自的 provider 专用调用（VisionPipeline）
原生送出的。音频此前**完全没有**原生通路。本模块补上：

- Gemini：``contents[].parts[].inline_data{mime_type,data}`` —— 与图像完全相同的
  inline_data 结构，原生支持音频字节。
- OpenAI 兼容（gpt-audio 系）：``content:[{"type":"input_audio","input_audio":
  {"data","format"}}, {"type":"text"}]`` —— 原生音频 content block。

按已配置的 API Key 选择 provider；都没配置则优雅降级返回未配置错误。
payload 构造抽成纯函数（``build_gemini_payload`` / ``build_openai_audio_payload``）
以便单测。任何网络/解析失败都返回结构化错误，绝不抛出影响主流程。
"""

from __future__ import annotations

import logging
import os
import time
from typing import Any, Dict, Optional

from core.provider_registry import default_model, registry_entry

logger = logging.getLogger("Galaxy.AudioPipeline")


# ── 纯函数：原生音频 payload 构造（可单测，不依赖网络）────────────────────────


def _openai_audio_format(mime: str) -> str:
    """从 mime 推断 OpenAI input_audio 的 format 字段。"""
    m = (mime or "").lower()
    if "wav" in m:
        return "wav"
    if "mp3" in m or "mpeg" in m:
        return "mp3"
    if "webm" in m:
        return "webm"
    if "ogg" in m:
        return "ogg"
    if "m4a" in m or "mp4" in m or "aac" in m:
        return "m4a"
    return "wav"


def build_gemini_payload(audio_base64: str, mime: str, prompt: str) -> Dict[str, Any]:
    """Gemini generateContent 原生音频 payload（inline_data，与图像同构）。"""
    return {
        "contents": [
            {
                "parts": [
                    {"inline_data": {"mime_type": mime or "audio/webm", "data": audio_base64}},
                    {"text": prompt},
                ]
            }
        ],
        "generationConfig": {"maxOutputTokens": 16000},  # 思考也算在里面,
    }


def build_openai_audio_payload(audio_base64: str, mime: str, prompt: str, model: str) -> Dict[str, Any]:
    """OpenAI 兼容 chat/completions 原生音频 payload（input_audio content block）。"""
    return {
        "model": model,
        "messages": [
            {
                "role": "user",
                "content": [
                    {
                        "type": "input_audio",
                        "input_audio": {"data": audio_base64, "format": _openai_audio_format(mime)},
                    },
                    {"type": "text", "text": prompt},
                ],
            }
        ],
        "max_tokens": 2048,
        "temperature": 0.2,
    }


_DEFAULT_PROMPT = "请听这段音频并简要描述/转写其内容（说话人在说什么、关键意图）。"


class AudioPipeline:
    """原生音频理解：把音频字节送给音频能力模型，返回文本理解/转写。"""

    # 探测到的本地音频模型 tag 的缓存有效期(秒)。到期后重探,以便及时反映
    # pull 新模型 / 删模型 / 换档等变化,而不是永久沿用首次探测的旧 tag。
    _OLLAMA_AUDIO_MODEL_TTL_S: float = 300.0

    def __init__(self, config: Optional[Dict] = None):
        self.config = config or {}
        # 密钥统一走 core.credential_vault.resolve_key(面板落盘的那份 → Vault → 环境变量)。
        # 这里原本是裸 os.getenv:面板存进 Vault / secrets.env 的密钥在某些路径上
        # 看不见,而占位符会被当成真密钥 —— 那一路"看起来配好了",一发请求才认证失败。
        #
        # "与 VisionPipeline 同源 key"这句话原本只是注释;现在两边真的是同一个函数、
        # 同一串回落名字了(此前视觉那条不回落 GOOGLE_API_KEY,于是同一把钥匙
        # 语音能用、看图不能用)。
        from core.credential_vault import resolve_key

        self.gemini_api_key = self.config.get("gemini_api_key", resolve_key("GEMINI_API_KEY", "GOOGLE_API_KEY"))
        self.gemini_model = self.config.get(
            "gemini_audio_model", os.getenv("GEMINI_AUDIO_MODEL") or default_model("google")
        )
        # OpenAI 兼容音频模型
        self.openai_api_key = self.config.get("openai_api_key", resolve_key("OPENAI_API_KEY"))
        self.openai_api_base = self.config.get(
            "openai_api_base", os.getenv("OPENAI_API_BASE", "https://api.openai.com/v1")
        )
        self.openai_audio_model = self.config.get(
            "openai_audio_model", os.getenv("OPENAI_AUDIO_MODEL") or registry_entry("openai")["audio_model"]
        )
        # 本地 Ollama 音频（MiniCPM-o 4.5 全模态、或最新 Gemma 4 原生音频输入；经 Ollama 的
        # OpenAI 兼容端点 /v1/chat/completions 复用 input_audio content block，纯本地、无需云端
        # key。注意：Ollama 原生 /api/chat 的 audios 字段会被静默忽略，必须走 /v1 这条）。
        # ollama 地址解析收口到 core.ollama_endpoint 唯一属主(空值/缺协议头都兜底):
        # 面板 config 的 ollama_base > 环境变量 OLLAMA_URL > 默认 localhost:11434。
        from core.ollama_endpoint import resolve_ollama_base_url

        self.ollama_base = resolve_ollama_base_url(self.config.get("ollama_base"))
        self.local_audio_enabled = os.getenv("GALAXY_LOCAL_AUDIO", "1").strip().lower() in ("1", "true", "yes", "on")
        # 探测到的本地音频模型 tag 带 TTL 缓存:换档/pull 新模型/删模型后需重探,
        # 否则会永久沿用旧 tag。到期后 _call_ollama_audio 会重新探测并采用新结果。
        self._ollama_audio_model: Optional[str] = None
        self._ollama_audio_model_ts: float = 0.0
        self._client = None

    def available(self) -> bool:
        # 本地 Ollama 音频开启时也视为可用（运行时再探测 MiniCPM-o 是否在 ollama 中）。
        return bool(self.gemini_api_key or self.openai_api_key or self.local_audio_enabled)

    async def _get_client(self):
        import httpx

        if self._client is None or self._client.is_closed:
            self._client = httpx.AsyncClient(timeout=60.0)
        return self._client

    async def understand(
        self,
        audio_base64: str,
        *,
        mime: str = "audio/webm",
        prompt: str = "",
    ) -> Dict[str, Any]:
        """原生理解一段音频，返回 ``{success, text, engine, error?}``。"""
        if not audio_base64:
            return {"success": False, "error": "no_audio", "text": ""}
        prompt = prompt or _DEFAULT_PROMPT

        # 本地优先：Ollama 本地音频模型（MiniCPM-o / Gemma 4）纯本地听懂，无需云端 key。
        if self.local_audio_enabled:
            out = await self._call_ollama_audio(audio_base64, mime, prompt)
            if out is not None:
                return {"success": True, "text": out, "engine": f"ollama-{self._ollama_audio_model or 'local'}"}
        from core.local_brain_policy import local_only

        if local_only():
            return {"success": False, "error": "只用本地模型,而本地没有能听声音的模型", "text": ""}
        # 回退：Gemini（inline_data 原生音频），再 OpenAI input_audio
        if self.gemini_api_key:
            out = await self._call_gemini(audio_base64, mime, prompt)
            if out is not None:
                return {"success": True, "text": out, "engine": "gemini"}
        if self.openai_api_key:
            out = await self._call_openai(audio_base64, mime, prompt)
            if out is not None:
                return {"success": True, "text": out, "engine": "openai"}
        return {"success": False, "error": "no_audio_capable_provider_configured", "text": ""}

    async def _detect_ollama_audio_model(self) -> Optional[str]:
        """从 Ollama /api/tags 找一个【支持原生音频输入】的本地模型。

        优先 MiniCPM-o（全模态：看+听+说，需 GPU）；否则 Gemma 4（e2b/e4b/12b 均带
        原生音频输入：语音识别/翻译——连无独显笔记本上的 e2b 也能"听"）。两者都经 Ollama
        的 OpenAI 兼容端点 /v1/chat/completions 的 input_audio 通路（原生 /api/chat 的
        audios 字段会被静默忽略，故必须走这条）。
        """
        try:
            client = await self._get_client()
            r = await client.get(f"{self.ollama_base}/api/tags", timeout=3.0)
            if r.status_code != 200:
                return None
            names = [m.get("name", "") for m in r.json().get("models", [])]

            def _norm(s: str) -> str:
                return (s or "").lower().replace("_", "-").replace(" ", "")

            # 优先全模态 MiniCPM-o（还能"说"）
            for name in names:
                if "minicpm-o" in _norm(name) or "minicpmo" in _norm(name):
                    return name
            # 其次 Gemma 4（最新版原生支持音频输入；e2b 轻量、无卡可跑）
            for name in names:
                n = _norm(name)
                if "gemma4" in n or "gemma-4" in n:
                    return name
        except Exception:  # noqa: BLE001
            return None
        return None

    async def _call_ollama_audio(self, audio_base64: str, mime: str, prompt: str) -> Optional[str]:
        """经 Ollama 的 OpenAI 兼容端点把音频送本地 MiniCPM-o（input_audio content block）。"""
        try:
            now = time.monotonic()
            model = self._ollama_audio_model
            # 缓存为空或已过 TTL → 重探,并采用最新结果(可能变更/清空),
            # 从而在 pull/删模型/换档后不再沿用旧 tag。
            if not model or (now - self._ollama_audio_model_ts) > self._OLLAMA_AUDIO_MODEL_TTL_S:
                model = await self._detect_ollama_audio_model()
                self._ollama_audio_model = model
                self._ollama_audio_model_ts = now
            if not model:
                return None
            client = await self._get_client()
            payload = build_openai_audio_payload(audio_base64, mime, prompt, model)
            resp = await client.post(
                f"{self.ollama_base}/v1/chat/completions",
                headers={"Content-Type": "application/json"},
                json=payload,
                timeout=120.0,
            )
            resp.raise_for_status()
            data = resp.json()
            return data["choices"][0]["message"]["content"]
        except Exception as e:  # noqa: BLE001
            logger.warning("Ollama 本地音频(MiniCPM-o)调用失败: %s", e)
            return None

    async def _call_gemini(self, audio_base64: str, mime: str, prompt: str) -> Optional[str]:
        try:
            client = await self._get_client()
            url = (
                f"https://generativelanguage.googleapis.com/v1beta/models/"
                f"{self.gemini_model}:generateContent?key={self.gemini_api_key}"
            )
            payload = build_gemini_payload(audio_base64, mime, prompt)
            resp = await client.post(url, headers={"Content-Type": "application/json"}, json=payload, timeout=60.0)
            resp.raise_for_status()
            data = resp.json()
            return data["candidates"][0]["content"]["parts"][0]["text"]
        except Exception as e:  # noqa: BLE001
            logger.warning("Gemini 原生音频调用失败: %s", e)
            return None

    async def _call_openai(self, audio_base64: str, mime: str, prompt: str) -> Optional[str]:
        try:
            client = await self._get_client()
            payload = build_openai_audio_payload(audio_base64, mime, prompt, self.openai_audio_model)
            resp = await client.post(
                f"{self.openai_api_base}/chat/completions",
                headers={"Authorization": f"Bearer {self.openai_api_key}", "Content-Type": "application/json"},
                json=payload,
                timeout=60.0,
            )
            resp.raise_for_status()
            data = resp.json()
            return data["choices"][0]["message"]["content"]
        except Exception as e:  # noqa: BLE001
            logger.warning("OpenAI 原生音频调用失败: %s", e)
            return None


_pipeline: Optional[AudioPipeline] = None


def get_audio_pipeline() -> AudioPipeline:
    global _pipeline
    if _pipeline is None:
        _pipeline = AudioPipeline()
    return _pipeline
