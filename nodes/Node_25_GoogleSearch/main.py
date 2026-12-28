
import logging  # auto: ensure module logger is defined
logger = logging.getLogger(__name__)


import asyncio
import logging
import os
from dataclasses import dataclass, field
from enum import Enum
from typing import List, Dict, Any, Optional

import uvicorn
import httpx
from fastapi import FastAPI, HTTPException

from core.web_search import SearchFailed, search as web_search


def _node_log_file(name: str) -> str:
    """节点日志的统一落点 ``<统一日志根>/nodes/<name>``。

    真 bug 修复:此前直接 ``logging.FileHandler("node_25_google_search.log")`` 用裸文件名,日志会写到
    **进程当前工作目录** —— 从项目根启动、从节点目录启动、被服务拉起时落点各不
    相同,排障时经常"日志不见了"。现统一到 core.log_paths 的日志根下 nodes/ 子目录。
    """
    try:
        from core.log_paths import node_log_dir

        return str(node_log_dir() / name)
    except Exception:  # noqa: BLE001 — 日志落点问题不能阻断节点启动
        import os as _os

        d = _os.path.join(
            _os.path.dirname(_os.path.dirname(_os.path.dirname(_os.path.abspath(__file__)))),
            "logs",
            "nodes",
        )
        _os.makedirs(d, exist_ok=True)
        return _os.path.join(d, name)


# 配置日志记录器
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s - [%(levelname)s] - %(message)s",
    handlers=[
        logging.StreamHandler(),
        logging.FileHandler(_node_log_file("node_25_google_search.log"), encoding="utf-8")
    ]
)

# --- 枚举定义 ---

class NodeStatus(Enum):
    """定义节点的运行状态"""
    INITIALIZING = "初始化中"
    RUNNING = "运行中"
    STOPPED = "已停止"
    ERROR = "错误"
    DEGRADED = "降级运行"

class SearchType(Enum):
    """定义支持的搜索类型"""
    WEB = "web"
    IMAGE = "image"

# --- 数据类定义 ---

@dataclass
class SearchConfig:
    """存储搜索相关的配置"""
    num_results: int = 10

@dataclass
class APIConfig:
    """存储API服务器的配置"""
    host: str = "0.0.0.0"
    port: int = 8026

@dataclass
class NodeConfig:
    """节点主配置"""
    node_name: str = "Node_25_GoogleSearch"
    search_config: SearchConfig = field(default_factory=SearchConfig)
    api_config: APIConfig = field(default_factory=APIConfig)

# --- 主服务类 ---

class GoogleSearchNode:
    """实现Google搜索功能的节点服务"""

    def __init__(self, config: NodeConfig):
        """初始化节点服务"""
        self.config = config
        self.status = NodeStatus.INITIALIZING
        self.logger = logging.getLogger(self.config.node_name)
        self.logger.info(f"节点 {self.config.node_name} 正在初始化...")
        self._app = FastAPI(
            title=self.config.node_name,
            description="一个用于执行Google搜索的Galaxy节点",
            version="1.0.0"
        )
        # HTTP 面的身份认证。这个节点的 app 是实例属性,所以装在构造之后。
        from nodes.common.node_auth import install_node_auth

        install_node_auth(self._app, "Node_25_GoogleSearch")
        self._setup_routes()
        self.status = NodeStatus.RUNNING
        self.logger.info(f"节点 {self.config.node_name} 初始化完成，状态: {self.status.value}")

    def _setup_routes(self):
        """配置FastAPI的路由"""
        self.logger.info("正在设置API路由...")
        self._app.get("/health", tags=["监控"], summary="健康检查")(
            self.health_check
        )
        self._app.get("/status", tags=["监控"], summary="状态查询")(
            self.get_status
        )
        self._app.post("/search", tags=["核心功能"], summary="执行搜索")(
            self.perform_search
        )
        self._app.post("/search/images", tags=["核心功能"], summary="图片搜索")(
            self.perform_image_search
        )
        self.logger.info("API路由设置完成")

    async def health_check(self) -> Dict[str, Any]:
        """提供节点的健康检查端点"""
        self.logger.debug("收到健康检查请求")
        return {"status": "ok", "node_name": self.config.node_name}

    async def get_status(self) -> Dict[str, Any]:
        """提供节点当前状态的查询端点"""
        self.logger.debug("收到状态查询请求")
        return {
            "node_name": self.config.node_name,
            "status": self.status.value,
            "config": self.config
        }

    async def perform_search(self, query: str, num_results: Optional[int] = None) -> Dict[str, Any]:
        """执行 Google 网页搜索。配了 Google 密钥走 Custom Search API，没配走共用的免密钥搜索。"""
        self.logger.info(f"收到网页搜索请求: 查询='{query}'")
        try:
            results = await self._perform_search_impl(query, num_results, search_type="web")
            self.logger.info(f"为查询 '{query}' 成功获取 {len(results)} 条结果")
            return {"query": query, "search_type": "web", "results": results}
        except SearchFailed as e:  # 搜不到不等于节点坏了
            raise HTTPException(status_code=502, detail=str(e))
        except Exception as e:
            logger.debug("Fallback triggered: %s", e)
            self.logger.error(f"执行搜索时发生严重错误: {e}", exc_info=True)
            self.status = NodeStatus.ERROR
            raise HTTPException(status_code=500, detail=f"搜索服务内部错误: {e}")

    async def perform_image_search(self, query: str, num_results: Optional[int] = None) -> Dict[str, Any]:
        """执行图片搜索。"""
        self.logger.info(f"收到图片搜索请求: 查询='{query}'")
        try:
            results = await self._perform_search_impl(query, num_results, search_type="image")
            return {"query": query, "search_type": "image", "results": results}
        except SearchFailed as e:
            raise HTTPException(status_code=502, detail=str(e))
        except HTTPException:
            raise
        except Exception as e:
            logger.debug("Fallback triggered: %s", e)
            self.logger.error(f"图片搜索时发生错误: {e}", exc_info=True)
            self.status = NodeStatus.ERROR
            raise HTTPException(status_code=500, detail=f"图片搜索服务内部错误: {e}")

    async def _perform_search_impl(self, query: str, num_results: Optional[int], search_type: str = "web") -> List[Dict[str, str]]:
        """配了 Google 密钥走 Custom Search API；没配走 core/web_search.py（不用密钥）。"""
        cfg = self.config.search_config
        effective_num = num_results if num_results is not None else cfg.num_results
        api_key = os.getenv("GOOGLE_API_KEY", "")
        cse_id = os.getenv("GOOGLE_CSE_ID", "")

        if api_key and cse_id:
            return await self._perform_custom_search(query, effective_num, api_key, cse_id, search_type)

        kind = "images" if search_type == "image" else "web"
        return await asyncio.to_thread(web_search, query, effective_num, kind)

    async def _perform_custom_search(
        self, query: str, num_results: int, api_key: str, cse_id: str, search_type: str
    ) -> List[Dict[str, str]]:
        """使用 Google Custom Search JSON API 执行搜索。"""
        self.logger.info(f"使用 Custom Search API 执行 {search_type} 搜索，结果数: {num_results}")
        params: Dict[str, Any] = {
            "key": api_key,
            "cx": cse_id,
            "q": query,
            "num": min(num_results, 10),
        }
        if search_type == "image":
            params["searchType"] = "image"

        async with httpx.AsyncClient(timeout=30) as client:
            resp = await client.get(
                "https://www.googleapis.com/customsearch/v1",
                params=params,
            )
            resp.raise_for_status()
            data = resp.json()

        return [
            {"title": it.get("title", ""), "url": it.get("link", ""), "description": it.get("snippet", "")}
            for it in data.get("items", [])
        ]

    def run(self):
        """启动节点服务，运行FastAPI应用"""
        self.logger.info(f"准备在 {self.config.api_config.host}:{self.config.api_config.port} 启动API服务器...")
        try:
            uvicorn.run(
                self._app, 
                host=self.config.api_config.host, 
                port=self.config.api_config.port
            )
        except Exception as e:
            logger.debug("Fallback triggered: %s", e)
            self.logger.critical(f"无法启动Uvicorn服务器: {e}", exc_info=True)
            self.status = NodeStatus.ERROR
        finally:
            self.status = NodeStatus.STOPPED
            self.logger.info(f"节点 {self.config.node_name} 已停止")

# --- 辅助函数和主程序入口 ---

def load_config_from_env() -> NodeConfig:
    """从环境变量加载配置，提供默认值"""
    logging.info("从环境变量加载配置...")
    search_cfg = SearchConfig(
        num_results=int(os.getenv("SEARCH_NUM_RESULTS", 10)),
    )
    api_cfg = APIConfig(
        host=os.getenv("API_HOST", "0.0.0.0"),
        port=int(os.getenv("API_PORT", 8026))
    )
    return NodeConfig(
        search_config=search_cfg,
        api_config=api_cfg
    )

_IN_PROCESS: Optional[GoogleSearchNode] = None


def actions() -> Dict[str, Any]:
    """统一入口 :func:`execute` 认的动作(模型的节点目录 nodes__list 照这个列)。"""
    from nodes.common.service_entry import param

    query = [param("query", required=True), param("num_results", "int", note="条数")]
    return {
        "search": {"summary": "网页搜索(配了 GOOGLE_API_KEY + GOOGLE_CSE_ID 用 Google,没配也能搜)", "params": query},
        "image_search": {"summary": "图片搜索", "params": query},
    }


async def execute(command: str, **params: Any) -> Dict[str, Any]:
    """统一执行器的入口(``fusion_entry.py`` 在模块上按 process / execute / run / handle 找)。

    此前这个模块一个都没有:进程内调这个节点永远回「No executable method found」。搜不了就照实失败。
    """
    global _IN_PROCESS
    if command not in ("search", "image_search"):
        return {"success": False, "error": f"Unknown action: {command}(支持 search / image_search)"}
    query = str(params.get("query") or params.get("q") or "").strip()
    if not query:
        return {"success": False, "error": "缺 query"}
    num = params.get("num_results") or params.get("count")
    try:
        if _IN_PROCESS is None:
            _IN_PROCESS = GoogleSearchNode(load_config_from_env())
        run = _IN_PROCESS.perform_image_search if command == "image_search" else _IN_PROCESS.perform_search
        data = await run(query, int(num) if num else None)
    except HTTPException as exc:
        return {"success": False, "error": str(exc.detail)}
    except Exception as exc:  # noqa: BLE001
        return {"success": False, "error": f"Google 搜索失败:{exc}"}
    return {"success": True, **data}


def main():
    """主函数,用于设置和运行节点。

    必须是【同步】函数:main() 里没有任何 await,末尾的 node.run() → uvicorn.run()
    会自建/接管事件循环。若把 main 设为 async 再用 asyncio.run(main()) 运行,uvicorn
    就是在【已运行的事件循环里】再启动一个 → RuntimeError: asyncio.run() cannot be
    called from a running event loop → 节点直接启动失败、从不提供服务。
    """
    try:
        # 1. 加载配置
        config = load_config_from_env()

        # 2. 创建节点实例
        node = GoogleSearchNode(config)

        # 3. 启动服务 (这是一个阻塞调用,uvicorn 接管事件循环)
        node.run()

    except Exception as e:
        logger.debug("Fallback triggered: %s", e)
        logging.critical(f"节点启动过程中发生致命错误: {e}", exc_info=True)
        # 确保即使在启动失败时也能记录日志

if __name__ == "__main__":
    # 只有 fastapi/uvicorn 是硬依赖 —— 没有它们连服务都起不来。
    try:
        import fastapi
        import uvicorn
    except ImportError as e:
        logging.critical(f"缺少必要的依赖: {e}。请运行 'pip install fastapi uvicorn' 安装。")
        exit(1)

    logging.info("==================================================")
    logging.info("            Galaxy - Google Search Node      ")
    logging.info("==================================================")
    
    # 直接调用同步 main():uvicorn.run() 自身阻塞并接管事件循环。
    # 绝不能用 asyncio.run(main()) 包裹 —— 会导致 uvicorn 在已运行的 loop 里再起 loop 而崩溃。
    main()

