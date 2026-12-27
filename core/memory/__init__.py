"""
core/memory/ — 统一记忆层（Unified Memory Layer）
==================================================

把仓库里散落、重复、且大多 dormant 的记忆/向量子系统收敛成**一个接口**，
并真正接进 live 路径（SessionMemoryFacade 单点读写）。

后端，按 GALAXY_MEMORY_BACKENDS 选择（可同时启用，没写就自动：文字；开了「保存截图和录音」再加图片和声音）：
- "vector"  → VectorBackendProvider：文字，落盘的全文索引（可选 Chroma/Qdrant 向量库）
- "clip"    → ClipMemoryProvider：图片，**一句话能找回一张截图**（sentence-transformers + chromadb + pillow）
- "clap"    → ClapMemoryProvider：声音，同理（transformers + torch + librosa）
- "omni"    → OmniSimpleMemProvider：PyPI 上的 simplemem，**只有文字**；未安装或没有 API key 则跳过

设计原则：默认安全（默认仅 "vector"，本地后端零依赖永远可用）、可选叠加、
任何后端异常都吞掉、绝不影响主请求流程；同步接口（底层 search/add 均同步）。
"""

from __future__ import annotations

from core.memory.base import MemoryHit, MemoryProvider
from core.memory.unified import UnifiedMemory, get_unified_memory, memory_enabled

__all__ = [
    "MemoryHit",
    "MemoryProvider",
    "UnifiedMemory",
    "get_unified_memory",
    "memory_enabled",
]
