"""core/routes/models.py — 模型目录 API（AB 档位 + 能力 + 实时状态）
=====================================================================

面板/克隆界面/config 全部从这里的 catalog 派生，不再各自硬编码。三个端点：

  GET  /api/v1/models/catalog  —— 档位 + 每档模型 + 能力 + 有效 IO（静态目录，
                                  派生自 core.model_catalog）+ 当前档位。
  GET  /api/v1/models/status   —— 实时状态：每个本地模型是否已安装/可用
                                  （探 Ollama /api/tags + /api/show 二次核实）。
                                  与 catalog 分开，让前端可【后台静默刷新】状态而
                                  不重取整份目录，也不阻塞首屏。
  POST /api/v1/models/tier     —— 选定档位（+可选档内主脑）；写 OLLAMA_MODEL、
                                  持久化档位、并对未安装的本地模型触发后台拉取。
"""

from __future__ import annotations

import logging
import os
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from core.auth import require_auth

logger = logging.getLogger("Galaxy.Routes.Models")

router = APIRouter(prefix="/api/v1/models", tags=["models"])

# /status 三层延迟防线(真机日志实证驱动):
#   1) stale-while-revalidate:只要有过任何一次结果,请求【立即】返回缓存(过期则
#      标 stale 并拉起一个后台刷新任务),永远不让 HTTP 请求等在探测后面。此前只有
#      "TTL 内直返"——Ollama 冷加载时单次探测可爬到 10s+,TTL(3s)一过,每一批并发
#      轮询都整批排队等完整探测(真机:6 条请求同时 11.4s)。
#   2) 探测本身并行化:此前 /api/show 逐模型【串行】,目录 4 个本地模型 × 2s 超时
#      再加 /api/tags 3s,最坏 11s——正是真机看到的量级。现改 async 并发 gather,
#      最坏 ≈ max(单次超时) 而非求和。
#   3) 总预算封顶:整个探测包 GALAXY_MODELS_PROBE_BUDGET(默认 4s)的 wait_for;
#      超时返回全目录 unknown 态(键集恒等于目录,形状不破),后台继续补真值。
import asyncio as _asyncio  # noqa: E402  分区就地导入(见上方注释)
import time as _time  # noqa: E402  分区就地导入(见上方注释)

_STATUS_TTL = float(os.environ.get("GALAXY_MODELS_STATUS_TTL", "3.0") or "3.0")
_PROBE_BUDGET = float(os.environ.get("GALAXY_MODELS_PROBE_BUDGET", "4.0") or "4.0")
_status_cache: Dict[str, Any] = {"data": None, "ts": 0.0}
_status_lock = _asyncio.Lock()
_refresh_task: Any = None  # 在飞的后台刷新任务(同一时刻至多一个)


def _ollama_base() -> str:
    # ollama 地址解析收口到 core.ollama_endpoint 唯一属主(空值/缺协议头都兜底)。
    from core.ollama_endpoint import resolve_ollama_base_url

    return resolve_ollama_base_url()


@router.get("/catalog")
async def get_catalog() -> Dict[str, Any]:
    """完整模型目录（档位 + 模型 + 能力 + 有效 IO + 当前档位 + 硬件适配诚实评估）。"""
    from core.model_catalog import catalog_snapshot, get_model

    snap = catalog_snapshot()
    # 当前主脑（供面板高亮）
    snap["current_main_brain"] = os.environ.get("OLLAMA_MODEL", "")

    # 硬件适配诚实评估:requires_gpu 的模型在无够格显卡的机器上会被
    # Ollama 静默放到 CPU 上硬爬(首 token 数秒到数十秒)。此前目录里
    # 的 requires_gpu 只是描述文字,运行时无人消费 —— 用户选了 B 档
    # 也得不到任何"会极慢"的告警。这里按真实硬件画像逐模型给出
    # gpu_fit,面板据此如实提示,不假装能跑。
    try:
        from core.hardware_compute_profiler import get_hardware_profiler

        # profile_sync 会 shell 出 nvidia-smi 等探测(冷调用可达数秒),
        # 放线程池执行,不阻塞事件循环(否则拖慢同批所有请求);profiler
        # 自身 30s 缓存,热调用近乎零成本。
        prof = await _asyncio.to_thread(get_hardware_profiler().profile_sync)
        has_gpu = bool(prof.gpus)
        snap["hardware"] = {
            "has_gpu": has_gpu,
            "can_run_local_multimodal": bool(prof.can_run_local_multimodal),
            "max_model_size_mb": int(prof.max_model_size_mb),
            "recommended_quantization": prof.recommended_quantization,
        }
        fits: Dict[str, str] = {}
        fit_details: Dict[str, Dict[str, Any]] = {}
        for tier in snap.get("tiers", []) or []:
            for m in tier.get("models", []) or []:
                tag = m.get("tag", "")
                spec = get_model(tag)
                if spec is None or spec.source != "local":
                    continue
                detail = fit_detail(spec, has_gpu, int(prof.max_model_size_mb))
                fits[tag] = detail["fit"]
                # 「差多少」也带出去。面板写「显存装不下」时人接着就问这个,
                # 让它自己再算一遍等于同一个事实两处各存。
                fit_details[tag] = detail
        snap["gpu_fit"] = fits
        snap["gpu_fit_detail"] = fit_details
        snap["tier_fit"] = _tier_fit(snap, fits)
    except Exception as exc:  # 探测失败不阻塞目录,但如实说明未评估
        logger.debug("catalog 硬件探测失败: %s", exc)
        snap["hardware"] = {"has_gpu": None, "probe_error": type(exc).__name__}
        snap["gpu_fit"] = {}
        snap["gpu_fit_detail"] = {}
        # **探测失败时每一档都是 unknown,不是 ok。** 没探到和探到「装得下」是
        # 两件事;当成 ok 的话,面板会把「不知道」画成「能跑」,而用户是照着这个
        # 画面选档的。
        snap["tier_fit"] = {
            t.get("key", ""): {"fit": "unknown", "blocked_by": [], "reason": "硬件未探测到"}
            for t in snap.get("tiers", []) or []
        }
    return snap


#: gpu_fit 里最坏的那一档说了算。顺序即严重程度。
_FIT_RANK = {"ok": 0, "insufficient_vram": 1, "no_gpu": 2}

_FIT_REASON = {
    "ok": "",
    "insufficient_vram": "显存装不下,会溢出到内存",
    "no_gpu": "需要显卡,这台机器没有",
}


def model_fit(spec: Any, has_gpu: bool, budget_mb: int) -> str:
    """这一个型号在这台机器上装不装得下 —— **显存准入的唯一落点。**

    返回 ``ok`` / ``no_gpu`` / ``insufficient_vram``。

    ## 为什么问 ``runtime_mb()`` 而不是 ``size_mb``

    这两个数**两个方向都会差很远**（见 :class:`core.model_catalog.ModelSpec`）：

    * MiniCPM-o 4.5 权重 6 GB，但视觉/音频编码器与语音解码器要一起驻留，
      实测 **11 GB** —— 比权重大。
    * 35B-A3B 的 INT4 权重 18 GB，专家留内存后显存驻留 **7.3 GB** —— 比权重小。

    拿权重去比显存预算，8 GB 卡上 MiniCPM-o 会被判成「放得下」，然后**加载到
    一半 OOM**，而且报错在加载途中不在准入处 —— 现场看到的是「模型带不动」，
    根本查不到是准入判错了。

    这个毛病 :class:`ModelSpec` 拆两栏时就写在文档里了，:mod:`core.model_selection`
    也照着改了，**唯独这条路没改** —— 模型层修好了、消费方没跟上，是这个仓库最
    典型的那种半截修法：看起来接上了，其实没有。

    ## 为什么单拎成一个函数

    原先这几行是嵌在 ``/catalog`` 那个 async 端点里的，要测它得起事件循环、还得
    真去 shell 出 nvidia-smi。于是它**从来没有被直接测过**——那条讲「显存准入只问
    runtime_mb」的判据有 9 条，没有一条查得到这个调用点。抽成纯函数之后，
    判据可以拿真目录直接问它。

    ## 为什么还要加上 KV cache

    权重放得下 ≠ 跑得起来。**llama.cpp 在加载时把整个 KV cache 一次性分配掉**
    （见 :meth:`core.compute_scheduler.ComputeScheduler.context_budget_for` 里同一条
    注释），所以一个型号至少要放得下「驻留量 + 最短上下文那点 KV」才谈得上能加载。

    默认主脑 ``gemma4:12b`` 就卡在这儿：驻留 8000 MB，在一块 8 GB 卡上准入判 ``ok``，
    **余量只有 192 MB**，而它的上下文上限是 256K。KV 一分配就顶出去，而报错同样
    发生在加载途中不在准入处。

    KV 单价**实测优先**（:func:`core.context_measurements.effective_kv_mb_per_1k`）：
    这台机器上量到过就用量到的，没量到才退回目录声明。

    **单价未知(0)时不加这一项，也不假装加过。** 这跟调度器那边是同一条规矩：
    不知道分母就不敢动真实需求 —— 拿一个编出来的数去收紧准入，和拿它去放开一样坏。
    未知这件事本身由 :func:`fit_detail` 如实说出来。
    """
    return fit_detail(spec, has_gpu, budget_mb)["fit"]


def fit_detail(spec: Any, has_gpu: bool, budget_mb: int) -> Dict[str, Any]:
    """与 :func:`model_fit` 同一条判断，但把**算给谁看的那几个数**一起带出来。

    面板上写着「显存装不下」的时候，人接着要问的是「差多少」。这里把驻留量、
    KV 这一项、以及 KV 单价是**实测还是目录声明**都返回出去，托盘和面板据此
    如实显示，不用各自再算一遍（各算一遍就是同一个事实两处各存）。

    ## ``provisional``：这个 ``ok`` 是**有前提**的

    KV 单价未知时这里不加那一项（见 :func:`model_fit`）。于是会出现一种
    **过关过得很像样、其实没人验过**的情形：默认主脑 ``gemma4:12b`` 在一块 8 GB
    卡上判 ``ok``，可余量只有 192 MB —— 只要有人量到它的 KV 单价超过
    ``kv_break_even_per_1k``（这里就是 96 MB/1K），同一条判断立刻翻成装不下。

    一个「取决于一个没人量过的数」的 ``ok``，和一个「算全了还是 ok」的 ``ok``，
    **在屏幕上不能长得一样**。前者读的人会安心去用，然后在加载途中撞 OOM ——
    而报错不在准入处，现场看到的只是「模型带不动」。所以把前提一起说出来：

    * ``headroom_mb``            —— 还剩多少（差多少，负数就是差这么多）
    * ``kv_break_even_per_1k``   —— KV 单价一旦超过这个数，结论就翻面
    * ``provisional``            —— 这个 ``ok`` 压在一个未知数上

    这三个都是**这里算的**，不让消费方各算一遍。
    """
    from core.model_catalog import MIN_CTX  # noqa: PLC0415  分区就地导入(见文件头注释)

    tag = str(getattr(spec, "tag", "") or "")
    resident = int(spec.runtime_mb()) if spec is not None else 0
    detail: Dict[str, Any] = {
        "fit": "ok",
        "tag": tag,
        "resident_mb": resident,
        "kv_mb": 0,
        "kv_per_1k_mb": 0,
        "kv_source": "unknown",
        "budget_mb": int(budget_mb),
        "headroom_mb": int(budget_mb) - resident,
        "kv_break_even_per_1k": 0,
        "provisional": False,
    }
    if not getattr(spec, "requires_gpu", False):
        # 不吃显存的型号,**整份预算原封不动** —— 写成 budget - resident 的话,
        # 那个数看着像"占掉之后还剩这些",而它根本没占。
        detail["headroom_mb"] = int(budget_mb)
        return detail
    if not has_gpu:
        detail["fit"] = "no_gpu"  # 需显卡但没有:CPU 硬爬,如实告警
        # 没有卡就没有"还剩多少"这个问题。留着 budget - resident 会让面板显示
        # 一个凭空的余量,而真相是这台机器上压根没有这块显存。
        detail["headroom_mb"] = 0
        return detail

    # KV 单价:实测优先,目录兜底,都没有就是 0 = 不知道。
    try:
        from core.context_measurements import effective_kv_mb_per_1k, measured_source

        per_1k = int(effective_kv_mb_per_1k(tag)) if tag else 0
        detail["kv_source"] = measured_source(tag) if tag and per_1k > 0 else "unknown"
    except Exception:  # noqa: BLE001 —— 量测存档读不到不该挡住准入
        per_1k = 0
    detail["kv_per_1k_mb"] = per_1k

    # 最短上下文那一点 KV。**不知道单价就不加** —— 见 model_fit 的说明。
    if per_1k > 0:
        detail["kv_mb"] = int(per_1k * MIN_CTX / 1024)

    detail["headroom_mb"] = int(budget_mb) - resident - int(detail["kv_mb"])

    if resident + int(detail["kv_mb"]) > budget_mb:
        detail["fit"] = "insufficient_vram"  # 有显卡但装不下:会溢出到内存
        return detail

    # 过了关。但**凭什么过的**要说清楚:单价未知时 KV 那一项没算进去,
    # 于是这个 ok 压在一个没人量过的数上 —— 量一次就可能翻面。
    if per_1k <= 0:
        head = int(detail["headroom_mb"])
        detail["provisional"] = True
        # 余量能换成多少 KV 单价。整除是**朝严的方向取**:恰好等于这个数时还装得下,
        # 超过才翻 —— 写成"超过 N 就翻面"，N 取得偏小只会让人更早去量,不会让人误判。
        detail["kv_break_even_per_1k"] = max(0, head * 1024 // MIN_CTX)
    return detail


def _tier_fit(snap: Dict[str, Any], fits: Dict[str, str]) -> Dict[str, Dict[str, Any]]:
    """一档整体装不装得下 —— **这个判断在这里做,不在面板里做。**

    ``gpu_fit`` 是**逐模型**的。面板要显示的却是「这一档能不能选」,中间隔着一步
    聚合。那一步如果放到前端,判据就跟着渲染代码走了:换个界面就得重写一遍,两处
    迟早给出不同答案 —— 而这个仓库对「同一个事实两处各存」栽过不止一次。

    聚合规则:看 ``active_tags``(这一档真正会加载的那几个),取其中**最坏**的那个。
    候选表里没被选中的型号不算 —— 一档四选一,其中一个装不下不代表这一档不能用。

    没有 fit 记录的 tag(云端模型、探测没覆盖到的)按 ok 计:它们不吃本机显存。
    """
    out: Dict[str, Dict[str, Any]] = {}
    for tier in snap.get("tiers", []) or []:
        worst, blocked = "ok", []
        for tag in tier.get("active_tags", []) or []:
            fit = fits.get(tag, "ok")
            if fit != "ok":
                blocked.append(tag)
            if _FIT_RANK.get(fit, 0) > _FIT_RANK.get(worst, 0):
                worst = fit
        out[tier.get("key", "")] = {
            "fit": worst,
            "blocked_by": blocked,
            "reason": _FIT_REASON.get(worst, ""),
        }
    return out


def _catalog_placeholder(status: str = "unknown") -> Dict[str, Dict[str, Any]]:
    """全目录占位结果(探测超预算/彻底失败时用):键集恒等于目录本地模型集,
    形状不破(面板与测试都依赖 models 键集 == choice_order 本地项)。"""
    from core.model_catalog import choice_order, get_model

    out: Dict[str, Dict[str, Any]] = {}
    for tag in choice_order():
        spec = get_model(tag)
        if spec is None or spec.source not in ("local", "llama_cpp"):
            continue
        out[tag] = {"status": status, "ollama_reachable": False, "matched": ""}
    return out


# 运行时就绪度(哪一位的加载后端没装 / 装了也做不到声称的落位)判据**不在这里**：
# 属主是 core.runtime_readiness。原因是启动路径(选档、launcher)也要问同一个问题，
# 而那条路不该 import 一个 FastAPI 路由模块 —— 判据留在路由里就只能被抄一份。
from core.runtime_readiness import slot_runtime_gaps  # noqa: E402  分区就地导入

#: GGUF 落盘探测的缓存 {tag: (ts, result)}。文件不会每 3 秒长出来一个。
_GGUF_CACHE: Dict[str, tuple] = {}
_GGUF_TTL = 60.0
#: 单次落盘探测的上限。超了报 unknown,**不许拖着整个 /status**。
_GGUF_PROBE_BUDGET = 2.0


#: 落盘扫描的硬上限。两条都要有:时间用于慢盘,条目数用于大目录。
_GGUF_SCAN_DEADLINE_S = 1.0
_GGUF_SCAN_MAX_ENTRIES = 20000


def _models_dir() -> str:
    """本地 GGUF 的存放根目录。单独一函数是为了可注入(测试要造一棵大树)。"""
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "models")


def _find_local_gguf(tag: str) -> str:
    """在 ``models/`` 下找这个 tag 的 GGUF —— **自带上限,绝不无界**。

    刻意**不**走 ``LlamaCppBackend._resolve_model_path``:那条路是给"真要加载了"
    用的,可以慢、可以取道 HuggingFace 管理器(它自己会扫缓存目录甚至触网)。
    状态盘问的只是"盘上有没有这个文件",承担不起那种开销 —— 加载路径与状态
    路径的时间预算根本不是一个量级,共用一个实现就等于让最慢的那个说了算。
    """
    import os as _os  # noqa: PLC0415

    if _os.path.exists(tag):  # 直接给的就是路径
        return tag
    root_dir = _models_dir()
    if not _os.path.isdir(root_dir):
        return ""
    key = tag.replace("/", "--")
    stem = tag.split(":")[0].split("/")[-1]
    deadline = _time.monotonic() + _GGUF_SCAN_DEADLINE_S
    seen = 0
    for cur, _dirs, files in _os.walk(root_dir):
        for f in files:
            seen += 1
            if seen > _GGUF_SCAN_MAX_ENTRIES or _time.monotonic() > deadline:
                logger.debug("GGUF 扫描触顶(%s):看了 %d 个条目就收手", tag, seen)
                return ""
            if not f.lower().endswith(".gguf"):
                continue
            if key in cur or stem.lower() in f.lower() or tag in f:
                return _os.path.join(cur, f)
    return ""


def _gguf_status_blocking(tag: str) -> Dict[str, Any]:
    """真正去磁盘上找 GGUF —— 阻塞,但**自身有界**,而且只许在线程里跑。"""
    try:
        path = _find_local_gguf(tag)
    except Exception as exc:  # noqa: BLE001
        logger.debug("GGUF 路径解析不可用(%s): %s", tag, exc)
        path = None
    return {
        "status": "installed" if path else "absent",
        # 这一位不经 Ollama,故恒 False —— 不是"Ollama 挂了",是压根不走它。
        "ollama_reachable": False,
        "matched": path or "",
    }


async def _gguf_status(tag: str) -> Dict[str, Any]:
    """source=llama_cpp 的型号:装没装看**本地 GGUF 文件在不在**,与 Ollama 无关。

    不报它就等于:用户选了带 llama_cpp 推理位的档,面板上那一位**根本不显示**,
    而缺文件只会在真正加载时写一行 error 日志。选完看不出没装,这是静默失败。

    为什么必须放线程 + 自带预算
    ==========================
    这一步是**阻塞** I/O:``_resolve_model_path`` 会 ``os.walk`` 整个 ``models/``,
    还会取道 ``huggingface_model_manager``(它自己可能扫缓存目录甚至触网)。

    而它的调用方 ``_probe_installed_async`` 外面包着
    ``asyncio.wait_for(timeout=_PROBE_BUDGET)`` —— 那个预算**拦不住阻塞的同步
    调用**:``wait_for`` 只能在 await 点取消,同步代码跑起来就没人管得住。

    实测代价:CI 上 ``test-shard (4)`` 卡满 30 分钟被超时取消(本地复现不出来,
    本机 ``models/`` 是空的、HF 管理器又不可用,两条慢路径都没走到)。契约写着
    "有预算"、实现却能无限期阻塞,这是最难查的一类 —— 门是绿的,作业是黄的。

    两层都要,缺一不可
    ==================
    1. **扫描自身有界**(:func:`_find_local_gguf`:时间 + 条目数双上限)。
       只靠 ``to_thread`` 是不够的 —— 线程**取消不了**,而
       ``asyncio.run()`` 收尾时要等默认执行器里的线程结束。实测:把落盘那步
       换成 ``sleep(30)``、外面套 ``wait_for(0.3)``,整体仍然要 30 秒。
       ``wait_for`` 只让**这次 await** 提前返回,拦不住那个线程继续跑,
       更拦不住有人在后面等它。这正是 pytest 里"作业挂住"的机制。
    2. **调用侧再包一层**(``to_thread`` + ``wait_for``):即便扫描哪天又变慢了,
       单个请求也不会被它拖住。

    结果按 TTL 缓存;超时报 ``unknown`` 而不是拖着整个 ``/status``。
    """
    now = _time.monotonic()
    hit = _GGUF_CACHE.get(tag)
    if hit is not None and (now - hit[0]) < _GGUF_TTL:
        return dict(hit[1])
    try:
        out = await _asyncio.wait_for(
            _asyncio.to_thread(_gguf_status_blocking, tag),
            timeout=_GGUF_PROBE_BUDGET,
        )
    except Exception as exc:  # noqa: BLE001 — 含 TimeoutError
        logger.debug("GGUF 落盘探测超预算/失败(%s): %s", tag, exc)
        # 不写缓存:下次再试。也不谎称 absent —— 没探到就是没探到。
        return {"status": "unknown", "ollama_reachable": False, "matched": ""}
    _GGUF_CACHE[tag] = (now, out)
    return dict(out)


async def _probe_installed_async() -> Dict[str, Dict[str, Any]]:
    """探测本地 Ollama 已安装且【可用】的模型（/api/tags 列名 + /api/show 二次核实）。

    只看 /api/tags 会把"能列名但打不开的残缺 manifest"误判为已装（真机复现过：
    会永久拦住后续重试）。故对每个候选再 /api/show 核实一次——**并行**核实:
    Ollama 冷加载时每个调用都在超时线下爬行,串行会把延迟累加成 10s+。
    """
    import httpx

    from core.model_catalog import choice_order, get_model

    base = _ollama_base()
    installed_names: List[str] = []
    reachable = False
    async with httpx.AsyncClient(timeout=3.0) as client:
        try:
            r = await client.get(f"{base}/api/tags")
            if r.status_code == 200:
                reachable = True
                installed_names = [m.get("name", "") for m in r.json().get("models", [])]
        except Exception as exc:  # noqa: BLE001
            logger.debug("Ollama /api/tags 不可达: %s", exc)

        out: Dict[str, Dict[str, Any]] = {}
        to_verify: List[tuple] = []
        for tag in choice_order():
            spec = get_model(tag)
            if spec is None:
                continue
            if spec.source == "llama_cpp":
                out[tag] = await _gguf_status(tag)
                continue
            if spec.source != "local":
                continue
            root = tag.split(":")[0]
            matched = next(
                (h for h in installed_names if h == tag or h.startswith(tag + ":") or h.split(":")[0] == root),
                None,
            )
            out[tag] = {
                "status": "installed" if matched else "absent",
                "ollama_reachable": reachable,
                "matched": matched or "",
            }
            if matched:
                to_verify.append((tag, matched))

        async def _verify(tag: str, matched: str) -> None:
            try:
                sr = await client.post(f"{base}/api/show", json={"name": matched}, timeout=2.0)
                if sr.status_code != 200:
                    out[tag]["status"] = "broken"  # 列名在、打不开 → 当未装
            except Exception:  # noqa: BLE001
                pass  # 核实失败不武断降级，保留 installed

        if to_verify:
            await _asyncio.gather(*(_verify(t, m) for t, m in to_verify))
    return out


def _probe_installed() -> Dict[str, Dict[str, Any]]:
    """同步兼容封装(旧调用点/测试仍可用);内部走并行异步探测。"""
    return _asyncio.run(_probe_installed_async())


def _kick_refresh() -> None:
    """拉起(至多一个)后台刷新任务:探测在后台跑,任何 HTTP 请求都不等它。"""
    global _refresh_task
    if _refresh_task is not None and not _refresh_task.done():
        return

    async def _refresh() -> None:
        global _refresh_task
        try:
            # 后台刷新不阻塞任何请求,预算放宽到前台的 3 倍:Ollama 冷加载爬行时
            # (真机:每个调用都在超时线下爬),前台预算内探不完,后台得能兜住,
            # 否则缓存永远填不上、面板一直显示占位态。探测自身有单调用超时,
            # 天然有界(tags 3s + show 2s 并行 ≈ 最坏 5-6s)。
            data = await _asyncio.wait_for(_probe_installed_async(), timeout=_PROBE_BUDGET * 3)
            _status_cache["data"] = data
            _status_cache["ts"] = _time.monotonic()
        except Exception as exc:  # noqa: BLE001
            logger.debug("models/status 后台刷新失败/超预算(下次请求再试): %s", exc)
        finally:
            _refresh_task = None

    try:
        _refresh_task = _asyncio.get_running_loop().create_task(_refresh())
    except RuntimeError:  # 无运行中事件循环(同步测试环境)则跳过后台刷新
        _refresh_task = None


@router.get("/status")
async def get_status() -> Dict[str, Any]:
    """实时安装/可用状态（前端后台静默刷新用）。

    短 TTL 缓存 + single-flight:窗口(默认 3s)内的重复/并发请求直接返回上次结果,
    不再各自重新探测 Ollama。这样面板高频轮询(且多组件并发)不会把后端拖到每次
    1s+;GALAXY_MODELS_STATUS_TTL 可调缓存时长。
    """
    now = _time.monotonic()
    cached = _status_cache["data"]
    if cached is not None:
        stale = (now - float(_status_cache["ts"])) >= _STATUS_TTL
        if stale:
            _kick_refresh()  # stale-while-revalidate:后台刷,本请求不等
        return {"models": cached, "cached": True, "stale": stale}
    # 首次(进程内从未探测过):唯一一次同步探测,也有总预算封顶
    async with _status_lock:
        cached = _status_cache["data"]
        if cached is not None:  # 等锁期间别的请求已填上
            return {"models": cached, "cached": True}
        try:
            installed = await _asyncio.wait_for(_probe_installed_async(), timeout=_PROBE_BUDGET)
        except Exception as exc:  # noqa: BLE001
            logger.debug("models/status 首次探测超预算(%s),返回占位并后台续探", exc)
            _kick_refresh()
            return {"models": _catalog_placeholder(), "probing": True}
        _status_cache["data"] = installed
        _status_cache["ts"] = _time.monotonic()
        return {"models": installed}


@router.get("/providers")
async def provider_catalog() -> Dict[str, Any]:
    """面板「模型服务商」目录：每家一张卡的事实（配没配 / 型号 / 参与哪些任务 / 在线与否）。

    只读、不下发密钥。填 Key 走 ``POST /api/config``，验证走下面的 ``/verify-provider``。
    """
    from core.provider_catalog import build_catalog

    try:
        from core.multi_llm_router import get_llm_router

        live_router = get_llm_router()
    except Exception as exc:  # noqa: BLE001 — 路由器没起来也要能列目录，只是不报在线状态
        logger.debug("目录取路由器失败(在线状态留空): %s", exc)
        live_router = None
    return build_catalog(router=live_router)


class ProviderVerifyRequest(BaseModel):
    provider: Optional[str] = None  # 提供商名(如 "deepseek");与 env_key 二选一
    env_key: Optional[str] = None  # 或环境变量键(如 "DEEPSEEK_API_KEY"),后端反查


@router.post("/verify-provider")
async def verify_provider(req: ProviderVerifyRequest) -> Dict[str, Any]:
    """真实连通性验证:用该提供商的 default_model 发一次 1-token 试调。

    面板"保存 API Key"之后调这里,把「保存成功」升级成「保存且**能用**」——
    此前保存只代表写进了 .env,Key 错的/网络不通的要等到真正对话失败才暴露,
    用户没法判断"到底好了没有"。试调成本≈零(max_tokens=1),15s 封顶。
    """
    from core.multi_llm_router import PROVIDER_REGISTRY, get_llm_router, wait_llm_router_refresh

    # 保存配置(POST /api/config)现在只【后台调度】路由刷新就立即返回(否则同步
    # 网络探测 >8s 会撞上 Electron 的单次尝试超时,保存悬挂——见 config.py 注释)。
    # 这里是刷新结果的真正消费方:有界等待进行中的刷新完成,保证"保存后立刻
    # 验证"仍能看到新 key 对应的 adapter;8s 等不到就按当前快照如实作答,
    # 不无限悬挂(前端对本请求另有 12s 超时)。
    await wait_llm_router_refresh(timeout=8.0)

    router_ = get_llm_router()

    name = (req.provider or "").strip().lower()
    if not name and req.env_key:
        key = req.env_key.strip()
        if key in ("OLLAMA_URL", "OLLAMA_MODEL"):
            name = "ollama"
        else:
            for entry in PROVIDER_REGISTRY:
                if entry.get("env_key") == key or key in (entry.get("alt_env") or []):
                    name = entry["name"]
                    break
    if not name:
        return {"ok": False, "error": f"无法识别提供商(provider={req.provider!r}, env_key={req.env_key!r})"}

    adapter = router_.adapters.get(name)
    cfg = router_.providers.get(name)
    if adapter is None or cfg is None:
        return {"ok": False, "provider": name, "error": "提供商未启用——Key 可能没保存成功或路由未刷新"}
    try:
        resp = await _asyncio.wait_for(
            adapter.chat(
                [{"role": "user", "content": "ping"}],
                cfg.default_model,
                max_tokens=1,
                temperature=0.0,
            ),
            timeout=15.0,
        )
        return {
            "ok": True,
            "provider": name,
            "model": resp.model,
            "latency_ms": round(float(resp.latency_ms or 0.0), 1),
        }
    except _asyncio.TimeoutError:
        return {"ok": False, "provider": name, "error": "验证超时(15s)——服务不可达或网络阻断"}
    except Exception as exc:  # noqa: BLE001
        # 不把原始异常串直接回给调用方(CodeQL: 异常可能携带栈/内部信息)。
        # 分类成用户能行动的脱敏文案;完整异常只进服务端日志。
        logger.info("verify-provider %s 试调失败: %s", name, exc)
        try:
            import httpx

            if isinstance(exc, httpx.HTTPStatusError):
                code = exc.response.status_code
                hint = {
                    401: "密钥无效(401)",
                    403: "无权限(403)",
                    404: "接口或模型不存在(404)",
                    429: "限流(429)",
                }.get(code, f"HTTP {code}")
                return {"ok": False, "provider": name, "error": hint}
        except Exception:  # noqa: BLE001
            pass
        return {"ok": False, "provider": name, "error": f"连接失败({type(exc).__name__})——检查网络/Key/服务地址"}


class ModelSyncRequest(BaseModel):
    apply: bool = False  # False=只出对账报告；True=就地剪失效/补新发现
    only: Optional[List[str]] = None  # 限定 provider（不给则全部可用 provider）
    max_add: int = 20


@router.post("/sync")
async def sync_models(req: ModelSyncRequest) -> Dict[str, Any]:
    """L4 模型名单自动同步:查询各 provider 的 /models 端点，与硬编码的
    ProviderConfig.models 对账（apply=False 只出报告，apply=True 就地剪失效/补新发现/
    修复失效 default_model；不可达的 provider 跳过，不误删其配置）。
    """
    from core.multi_llm_router import get_llm_router

    router_ = get_llm_router()
    return await router_.sync_model_lists(
        apply=req.apply,
        only=req.only,
        max_add=req.max_add,
    )


@router.get("/routing-stats")
async def routing_stats() -> Dict[str, Any]:
    """L3 可观测:导出每个 provider 的历史表现 + 当前 bandit 分（反哺决策的实际依据）。"""
    from core.multi_llm_router import get_llm_router

    router_ = get_llm_router()
    return {"stats": router_.routing_stats()}


class TierSelectRequest(BaseModel):
    tier: str
    main_brain: Optional[str] = None  # single 档内可指定；不给则取档内第一个本地模型


async def _not_here_yet(tag: Optional[str]) -> str:
    """点名要 MiniCPM-o 5.5,而它在这台机器上还没装好、或没测出跟得上 → 说清楚怎么办;能用就是空串。"""
    from core import omni_engine

    if tag != omni_engine.TAG or await _asyncio.to_thread(omni_engine.ready):
        return ""
    return "MiniCPM-o 5.5 在这台机器上还没装好或没测过速，先运行 python scripts/setup_omni_talk.py"


@router.post("/tier")
async def select_tier(req: TierSelectRequest) -> Dict[str, Any]:
    """选定档位：持久化 + 写 OLLAMA_MODEL + 对未安装的本地模型后台拉取。"""
    from core.model_catalog import get_tier, mark_chosen_on_purpose, save_tier, tier_models

    tier = get_tier(req.tier)
    if tier is None:
        return {"success": False, "error": f"未知档位: {req.tier}"}

    if why := await _not_here_yet(req.main_brain):
        return {"success": False, "error": why}

    # 在线程里:切走 5.5 要等它的引擎退干净,别让整个后端陪着等
    chosen = await _asyncio.to_thread(save_tier, req.tier, main_brain=req.main_brain)
    mark_chosen_on_purpose()

    # 资源对齐:算目标档资源 → 驱逐不属于该档的 → 按分配加载。收口在调度器
    # (唯一资源真相源),而不是在路由层各自为政。best-effort:失败不拦截换档。
    try:
        from core.compute_scheduler import get_compute_scheduler

        await get_compute_scheduler().reconcile_tier(req.tier)
    except Exception as exc:  # noqa: BLE001
        logger.debug("档位资源对齐失败(非致命): %s", exc)

    # 对该档内所有【本地】模型触发后台拉取（缺失才拉，不阻塞）。
    pulled: List[str] = []
    try:
        from core.model_selection import background_pull

        for spec in tier_models(req.tier):
            if spec.source == "local":
                background_pull(spec.tag)
                pulled.append(spec.tag)
    except Exception as exc:  # noqa: BLE001
        logger.debug("档位切换后台拉取触发失败(非致命): %s", exc)

    # 热刷新 LLM 路由，让新主脑即时生效（无需重启）。
    try:
        from core.multi_llm_router import refresh_llm_router

        await refresh_llm_router()
    except Exception:  # noqa: BLE001
        pass

    # 缺依赖必须随响应回去 —— 只写日志等于没说(见 slot_runtime_gaps 的说明)。
    gaps = slot_runtime_gaps(req.tier)
    for g in gaps:
        logger.warning("换到 %s 档: %s", req.tier, g["detail"])
    return {
        "success": True,
        "tier": req.tier,
        "main_brain": chosen,
        "pulling": pulled,
        "runtime_gaps": gaps,
    }


class SlotSelectRequest(BaseModel):
    role: str  # "perception" —— 目前只有这一位可换
    model: str


@router.post("/slot")
async def select_slot(req: SlotSelectRequest) -> Dict[str, Any]:
    """给某一位换个模型 —— **"上面那位随便换"的入口**。

    只换这一位:另一位(推理位)不动、不重载。换完做三件收尾:
    重新对齐档位资源(把旧的那位卸掉、新的加载上)、后台拉取(没装的话)、
    热刷新路由(让新模型立刻生效,不用重启)。
    """
    from core.model_catalog import (
        SLOT_PERCEPTION,
        active_tags,
        load_tier,
        mark_chosen_on_purpose,
        save_perception_brain,
        slot_for_role,
        tier_effective_io,
    )

    role = (req.role or "").strip().lower()
    if role != SLOT_PERCEPTION:
        # 推理位现在只有一个候选;真要开放时,这里放开即可,机制是同一套。
        return {"success": False, "error": f"该位不可换: {req.role!r}(目前只有 perception 位可换)"}

    tier_key = load_tier()
    slot = slot_for_role(SLOT_PERCEPTION, tier_key)
    if slot is None:
        return {"success": False, "error": f"{tier_key} 档没有感知位"}
    if not slot.accepts(req.model):
        return {
            "success": False,
            "error": f"{req.model!r} 不在感知位候选里",
            "candidates": list(slot.candidates),
        }

    if why := await _not_here_yet(req.model):
        return {"success": False, "error": why}

    chosen = await _asyncio.to_thread(save_perception_brain, req.model, tier_key=tier_key)
    mark_chosen_on_purpose()

    try:
        from core.compute_scheduler import get_compute_scheduler

        await get_compute_scheduler().reconcile_tier(tier_key)
    except Exception as exc:  # noqa: BLE001
        logger.debug("换感知位后资源对齐失败(非致命): %s", exc)

    try:
        from core.model_catalog import get_model
        from core.model_selection import background_pull

        spec = get_model(chosen)
        if spec is not None and spec.source == "local":
            background_pull(chosen)
    except Exception as exc:  # noqa: BLE001
        logger.debug("换感知位后台拉取触发失败(非致命): %s", exc)

    try:
        from core.multi_llm_router import refresh_llm_router

        await refresh_llm_router()
    except Exception:  # noqa: BLE001
        pass

    return {
        "success": True,
        "role": SLOT_PERCEPTION,
        "selected": chosen,
        "runtime_gaps": slot_runtime_gaps(tier_key),
        "candidates": list(slot.candidates),
        "active_tags": active_tags(tier_key),
        # 换人会改变"能不能原生说话",面板要据此更新提示。
        "effective_io": tier_effective_io(tier_key).to_dict(),
    }


@router.post("/latency-probe")
async def latency_probe() -> Dict[str, Any]:
    """本地推理一键测速:用 Ollama 自带的 eval 计数算真实 prefill/decode 速度。

    诚实原则:只报实测数字与由此推出的判词,测不了(Ollama 不可达/模型
    未装)就如实说测不了。两次探测:小提示词(测冷/热加载 + decode),
    ~2.4k token 合成长提示词(测规模化 prefill —— 代理回合的延迟大头)。
    """
    import httpx as _httpx

    base = _ollama_base()
    model = os.environ.get("OLLAMA_MODEL", "").strip()
    out: Dict[str, Any] = {"ollama_base": base, "model": model, "stages": {}, "verdicts": []}
    if not model:
        out["verdicts"].append("未选择本地主脑(OLLAMA_MODEL 空)——本测速仅针对本地模型。")
        return out

    async with _httpx.AsyncClient(timeout=90.0) as client:
        # 1) 可达性 + 是否已驻留
        t0 = _time.monotonic()
        try:
            tags = await client.get(f"{base}/api/tags")
            out["stages"]["ollama_reachable_ms"] = round((_time.monotonic() - t0) * 1000, 1)
            tags.raise_for_status()
        except Exception as exc:
            out["stages"]["ollama_reachable_ms"] = None
            logger.debug("latency-probe: ollama 不可达: %s", exc)
            out["verdicts"].append(f"Ollama 不可达({type(exc).__name__})——先确认它在运行,详情见后端日志。")
            return out
        try:
            ps = await client.get(f"{base}/api/ps")
            loaded = [m.get("name", "") for m in (ps.json().get("models") or [])]
            out["stages"]["model_resident"] = any(model in name for name in loaded)
        except Exception:
            out["stages"]["model_resident"] = None

        from core.local_window import size_for

        size = await _asyncio.to_thread(size_for, model)  # 与说话时同一个窗口:换个数,一量就把装着的模型卸了重装

        async def _gen(prompt: str, predict: int) -> Dict[str, Any]:
            r = await client.post(
                f"{base}/api/generate",
                json={
                    "model": model,
                    "prompt": prompt,
                    "stream": False,
                    "keep_alive": -1,
                    "options": {"num_predict": predict, "temperature": 0.0, **({"num_ctx": size} if size else {})},
                },
            )
            r.raise_for_status()
            return r.json()

        # 2) 小提示词:加载 + decode 速度
        t0 = _time.monotonic()
        try:
            small = await _gen("用一句话介绍你自己。", 24)
        except Exception as exc:
            logger.debug("latency-probe: 模型调用失败: %s", exc)
            out["verdicts"].append(f"模型调用失败({type(exc).__name__})——模型可能未安装或内存不足,详情见后端日志。")
            return out
        out["stages"]["small_total_ms"] = round((_time.monotonic() - t0) * 1000, 1)
        _ns = 1e9
        decode_tps = (small.get("eval_count") or 0) / max((small.get("eval_duration") or 1) / _ns, 1e-6)
        out["stages"]["decode_tokens_per_s"] = round(decode_tps, 1)
        out["stages"]["load_ms"] = round((small.get("load_duration") or 0) / 1e6, 1)

        # 3) 长提示词(~2.4k token):规模化 prefill —— 代理回合的延迟大头
        long_prompt = ("这是用于测速的填充文本,请忽略其内容。" * 300) + "\n请回复:好"
        t0 = _time.monotonic()
        try:
            big = await _gen(long_prompt, 1)
            out["stages"]["long_total_ms"] = round((_time.monotonic() - t0) * 1000, 1)
            prefill_tokens = big.get("prompt_eval_count") or 0
            prefill_tps = prefill_tokens / max((big.get("prompt_eval_duration") or 1) / _ns, 1e-6)
            out["stages"]["prefill_tokens"] = prefill_tokens
            out["stages"]["prefill_tokens_per_s"] = round(prefill_tps, 1)
        except Exception as exc:
            logger.debug("latency-probe: 长提示词探测失败: %s", exc)
            out["verdicts"].append(f"长提示词探测失败({type(exc).__name__})——大概率内存不足(换页),详情见后端日志。")
            prefill_tps = 0.0

        # 4) 诚实判词
        if decode_tps and decode_tps < 5:
            out["verdicts"].append(
                f"生成速度 {decode_tps:.1f} tok/s:低于可用线(≈5)。最常见原因是内存不足在换页,"
                "或模型对这台 CPU 过大——建议关闭其他占内存程序,或换更小档。"
            )
        elif decode_tps:
            out["verdicts"].append(f"生成速度 {decode_tps:.1f} tok/s:对话可用。")
        if prefill_tps:
            agent_prompt_tokens = 3500  # 代理回合典型规模(系统提示+工具+记忆)
            est = agent_prompt_tokens / prefill_tps
            out["stages"]["est_agent_first_token_s"] = round(est, 1)
            if est > 8:
                out["verdicts"].append(
                    f"预填速度 {prefill_tps:.0f} tok/s → 满配代理回合首字约 {est:.0f}s。"
                    "这就是'怎么都慢'的主因:每回合重发全部工具定义。已启用工具粘滞"
                    "(GALAXY_TOOLS_STICKY)让前缀缓存生效——同一会话第二回合起应显著变快;"
                    "若连【首轮】也想砍,开 GALAXY_TOOLS_JIT=on:热核以外的工具按需逐轮解锁、"
                    "只增不减,首轮仅下发几百 token 而非全量;"
                    "语音实时体验建议叠加云端 API(如 Agnes 免费档)。"
                )
            else:
                out["verdicts"].append(f"预填速度 {prefill_tps:.0f} tok/s:满配代理回合首字约 {est:.1f}s。")
    return out


# ---------------------------------------------------------------------------
# 本地模型管理：算力占用、下载（后台 + 进度）、切换主脑、删除
# 此前下载只在启动器提示文字里教用户手敲 python -c，切换 / 删除没有入口。
# ---------------------------------------------------------------------------


@router.get("/compute")
async def compute_status() -> Dict[str, Any]:
    """算力调度：监控是否在跑、已加载几个模型、每个分配是否被卸到了 CPU。"""
    from core.compute_scheduler import get_compute_scheduler
    from core.diagnostics_internals import jsonable

    scheduler = get_compute_scheduler()
    allocations = []
    for alloc in scheduler.list_allocations():
        row = jsonable(alloc)
        row = row if isinstance(row, dict) else {"model": row}
        row["offloaded"] = alloc.is_offloaded
        allocations.append(row)
    return {
        "monitoring": scheduler.is_monitoring,
        "loaded_models": scheduler.loaded_model_count,
        "allocations": allocations,
    }


class ModelDownloadRequest(BaseModel):
    model_id: str
    family: str = "llm"  # llm / vlm / asr / embedding
    quantization: str = "q4"


@router.post("/download", dependencies=[Depends(require_auth)])
async def download_model(req: ModelDownloadRequest) -> Dict[str, Any]:
    """后台下载一个 HuggingFace 模型；立即返回，进度看 GET /api/v1/models/downloads。"""
    from core.huggingface_model_manager import ModelFamily, ModelFormat, get_download_status, get_hf_model_manager

    try:
        family = ModelFamily(req.family)
    except ValueError:
        raise HTTPException(status_code=400, detail=f"未知的模型类别：{req.family}")
    fmt = ModelFormat.GGUF if family in (ModelFamily.LLM, ModelFamily.VLM) else ModelFormat.TRANSFORMERS
    get_hf_model_manager().download_background(req.model_id, family=family, fmt=fmt, quantization=req.quantization)
    return get_download_status(req.model_id)


@router.get("/downloads")
async def download_progress() -> Dict[str, Any]:
    from core.huggingface_model_manager import get_download_status

    return {"downloads": get_download_status()}


class LocalBrainSwitchRequest(BaseModel):
    model: str


@router.post("/local-brain/switch", dependencies=[Depends(require_auth)])
async def switch_local_brain(req: LocalBrainSwitchRequest) -> Dict[str, Any]:
    """切换本地主脑（没装的会先拉取）。"""
    from core.local_brain_manager import get_local_brain_manager

    ok = await get_local_brain_manager().switch_brain(req.model)
    return {"success": ok, "model": req.model}


@router.delete("/local/{model_name:path}", dependencies=[Depends(require_auth)])
async def remove_local_model(model_name: str) -> Dict[str, Any]:
    from core.local_brain_manager import get_local_brain_manager

    return {"success": await get_local_brain_manager().remove_model(model_name), "model": model_name}
