"""
Node 33: Android ADB Wrapper
Galaxy 64-Core MCP Matrix - DeepSeek Audited Architecture

SECURITY: This node is in Layer 3 (Physical) and can ONLY be accessed by Node 50.
It cannot communicate with other L3 nodes or the internet.
"""

import asyncio
import logging
import os
import shlex
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Dict, List, Optional

import uvicorn
from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, Field

from nodes.common.cors_config import get_cors_origins
from nodes.common.mock_drivers import mock_drivers_enabled, unavailable

# =============================================================================
# Configuration
# =============================================================================

NODE_ID = os.getenv("NODE_ID", "33")
NODE_NAME = os.getenv("NODE_NAME", "AndroidADB")
ALLOWED_CALLER = os.getenv("ALLOWED_CALLER", "node_50_transformer")
ADB_PATH = os.getenv("ADB_PATH", "adb")
LOG_LEVEL = os.getenv("LOG_LEVEL", "INFO")

logging.basicConfig(
    level=getattr(logging, LOG_LEVEL),
    format=f"[Node {NODE_ID}] %(asctime)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger(__name__)


class ADBNotAvailableError(Exception):
    """adb 二进制在本机不存在——上层应该路由到诚实标注 mock:True 的兜底,
    而不是假装命令真的发到了设备。"""
    pass


# =============================================================================
# Models
# =============================================================================

class ADBRequest(BaseModel):
    action: str = Field(..., description="ADB action to perform")
    params: Dict = Field(default={}, description="Action parameters")

class ADBResponse(BaseModel):
    success: bool
    data: Optional[Dict] = None
    error: Optional[str] = None
    device_id: Optional[str] = None
    execution_time_ms: float

class DeviceInfo(BaseModel):
    device_id: str
    status: str
    model: Optional[str] = None
    android_version: Optional[str] = None

# =============================================================================
# ADB Controller
# =============================================================================

class ADBController:
    """
    ADB Controller - Manages Android device connections and commands.
    
    Supported actions:
    - tap: Tap at coordinates
    - swipe: Swipe between coordinates
    - shell: Execute shell command
    - screenshot: Take screenshot
    - input: Input text
    - keyevent: Send key event
    """
    
    RECONNECT_INTERVAL = 5  # seconds
    
    def __init__(self, adb_path: str = "adb"):
        self.adb_path = adb_path
        self.connected_devices: List[str] = []
        self.current_device: Optional[str] = None
        self._reconnect_task: Optional[asyncio.Task] = None
        #: 宿主机上到底有没有 adb。``start()`` 定，``/health`` 如实上报 ——
        #: 不然"这个节点为什么不干活"只能靠翻日志猜。
        self.adb_available: bool = False
        self.degrade_reason: str = ""
    
    async def start(self):
        """Start ADB server and device monitoring.

        **宿主机没装 adb 不该让节点起不来。** 之前这里 ``_run_adb(["start-server"])``
        抛出的 ``ADBNotAvailableError`` 一路穿到 FastAPI 的 startup，节点直接
        ``Application startup failed. Exiting.``。

        问题在于：谁都看不出它为什么没了。启动器只知道"端口没通"，报的是"启动超时"；
        真实原因（宿主机缺一个二进制）没有任何地方说得出来。而这个节点在
        ``registry/device_node_map.yaml`` 里本来就是 ``on_demand: android_phone``
        —— 设计上就是"有安卓设备才拉起来"，那么没有 adb 时的正确姿态是**起来并
        如实说自己不可用**，而不是消失。

        起来之后 ``/health`` 会带上 ``adb_available: false`` 与 ``degrade_reason``；
        真正需要 adb 的动作仍然走已有的 ``_mock_execute()`` 诚实兜底路径
        （它会明确标 ``mock: True``），不会伪装成执行成功了。
        """
        logger.info("Starting ADB controller...")

        try:
            # Start ADB server
            await self._run_adb(["start-server"])
            # Initial device scan
            await self.refresh_devices()
        except ADBNotAvailableError as exc:
            self.adb_available = False
            self.degrade_reason = str(exc)
            logger.warning("ADB 不可用，节点以降级模式启动（需要 adb 的动作会走 mock 兜底）：%s", exc)
            return

        self.adb_available = True
        self.degrade_reason = ""

        # Start reconnect loop
        self._reconnect_task = asyncio.create_task(self._reconnect_loop())

        logger.info(f"ADB controller started. Devices: {self.connected_devices}")
    
    async def stop(self):
        """Stop ADB controller."""
        if self._reconnect_task:
            self._reconnect_task.cancel()
            try:
                await self._reconnect_task
            except asyncio.CancelledError:
                pass
        logger.info("ADB controller stopped")
    
    async def _reconnect_loop(self):
        """Background task to reconnect to devices."""
        while True:
            try:
                await asyncio.sleep(self.RECONNECT_INTERVAL)
                await self.refresh_devices()
            except asyncio.CancelledError:
                break
            except Exception as e:
                logger.error(f"Reconnect loop error: {e}")
    
    async def refresh_devices(self) -> List[str]:
        """Refresh the list of connected devices."""
        try:
            result = await self._run_adb(["devices"])
            
            devices = []
            for line in result.split("\n")[1:]:
                if "\tdevice" in line:
                    device_id = line.split("\t")[0]
                    devices.append(device_id)
            
            self.connected_devices = devices
            
            if devices and not self.current_device:
                self.current_device = devices[0]
                logger.info(f"Auto-selected device: {self.current_device}")
            
            return devices
            
        except Exception as e:
            logger.error(f"Failed to refresh devices: {e}")
            return []
    
    async def _run_adb(self, args: List[str], device: str = None) -> str:
        """Run an ADB command."""
        cmd = [self.adb_path]
        
        if device:
            cmd.extend(["-s", device])
        
        cmd.extend(args)
        
        try:
            process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE
            )
            
            stdout, stderr = await asyncio.wait_for(
                process.communicate(),
                timeout=30.0
            )
            
            if process.returncode != 0:
                error_msg = stderr.decode().strip() or stdout.decode().strip()
                raise Exception(f"ADB command failed: {error_msg}")
            
            return stdout.decode().strip()
            
        except asyncio.TimeoutError:
            raise Exception("ADB command timed out")
        except FileNotFoundError:
            # 修复:之前这里静默返回字符串 "mock_response"，调用方
            # (_tap/_swipe/_input_text/_keyevent)完全不检查这个返回值，
            # 无条件拼 {"success": True} 返回——设备可能根本没收到指令
            # (adb 都不在),调用者却拿到一个看起来完全正常的"成功"。
            # 改成抛出专门的异常,让上层路由到本文件里已经存在的、诚实
            # 标注 mock:True 的 _mock_execute() 路径(和 _screenshot 已经
            # 在用的兜底方式一致),而不是悄悄伪装成真的执行了。
            logger.warning("ADB not found (adb binary missing)")
            raise ADBNotAvailableError("adb binary not found on this host")
    
    async def execute(self, action: str, params: Dict) -> Dict:
        """Execute an ADB action."""
        device = params.get("device") or self.current_device
        
        if not device and action not in ["devices", "status"]:
            # For testing without real device
            logger.warning("No device connected, using mock mode")
            return await self._mock_execute(action, params)
        
        try:
            if action == "tap":
                return await self._tap(device, params)
            elif action == "swipe":
                return await self._swipe(device, params)
            elif action == "shell":
                return await self._shell(device, params)
            elif action == "screenshot":
                return await self._screenshot(device, params)
            elif action == "input":
                return await self._input_text(device, params)
            elif action == "keyevent":
                return await self._keyevent(device, params)
            elif action == "devices":
                return await self._get_devices()
            elif action == "status":
                return await self._get_status()
            else:
                raise ValueError(f"Unknown action: {action}")
                
        except Exception as e:
            logger.error(f"ADB action failed: {e}")
            return {"error": str(e), "success": False}
    
    async def _tap(self, device: str, params: Dict) -> Dict:
        """Tap at coordinates."""
        x = params.get("x", 0)
        y = params.get("y", 0)

        try:
            await self._run_adb(["shell", "input", "tap", str(x), str(y)], device)
        except ADBNotAvailableError:
            return await self._mock_execute("tap", params)

        return {
            "action": "tap",
            "coordinates": {"x": x, "y": y},
            "device": device,
            "success": True
        }

    async def _swipe(self, device: str, params: Dict) -> Dict:
        """Swipe between coordinates."""
        x1 = params.get("x1", 0)
        y1 = params.get("y1", 0)
        x2 = params.get("x2", 0)
        y2 = params.get("y2", 0)
        duration = params.get("duration", 300)

        try:
            await self._run_adb([
                "shell", "input", "swipe",
                str(x1), str(y1), str(x2), str(y2), str(duration)
            ], device)
        except ADBNotAvailableError:
            return await self._mock_execute("swipe", params)

        return {
            "action": "swipe",
            "from": {"x": x1, "y": y1},
            "to": {"x": x2, "y": y2},
            "duration": duration,
            "device": device,
            "success": True
        }

    async def _shell(self, device: str, params: Dict) -> Dict:
        """Execute shell command."""
        command = params.get("command", "echo 'hello'")

        # Security: Block dangerous commands
        dangerous = ["rm -rf", "mkfs", "dd if=", "reboot", "shutdown"]
        if any(d in command.lower() for d in dangerous):
            raise ValueError("Dangerous command blocked")

        try:
            result = await self._run_adb(["shell", command], device)
        except ADBNotAvailableError:
            return await self._mock_execute("shell", params)

        return {
            "action": "shell",
            "command": command,
            "output": result,
            "device": device,
            "success": True
        }
    
    async def _screenshot(self, device: str, params: Dict) -> Dict:
        """Take screenshot."""
        import tempfile

        # Create temp file
        with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as f:
            temp_path = f.name
        
        try:
            # Take screenshot on device
            await self._run_adb(["shell", "screencap", "-p", "/sdcard/screenshot.png"], device)
            
            # Pull to local
            await self._run_adb(["pull", "/sdcard/screenshot.png", temp_path], device)
            
            # Clean up device
            await self._run_adb(["shell", "rm", "/sdcard/screenshot.png"], device)
            
            return {
                "action": "screenshot",
                "format": "png",
                "path": temp_path,
                "size_bytes": os.path.getsize(temp_path),
                "device": device,
                "success": True
            }
            
        except Exception as e:
            os.unlink(temp_path)
            if isinstance(e, ADBNotAvailableError):
                return await self._mock_execute("screenshot", params)
            raise
    
    async def _input_text(self, device: str, params: Dict) -> Dict:
        """Input text."""
        text = params.get("text", "")

        # adb 把这段交给手机上的 shell:整段引起来,免得文字里的 ; & $ 被当成命令跑
        escaped = shlex.quote(text.replace(" ", "%s"))

        try:
            await self._run_adb(["shell", "input", "text", escaped], device)
        except ADBNotAvailableError:
            return await self._mock_execute("input", params)

        return {
            "action": "input",
            "text": text,
            "device": device,
            "success": True
        }

    async def _keyevent(self, device: str, params: Dict) -> Dict:
        """Send key event."""
        keycode = params.get("keycode", 4)  # Default: BACK

        try:
            await self._run_adb(["shell", "input", "keyevent", str(keycode)], device)
        except ADBNotAvailableError:
            return await self._mock_execute("keyevent", params)

        return {
            "action": "keyevent",
            "keycode": keycode,
            "device": device,
            "success": True
        }
    
    async def _get_devices(self) -> Dict:
        """Get connected devices."""
        await self.refresh_devices()
        
        return {
            "action": "devices",
            "devices": self.connected_devices,
            "current_device": self.current_device,
            "success": True
        }
    
    async def _get_status(self) -> Dict:
        """Get controller status."""
        return {
            "action": "status",
            "connected_devices": self.connected_devices,
            "current_device": self.current_device,
            "adb_path": self.adb_path,
            "success": True
        }
    
    async def _mock_execute(self, action: str, params: Dict) -> Dict:
        """没设备 / 没 adb 时走这里：只有显式打开模拟驱动才模拟，否则照实回失败（nodes/common/mock_drivers.py）。"""
        if not mock_drivers_enabled():
            return unavailable(action, self.degrade_reason or "没有连上的安卓设备(adb devices 是空的)——这一步没执行")
        logger.info(f"Mock executing: {action}")
        await asyncio.sleep(0.1)
        
        return {
            "action": action,
            "params": params,
            "mock": True,
            "device": "mock-device",
            "success": True,
            "timestamp": datetime.now().isoformat()
        }

# =============================================================================
# FastAPI Application
# =============================================================================

adb_controller: Optional[ADBController] = None

@asynccontextmanager
async def lifespan(app: FastAPI):
    """Application lifespan manager."""
    global adb_controller
    
    logger.info(f"Starting Node {NODE_ID}: {NODE_NAME}")
    logger.info(f"SECURITY: Only accepting requests from {ALLOWED_CALLER}")
    
    adb_controller = ADBController(ADB_PATH)
    await adb_controller.start()
    
    logger.info(f"Node {NODE_ID} ({NODE_NAME}) is ready")
    
    yield
    
    logger.info(f"Shutting down Node {NODE_ID}")
    await adb_controller.stop()

from nodes.common.action_gate import action_guard

from nodes.common.node_auth import install_node_auth

app = FastAPI(
    title=f"Galaxy Node {NODE_ID}: {NODE_NAME}",
    description="Android ADB Wrapper - Physical Layer Node (ISOLATED)",
    version="1.0.0",
    lifespan=lifespan
)

# HTTP 面的身份认证。权限闸回答"这个动作允许吗",这一层回答"调用方是谁"——
# 此前这个节点两个问题都没有答案。实现在 nodes.common.node_auth,
# 判定复用 core.auth(网关与 launcher 早就在用的那一套)。
install_node_auth(app, "Node_33_ADB")

# HTTP 面的动作权限闸。判定在 core.node_action_permissions,接线在
# nodes.common.action_gate —— 此前这一面一道门都没有,manifest 只对
# 统一执行器那条路生效。
_require = action_guard("Node_33_ADB")

app.add_middleware(
    CORSMiddleware,
    allow_origins=get_cors_origins(),
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# =============================================================================
# Security Middleware
# =============================================================================

@app.middleware("http")
async def check_caller(request: Request, call_next):
    """Verify that requests come from allowed callers."""
    # In production, verify the caller's identity
    # For now, we log the request
    client_host = request.client.host if request.client else "unknown"
    logger.debug(f"Request from {client_host}: {request.url.path}")
    
    response = await call_next(request)
    return response

# =============================================================================
# API Endpoints
# =============================================================================

@app.get("/health")
async def health_check():
    """Health check endpoint."""
    return {
        "status": "healthy",
        "node_id": NODE_ID,
        "node_name": NODE_NAME,
        "layer": "L3_PHYSICAL",
        "connected_devices": adb_controller.connected_devices if adb_controller else [],
        # 宿主机没装 adb 时节点仍然起得来（见 ADBController.start 的说明），
        # 但必须在这里说清楚 —— 否则外面只看到"连接的设备是空的",分不清是
        # "没插设备" 还是 "这台机器根本没有 adb"。
        "adb_available": bool(adb_controller and adb_controller.adb_available),
        "degrade_reason": (adb_controller.degrade_reason if adb_controller else "controller 未初始化"),
        "security": f"Only accessible by {ALLOWED_CALLER}"
    }

@app.post("/execute", response_model=ADBResponse)
async def execute_action(request: ADBRequest):
    """Execute an ADB action."""
    _require(str(getattr(request, "action", "") or ""))
    start_time = datetime.now()
    
    try:
        result = await adb_controller.execute(request.action, request.params)
        
        execution_time = (datetime.now() - start_time).total_seconds() * 1000
        
        return ADBResponse(
            success=result.get("success", True),
            data=result,
            device_id=result.get("device"),
            execution_time_ms=execution_time
        )
        
    except Exception as e:
        logger.debug("Fallback triggered: %s", e)
        execution_time = (datetime.now() - start_time).total_seconds() * 1000
        return ADBResponse(
            success=False,
            error=str(e),
            execution_time_ms=execution_time
        )

# 每个动作各有一条路由:目录(nodes__list)照路由列动作和参数,只有一条 /execute 的话,模型看不出它会点、会滑。

class _OnDevice(BaseModel):
    device: Optional[str] = Field(default=None, description="设备序列号,不给就用当前那台")

class TapRequest(_OnDevice):
    x: int
    y: int

class SwipeRequest(_OnDevice):
    x1: int
    y1: int
    x2: int
    y2: int
    duration: int = Field(default=300, description="毫秒")

class InputRequest(_OnDevice):
    text: str

class KeyeventRequest(_OnDevice):
    keycode: str = Field(..., description="如 KEYCODE_BACK 或 4")

class ShellRequest(_OnDevice):
    command: str

async def _act(action: str, body: BaseModel) -> Dict:
    return await adb_controller.execute(action, body.model_dump(exclude_none=True))

@app.post("/tap")
async def tap(body: TapRequest):
    """点一下屏幕"""
    _require("tap")
    return await _act("tap", body)

@app.post("/swipe")
async def swipe(body: SwipeRequest):
    """从一点滑到另一点"""
    _require("swipe")
    return await _act("swipe", body)

@app.post("/input")
async def input_text(body: InputRequest):
    """往当前输入框里打字"""
    _require("input")
    return await _act("input", body)

@app.post("/keyevent")
async def keyevent(body: KeyeventRequest):
    """按一个系统键"""
    _require("keyevent")
    return await _act("keyevent", body)

@app.post("/shell")
async def shell(body: ShellRequest):
    """在手机上跑一条 shell 命令"""
    _require("shell")
    return await _act("shell", body)

@app.post("/screenshot")
async def screenshot(body: _OnDevice):
    """截屏,存成本机的一个 png 文件"""
    _require("screenshot")
    return await _act("screenshot", body)

@app.get("/devices")
async def get_devices():
    """Get connected devices."""
    _require("devices")
    return await adb_controller.execute("devices", {})

@app.get("/")
async def root():
    """Root endpoint."""
    return {
        "node_id": NODE_ID,
        "node_name": NODE_NAME,
        "layer": "L3_PHYSICAL",
        "status": "running",
        "security_notice": "This node is ISOLATED. Only Node 50 can access it.",
        "supported_actions": [
            "tap", "swipe", "shell", "screenshot",
            "input", "keyevent", "devices", "status"
        ]
    }

# =============================================================================
# Main Entry Point
# =============================================================================

if __name__ == "__main__":
    uvicorn.run(
        "main:app",
        host="0.0.0.0",
        port=8033,
        reload=False,
        log_level=LOG_LEVEL.lower()
    )
