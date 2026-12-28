"""
Node 109 - ProactiveSensing (主动感知节点)
提供环境感知、事件检测和主动信息收集能力
"""
import os
import sys
import json
import asyncio
import logging
from datetime import datetime, timedelta
from typing import Dict, List, Optional, Any, Callable, Set
from dataclasses import dataclass, field, asdict
from enum import Enum
from fastapi import FastAPI, HTTPException, BackgroundTasks
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
import threading

# 本节点自带 core/ 正规包,而启动器起节点时 cwd 就是节点目录 → sys.path[0] 是节点
# 目录 → 裸 `core` 会命中节点自己的包,仓库根的 core.* 全部解析不开。必须在任何
# core.* 导入之前把顺序摆正。详见 nodes/common/import_path.py 与
# tests/test_node_local_module_shadowing.py。
from nodes.common.import_path import ensure_repo_root_precedes_node_dir

ensure_repo_root_precedes_node_dir(__file__)

from nodes.common.cors_config import get_cors_origins

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger(__name__)

from nodes.common.node_auth import install_node_auth

app = FastAPI(title="Node 109 - ProactiveSensing", version="2.0.0")
app.add_middleware(CORSMiddleware, allow_origins=get_cors_origins(), allow_credentials=True, allow_methods=["*"], allow_headers=["*"])

# HTTP 面的身份认证。此前这个节点的 HTTP 面没有任何认证,且绑 0.0.0.0。
# 实现在 nodes.common.node_auth,判定复用 core.auth(网关与 launcher 早就在用)。
install_node_auth(app, "Node_109_ProactiveSensing")


class SensorType(str, Enum):
    """传感器类型"""
    SYSTEM = "system"           # 系统状态
    NETWORK = "network"         # 网络状态
    USER = "user"               # 用户行为
    ENVIRONMENT = "environment" # 环境变化
    DEVICE = "device"           # 设备状态
    APPLICATION = "application" # 应用状态
    CUSTOM = "custom"           # 自定义


class EventPriority(str, Enum):
    """事件优先级"""
    CRITICAL = "critical"
    HIGH = "high"
    MEDIUM = "medium"
    LOW = "low"
    INFO = "info"


class SensingMode(str, Enum):
    """感知模式"""
    PASSIVE = "passive"     # 被动监听
    ACTIVE = "active"       # 主动探测
    REACTIVE = "reactive"   # 响应式
    PREDICTIVE = "predictive"  # 预测式


@dataclass
class Sensor:
    """传感器定义"""
    sensor_id: str
    sensor_type: SensorType
    name: str
    description: str
    polling_interval: float  # 秒
    enabled: bool = True
    last_reading: Optional[Dict] = None
    last_read_time: Optional[datetime] = None
    error_count: int = 0


@dataclass
class SensorReading:
    """传感器读数"""
    sensor_id: str
    value: Any
    unit: Optional[str]
    quality: float  # 0-1 数据质量
    timestamp: datetime = field(default_factory=datetime.now)
    metadata: Dict[str, Any] = field(default_factory=dict)


@dataclass
class DetectedEvent:
    """检测到的事件"""
    event_id: str
    event_type: str
    source: str
    priority: EventPriority
    description: str
    data: Dict[str, Any]
    timestamp: datetime = field(default_factory=datetime.now)
    acknowledged: bool = False
    handled: bool = False


@dataclass
class SensingRule:
    """感知规则"""
    rule_id: str
    name: str
    condition: str  # 条件表达式
    action: str     # 触发动作
    sensors: List[str]  # 关联的传感器
    enabled: bool = True
    trigger_count: int = 0
    last_triggered: Optional[datetime] = None


class ProactiveSensingEngine:
    """主动感知引擎"""
    
    def __init__(self):
        self.sensors: Dict[str, Sensor] = {}
        self.readings: List[SensorReading] = []
        self.events: List[DetectedEvent] = []
        self.rules: Dict[str, SensingRule] = {}
        self.mode = SensingMode.PASSIVE
        self.is_running = False
        self._lock = threading.Lock()
        self._event_handlers: Dict[str, List[Callable]] = {}
        self._initialize_default_sensors()
    
    def _initialize_default_sensors(self):
        """初始化默认传感器"""
        default_sensors = [
            Sensor("sys_cpu", SensorType.SYSTEM, "CPU Monitor", "监控CPU使用率", 5.0),
            Sensor("sys_memory", SensorType.SYSTEM, "Memory Monitor", "监控内存使用", 5.0),
            Sensor("sys_disk", SensorType.SYSTEM, "Disk Monitor", "监控磁盘使用", 30.0),
            Sensor("net_connectivity", SensorType.NETWORK, "Network Connectivity", "网络连接状态", 10.0),
            Sensor("net_latency", SensorType.NETWORK, "Network Latency", "网络延迟", 15.0),
            Sensor("user_activity", SensorType.USER, "User Activity", "用户活动检测", 1.0),
            Sensor("env_time", SensorType.ENVIRONMENT, "Time Sensor", "时间感知", 60.0),
            Sensor("device_status", SensorType.DEVICE, "Device Status", "设备状态", 30.0),
        ]
        for sensor in default_sensors:
            self.sensors[sensor.sensor_id] = sensor
    
    def register_sensor(self, sensor: Sensor) -> bool:
        """注册新传感器"""
        with self._lock:
            if sensor.sensor_id in self.sensors:
                return False
            self.sensors[sensor.sensor_id] = sensor
            logger.info(f"Registered sensor: {sensor.sensor_id}")
            return True
    
    def unregister_sensor(self, sensor_id: str) -> bool:
        """注销传感器"""
        with self._lock:
            if sensor_id not in self.sensors:
                return False
            del self.sensors[sensor_id]
            logger.info(f"Unregistered sensor: {sensor_id}")
            return True
    
    async def read_sensor(self, sensor_id: str) -> Optional[SensorReading]:
        """读取传感器数据"""
        if sensor_id not in self.sensors:
            return None
        
        sensor = self.sensors[sensor_id]
        if not sensor.enabled:
            return None
        
        try:
            # 根据传感器类型获取数据
            value, unit, quality = await self._get_sensor_value(sensor)
            
            reading = SensorReading(
                sensor_id=sensor_id,
                value=value,
                unit=unit,
                quality=quality,
                metadata={"sensor_type": sensor.sensor_type.value}
            )
            
            # 更新传感器状态
            sensor.last_reading = {"value": value, "unit": unit}
            sensor.last_read_time = datetime.now()
            
            # 保存读数
            self.readings.append(reading)
            if len(self.readings) > 10000:
                self.readings = self.readings[-5000:]
            
            # 检查规则
            await self._check_rules(reading)
            
            return reading
            
        except Exception as e:
            logger.debug("Fallback triggered: %s", e)
            sensor.error_count += 1
            logger.error(f"Error reading sensor {sensor_id}: {e}")
            return None
    
    async def _get_sensor_value(self, sensor: Sensor) -> tuple:
        """获取传感器值"""
        if sensor.sensor_type == SensorType.SYSTEM:
            return await self._read_system_sensor(sensor)
        elif sensor.sensor_type == SensorType.NETWORK:
            return await self._read_network_sensor(sensor)
        elif sensor.sensor_type == SensorType.USER:
            return await self._read_user_sensor(sensor)
        elif sensor.sensor_type == SensorType.ENVIRONMENT:
            return await self._read_environment_sensor(sensor)
        elif sensor.sensor_type == SensorType.DEVICE:
            return await self._read_device_sensor(sensor)
        else:
            return (None, None, 0.0)
    
    async def _read_system_sensor(self, sensor: Sensor) -> tuple:
        """读取系统传感器"""
        try:
            import psutil
            if sensor.sensor_id == "sys_cpu":
                value = psutil.cpu_percent(interval=0.1)
                return (value, "%", 1.0)
            elif sensor.sensor_id == "sys_memory":
                mem = psutil.virtual_memory()
                return (mem.percent, "%", 1.0)
            elif sensor.sensor_id == "sys_disk":
                disk = psutil.disk_usage('/')
                return (disk.percent, "%", 1.0)
        except ImportError:
            pass
        
        # 读不到(没装 psutil):照实是「不知道」—— 值为 None、置信度 0,与本文件别处的约定一致。
        # 此前这里回 10~80 之间的随机数、置信度 0.8,规则引擎和智能体拿它当真负载(第 9 轮)。
        # 只有显式打开模拟驱动(nodes/common/mock_drivers.py)才模拟。
        from nodes.common.mock_drivers import mock_drivers_enabled

        if not mock_drivers_enabled():
            return (None, "%", 0.0)
        import random
        if sensor.sensor_id == "sys_cpu":
            return (random.uniform(10, 80), "%", 0.8)
        elif sensor.sensor_id == "sys_memory":
            return (random.uniform(30, 70), "%", 0.8)
        elif sensor.sensor_id == "sys_disk":
            return (random.uniform(20, 60), "%", 0.8)
        return (0, None, 0.5)
    
    async def _read_network_sensor(self, sensor: Sensor) -> tuple:
        """读取网络传感器。

        修复:net_connectivity 之前无条件返回 (True, "bool", 1.0)——不管网络
        实际通不通，永远自信地报"已连接"。net_latency 也是纯 random，不是
        真实测量。这里换成真实的 TCP 连接探测(连一个常年在线的公网地址，
        量出真实耗时)，测不通时老实报 False/低置信度，而不是硬编码乐观值。
        """
        import socket
        import time as _time

        def _probe(host: str, port: int, timeout: float = 2.0) -> Optional[float]:
            start = _time.monotonic()
            try:
                with socket.create_connection((host, port), timeout=timeout):
                    return (_time.monotonic() - start) * 1000.0
            except OSError:
                return None

        latency_ms = await asyncio.to_thread(_probe, "1.1.1.1", 443)
        if sensor.sensor_id == "net_connectivity":
            return (latency_ms is not None, "bool", 0.95)
        elif sensor.sensor_id == "net_latency":
            if latency_ms is not None:
                return (latency_ms, "ms", 0.9)
            return (None, "ms", 0.1)
        return (None, None, 0.5)

    async def _read_user_sensor(self, sensor: Sensor) -> tuple:
        """读取用户传感器。

        修复:之前不管平台/环境,一律 random.choice(["idle","active","busy"])——
        一个"主动感知"节点的用户活动信号,如果永远是随机噪声，下游任何基于
        它做的决策(比如"用户很忙,先不打扰")都是在赌硬币,而返回的置信度
        (0.7)却显得像是有真实依据。这里换成真实的系统级"距上次键盘/鼠标
        输入过了多久"(Windows 上用 ctypes 标准库的 GetLastInputInfo,不需要
        额外依赖)；拿不到真实信号的平台上老实返回 "unknown" + 低置信度，
        不再编造一个自信的假状态。
        """
        idle_seconds = await asyncio.to_thread(self._get_system_idle_seconds)
        if idle_seconds is None:
            return ("unknown", "status", 0.1)
        if idle_seconds < 30:
            return ("active", "status", 0.9)
        if idle_seconds < 300:
            return ("idle", "status", 0.8)
        return ("away", "status", 0.85)

    @staticmethod
    def _get_system_idle_seconds() -> Optional[float]:
        """尽力获取系统级用户闲置秒数;拿不到就返回 None,不假装有信号。"""
        if sys.platform != "win32":
            return None
        try:
            import ctypes

            class _LASTINPUTINFO(ctypes.Structure):
                _fields_ = [("cbSize", ctypes.c_uint), ("dwTime", ctypes.c_uint)]

            info = _LASTINPUTINFO()
            info.cbSize = ctypes.sizeof(_LASTINPUTINFO)
            if not ctypes.windll.user32.GetLastInputInfo(ctypes.byref(info)):
                return None
            millis = ctypes.windll.kernel32.GetTickCount() - info.dwTime
            return max(0.0, millis / 1000.0)
        except Exception:
            return None
    
    async def _read_environment_sensor(self, sensor: Sensor) -> tuple:
        """读取环境传感器"""
        if sensor.sensor_id == "env_time":
            now = datetime.now()
            return ({
                "hour": now.hour,
                "minute": now.minute,
                "day_of_week": now.weekday(),
                "is_business_hours": 9 <= now.hour <= 18
            }, "time_info", 1.0)
        return (None, None, 0.5)
    
    async def _read_device_sensor(self, sensor: Sensor) -> tuple:
        """读取设备传感器"""
        return ({"status": "online", "health": "good"}, "device_info", 0.8)
    
    def add_rule(self, rule: SensingRule) -> bool:
        """添加感知规则"""
        with self._lock:
            if rule.rule_id in self.rules:
                return False
            self.rules[rule.rule_id] = rule
            logger.info(f"Added sensing rule: {rule.rule_id}")
            return True
    
    def remove_rule(self, rule_id: str) -> bool:
        """移除感知规则"""
        with self._lock:
            if rule_id not in self.rules:
                return False
            del self.rules[rule_id]
            return True
    
    async def _check_rules(self, reading: SensorReading):
        """检查规则是否触发"""
        for rule in self.rules.values():
            if not rule.enabled:
                continue
            if reading.sensor_id not in rule.sensors:
                continue
            
            try:
                # 简化的条件评估
                triggered = self._evaluate_condition(rule.condition, reading)
                if triggered:
                    await self._trigger_rule(rule, reading)
            except Exception as e:
                logger.error(f"Error checking rule {rule.rule_id}: {e}")
    
    def _evaluate_condition(self, condition: str, reading: SensorReading) -> bool:
        """评估条件"""
        # 简化的条件评估
        value = reading.value
        if isinstance(value, (int, float)):
            if ">" in condition:
                threshold = float(condition.split(">")[1].strip())
                return value > threshold
            elif "<" in condition:
                threshold = float(condition.split("<")[1].strip())
                return value < threshold
        return False
    
    async def _trigger_rule(self, rule: SensingRule, reading: SensorReading):
        """触发规则"""
        rule.trigger_count += 1
        rule.last_triggered = datetime.now()
        
        event = DetectedEvent(
            event_id=f"evt_{datetime.now().strftime('%Y%m%d%H%M%S%f')}",
            event_type=f"rule_triggered:{rule.rule_id}",
            source=reading.sensor_id,
            priority=EventPriority.MEDIUM,
            description=f"Rule '{rule.name}' triggered by sensor {reading.sensor_id}",
            data={
                "rule_id": rule.rule_id,
                "sensor_value": reading.value,
                "condition": rule.condition
            }
        )
        
        await self.emit_event(event)
    
    async def emit_event(self, event: DetectedEvent):
        """发出事件"""
        self.events.append(event)
        if len(self.events) > 1000:
            self.events = self.events[-500:]
        
        logger.info(f"Event detected: {event.event_type} from {event.source}")
        
        # 调用事件处理器。用副本:.get 返回的是注册表里的【实际列表】,直接 extend 会把
        # 通配 "*" 处理器永久追加进该事件类型的列表 → 每次 emit 都增长并重复调用。
        handlers = list(self._event_handlers.get(event.event_type, []))
        handlers.extend(self._event_handlers.get("*", []))
        for handler in handlers:
            try:
                await handler(event)
            except Exception as e:
                logger.error(f"Error in event handler: {e}")
    
    def register_event_handler(self, event_type: str, handler: Callable):
        """注册事件处理器"""
        if event_type not in self._event_handlers:
            self._event_handlers[event_type] = []
        self._event_handlers[event_type].append(handler)
    
    async def start_sensing(self):
        """启动感知循环"""
        self.is_running = True
        self.mode = SensingMode.ACTIVE
        logger.info("Proactive sensing started")
        
        while self.is_running:
            for sensor_id, sensor in list(self.sensors.items()):
                if sensor.enabled:
                    # 检查是否到了轮询时间
                    if sensor.last_read_time is None or \
                       (datetime.now() - sensor.last_read_time).total_seconds() >= sensor.polling_interval:
                        await self.read_sensor(sensor_id)
            
            await asyncio.sleep(1)
    
    def stop_sensing(self):
        """停止感知循环"""
        self.is_running = False
        self.mode = SensingMode.PASSIVE
        logger.info("Proactive sensing stopped")
    
    def get_status(self) -> Dict[str, Any]:
        """获取感知引擎状态"""
        return {
            "mode": self.mode.value,
            "is_running": self.is_running,
            "sensor_count": len(self.sensors),
            "active_sensors": sum(1 for s in self.sensors.values() if s.enabled),
            "rule_count": len(self.rules),
            "event_count": len(self.events),
            "reading_count": len(self.readings)
        }
    
    def get_recent_events(self, limit: int = 50, priority: Optional[EventPriority] = None) -> List[DetectedEvent]:
        """获取最近的事件"""
        events = self.events
        if priority:
            events = [e for e in events if e.priority == priority]
        return events[-limit:]
    
    def acknowledge_event(self, event_id: str) -> bool:
        """确认事件"""
        for event in self.events:
            if event.event_id == event_id:
                event.acknowledged = True
                return True
        return False


# 全局实例
sensing_engine = ProactiveSensingEngine()


# API 模型
class RegisterSensorRequest(BaseModel):
    sensor_id: str
    sensor_type: str
    name: str
    description: str
    polling_interval: float = 10.0

class AddRuleRequest(BaseModel):
    rule_id: str
    name: str
    condition: str
    action: str
    sensors: List[str]

class EmitEventRequest(BaseModel):
    event_type: str
    source: str
    priority: str = "medium"
    description: str
    data: Dict[str, Any] = {}


# API 端点
@app.get("/health")
async def health_check():
    return {"status": "healthy", "node": "Node_109_ProactiveSensing"}

@app.get("/status")
async def get_status():
    return sensing_engine.get_status()

@app.get("/sensors")
async def list_sensors():
    return {sid: asdict(s) for sid, s in sensing_engine.sensors.items()}

@app.post("/sensors")
async def register_sensor(request: RegisterSensorRequest):
    sensor = Sensor(
        sensor_id=request.sensor_id,
        sensor_type=SensorType(request.sensor_type),
        name=request.name,
        description=request.description,
        polling_interval=request.polling_interval
    )
    success = sensing_engine.register_sensor(sensor)
    return {"success": success}

@app.delete("/sensors/{sensor_id}")
async def unregister_sensor(sensor_id: str):
    if not sensing_engine.unregister_sensor(sensor_id):
        raise HTTPException(status_code=404, detail="Sensor not found")
    return {"success": True}

@app.get("/sensors/{sensor_id}/read")
async def read_sensor(sensor_id: str):
    reading = await sensing_engine.read_sensor(sensor_id)
    if reading:
        return asdict(reading)
    raise HTTPException(status_code=404, detail="Sensor not found or disabled")

@app.post("/rules")
async def add_rule(request: AddRuleRequest):
    rule = SensingRule(
        rule_id=request.rule_id,
        name=request.name,
        condition=request.condition,
        action=request.action,
        sensors=request.sensors
    )
    success = sensing_engine.add_rule(rule)
    return {"success": success}

@app.delete("/rules/{rule_id}")
async def remove_rule(rule_id: str):
    if not sensing_engine.remove_rule(rule_id):
        raise HTTPException(status_code=404, detail="Rule not found")
    return {"success": True}

@app.get("/rules")
async def list_rules():
    return {rid: asdict(r) for rid, r in sensing_engine.rules.items()}

@app.get("/events")
async def get_events(limit: int = 50, priority: Optional[str] = None):
    p = EventPriority(priority) if priority else None
    events = sensing_engine.get_recent_events(limit, p)
    return [asdict(e) for e in events]

@app.post("/events")
async def emit_event(request: EmitEventRequest):
    event = DetectedEvent(
        event_id=f"evt_{datetime.now().strftime('%Y%m%d%H%M%S%f')}",
        event_type=request.event_type,
        source=request.source,
        priority=EventPriority(request.priority),
        description=request.description,
        data=request.data
    )
    await sensing_engine.emit_event(event)
    return {"event_id": event.event_id}

@app.post("/events/{event_id}/acknowledge")
async def acknowledge_event(event_id: str):
    if not sensing_engine.acknowledge_event(event_id):
        raise HTTPException(status_code=404, detail=f"没有这个事件:{event_id}")
    return {"success": True}

@app.post("/start")
async def start_sensing(background_tasks: BackgroundTasks):
    if not sensing_engine.is_running:
        background_tasks.add_task(sensing_engine.start_sensing)
        return {"status": "started"}
    return {"status": "already_running"}

@app.post("/stop")
async def stop_sensing():
    sensing_engine.stop_sensing()
    return {"status": "stopped"}




class MCPCallRequest(BaseModel):
    tool: str
    params: dict = {}

@app.post("/mcp/call")
async def mcp_call(request: MCPCallRequest):
    """MCP tool call dispatcher"""
    if request.tool == "health":
        return {"success": True, "tool": request.tool, "result": {"status": "healthy", "node": "Node_109_ProactiveSensing"}}
    raise HTTPException(status_code=404, detail=f"Unknown tool: {request.tool}")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8109)
