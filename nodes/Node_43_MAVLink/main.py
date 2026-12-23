"""
Node 43: MAVLink - 无人机通信协议
"""

import logging  # auto: ensure module logger is defined
logger = logging.getLogger(__name__)

import time
import asyncio
from datetime import datetime
from typing import Optional
from fastapi import FastAPI, HTTPException
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from nodes.common.cors_config import get_cors_origins

from nodes.common.node_auth import install_node_auth

app = FastAPI(title="Node 43 - MAVLink", version="2.0.0")
app.add_middleware(CORSMiddleware, allow_origins=get_cors_origins(), allow_credentials=True, allow_methods=["*"], allow_headers=["*"])

# HTTP 面的身份认证。此前这个节点的 HTTP 面没有任何认证,且绑 0.0.0.0。
# 实现在 nodes.common.node_auth,判定复用 core.auth(网关与 launcher 早就在用)。
install_node_auth(app, "Node_43_MAVLink")

pymavlink = None
try:
    from pymavlink import mavutil
    pymavlink = mavutil
except ImportError:
    pass

connections = {}

class ConnectRequest(BaseModel):
    connection_string: str
    baud: int = 57600

class CommandRequest(BaseModel):
    connection_id: str
    command: str
    params: Optional[dict] = None

@app.get("/health")
async def health():
    return {"status": "healthy" if pymavlink else "degraded", "node_id": "43", "name": "MAVLink", "pymavlink_available": pymavlink is not None, "active_connections": len(connections), "timestamp": datetime.now().isoformat()}

@app.post("/connect")
async def connect(request: ConnectRequest):
    if not pymavlink:
        return {"success": False, "error": "pymavlink not installed. Run: pip install pymavlink"}
    
    try:
        def _open_connection():
            c = pymavlink.mavlink_connection(request.connection_string, baud=request.baud)
            if c.wait_heartbeat(timeout=10) is None:  # blocks up to 10s
                c.close()
                raise TimeoutError(f"{request.connection_string} 上 10 秒没收到飞控的心跳,没连上")
            return c

        conn = await asyncio.to_thread(_open_connection)

        conn_id = f"mav_{len(connections)}"
        connections[conn_id] = conn
        
        return {"success": True, "connection_id": conn_id, "system_id": conn.target_system, "component_id": conn.target_component}
    except Exception as e:
        return {"success": False, "error": str(e)}

@app.post("/disconnect")
async def disconnect(connection_id: str):
    if connection_id in connections:
        try:
            connections[connection_id].close()
            del connections[connection_id]
            return {"success": True}
        except Exception as exc:
            logger.warning("Exception suppressed: %s", exc)
    return {"success": False, "error": "Connection not found"}

async def _command(conn, command: int, *args: float) -> dict:
    """发一条指令并等飞控答复。只有飞控说接受了才算做到;不答复、拒绝都照实说。"""

    def _send_and_wait():
        padded = [*args, *([0] * (7 - len(args)))]
        conn.mav.command_long_send(conn.target_system, conn.target_component, command, 0, *padded)
        deadline = time.monotonic() + 5
        while (left := deadline - time.monotonic()) > 0:
            ack = conn.recv_match(type="COMMAND_ACK", blocking=True, timeout=left)
            if ack is not None and ack.command == command:
                return ack.result
        return None

    result = await asyncio.to_thread(_send_and_wait)
    if result is None:
        return {"success": False, "error": "指令发了,5 秒内飞控没有答复,不确定有没有执行"}
    if result != pymavlink.mavlink.MAV_RESULT_ACCEPTED:
        name = pymavlink.mavlink.enums["MAV_RESULT"].get(result)
        return {"success": False, "error": f"飞控没有接受:{name.name if name else result}"}
    return {"success": True}

@app.post("/arm")
async def arm(connection_id: str):
    if connection_id not in connections:
        return {"success": False, "error": "Connection not found"}
    
    try:
        conn = connections[connection_id]
        return await _command(conn, pymavlink.mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 1)
    except Exception as e:
        return {"success": False, "error": str(e)}

@app.post("/disarm")
async def disarm(connection_id: str):
    if connection_id not in connections:
        return {"success": False, "error": "Connection not found"}
    
    try:
        conn = connections[connection_id]
        return await _command(conn, pymavlink.mavlink.MAV_CMD_COMPONENT_ARM_DISARM, 0)
    except Exception as e:
        return {"success": False, "error": str(e)}

@app.post("/takeoff")
async def takeoff(connection_id: str, altitude: float = 10.0):
    if connection_id not in connections:
        return {"success": False, "error": "Connection not found"}
    
    try:
        conn = connections[connection_id]
        return await _command(conn, pymavlink.mavlink.MAV_CMD_NAV_TAKEOFF, 0, 0, 0, 0, 0, 0, altitude)
    except Exception as e:
        return {"success": False, "error": str(e)}

@app.get("/telemetry/{connection_id}")
async def get_telemetry(connection_id: str):
    if connection_id not in connections:
        return {"success": False, "error": "Connection not found"}
    
    try:
        conn = connections[connection_id]

        def _read_telemetry():
            # Three blocking recv_match calls (up to 5s each) — run off the loop.
            position = attitude = battery = None
            m = conn.recv_match(type='GLOBAL_POSITION_INT', blocking=True, timeout=5)
            if m:
                position = {"lat": m.lat / 1e7, "lon": m.lon / 1e7, "alt": m.alt / 1000, "relative_alt": m.relative_alt / 1000}
            m = conn.recv_match(type='ATTITUDE', blocking=True, timeout=5)
            if m:
                attitude = {"roll": m.roll, "pitch": m.pitch, "yaw": m.yaw}
            m = conn.recv_match(type='SYS_STATUS', blocking=True, timeout=5)
            if m:
                battery = {"voltage": m.voltage_battery / 1000, "current": m.current_battery / 100, "remaining": m.battery_remaining}
            return position, attitude, battery

        position, attitude, battery = await asyncio.to_thread(_read_telemetry)
        return {"success": True, "position": position, "attitude": attitude, "battery": battery}
    except Exception as e:
        return {"success": False, "error": str(e)}

@app.post("/mcp/call")
async def mcp_call(request: dict):
    tool = request.get("tool", "")
    params = request.get("params", {})
    if tool == "connect": return await connect(ConnectRequest(**params))
    elif tool == "disconnect": return await disconnect(params.get("connection_id", ""))
    elif tool == "arm": return await arm(params.get("connection_id", ""))
    elif tool == "disarm": return await disarm(params.get("connection_id", ""))
    elif tool == "takeoff": return await takeoff(params.get("connection_id", ""), params.get("altitude", 10.0))
    elif tool == "telemetry": return await get_telemetry(params.get("connection_id", ""))
    raise HTTPException(status_code=400, detail=f"Unknown tool: {tool}")

if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="0.0.0.0", port=8043)
