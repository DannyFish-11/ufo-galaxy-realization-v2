"""
core/adapters/mqtt_adapter.py — MQTT 传输适配器

Migrated from nodes/Node_41_MQTT/main.py

主题约定(一台设备两个):
- ``galaxy/<device_id>/up``:设备往上发(中心订阅 ``galaxy/+/up``)
- ``galaxy/<device_id>/down``:中心往下发(设备订阅自己的)

内容都是 AIP v3 帧(JSON)。broker 是大家共用的,谁都能往 up 上发,所以每一帧都要带凭证。
"""

import asyncio
import json
import logging
import os
from typing import Any, Dict, Optional, Set

from core.aip_transport import TransportAdapter

logger = logging.getLogger("Galaxy.Adapter.MQTT")

# 尝试导入 paho-mqtt
try:
    import paho.mqtt.client as mqtt

    MQTT_AVAILABLE = True
except ImportError:
    MQTT_AVAILABLE = False
    logger.warning("paho-mqtt not installed, MQTT adapter disabled")

UP_TOPIC = "galaxy/+/up"


def down_topic(target: str) -> str:
    """``target`` 是设备号就发到它的 down 主题;带 ``/`` 的本来就是主题,原样用。"""
    return target if "/" in target else f"galaxy/{target}/down"


class MQTTAdapter(TransportAdapter):
    """MQTT 传输适配器。

    Migrated from Node_41_MQTT. Provides MQTT pub/sub transport.
    """

    @property
    def transport_type(self) -> str:
        return "mqtt"

    def __init__(self) -> None:
        self._client: Optional[Any] = None
        self._connected = False
        self._subscriptions: Dict[str, int] = {UP_TOPIC: 1}
        self._heard: Set[str] = set()  # 从 MQTT 上说过话、认过人的设备
        self._tasks: set = set()
        try:
            self._loop: Optional[asyncio.AbstractEventLoop] = asyncio.get_running_loop()
        except RuntimeError:
            self._loop = None  # 不在事件循环里建的:只发不收
        self._broker = os.getenv("MQTT_BROKER", "localhost")
        self._port = int(os.getenv("MQTT_PORT", "1883"))
        self._username = os.getenv("MQTT_USERNAME", "")
        self._password = os.getenv("MQTT_PASSWORD", "")

        if MQTT_AVAILABLE:
            self._setup_client()

    def _setup_client(self) -> None:
        """Setup MQTT client"""
        self._client = mqtt.Client(mqtt.CallbackAPIVersion.VERSION2)
        if self._username:
            self._client.username_pw_set(self._username, self._password)
        self._client.on_connect = self._on_connect
        self._client.on_disconnect = self._on_disconnect
        self._client.on_message = self._on_message
        # 修复:原来只建客户端、挂回调,从不 connect/loop_start——_on_connect
        # 永不触发,_connected 恒 False,send() 永远报 "MQTT not connected",
        # 整个适配器名存实亡。connect_async + loop_start 非阻塞、断线自动重连,
        # broker 不在也只是后台静默重试(优雅降级,不炸初始化)。
        try:
            self._client.connect_async(self._broker, self._port)
            self._client.loop_start()
        except Exception as exc:  # noqa: BLE001
            logger.warning("MQTT connect_async 失败(适配器降级不可用): %s", exc)

    # 回调签名按 CallbackAPIVersion.VERSION2(五个参数)。少一个,paho 在自己的线程里抛 TypeError、
    # ``_connected`` 永远是 False —— 这个适配器此前从没连上过。
    def _on_connect(self, client, userdata, flags, rc, properties=None):
        self._connected = rc == 0
        if not self._connected:
            logger.warning("MQTT broker refused the connection: %s", rc)
            return
        for topic, qos in self._subscriptions.items():
            self._client.subscribe(topic, qos)

    def _on_disconnect(self, client, userdata, flags, rc, properties=None):
        self._connected = False

    def _on_message(self, client, userdata, msg) -> None:
        """paho 的网络线程里来的:搬回事件循环处理。"""
        if self._loop is not None and not self._loop.is_closed():
            self._loop.call_soon_threadsafe(self._receive, bytes(msg.payload), str(msg.topic))

    def _receive(self, payload: bytes, topic: str) -> None:
        try:
            message = json.loads(payload.decode("utf-8"))
        except ValueError as exc:
            logger.debug("MQTT payload on %s is not JSON: %s", topic, exc)
            return
        device_id = self._sender(message) if isinstance(message, dict) else None
        if not device_id or topic != f"galaxy/{device_id}/up":
            logger.warning("MQTT frame without a valid credential ignored: topic=%s", topic)
            return
        self._heard.add(device_id)
        task = asyncio.get_running_loop().create_task(self._answer(device_id, message))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _answer(self, device_id: str, message: Dict[str, Any]) -> None:
        response = await self._deliver(device_id, message)
        if response is not None:
            await self.send(response, device_id)

    async def drop_peer(self, device_id: str) -> None:
        self._heard.discard(device_id)

    async def send(self, message: Dict[str, Any], target: str) -> Dict[str, Any]:
        """Publish message to MQTT topic"""
        if not MQTT_AVAILABLE or not self._connected:
            return {"success": False, "error": "MQTT not connected"}

        try:
            payload = (
                json.dumps(message, ensure_ascii=False, default=str) if isinstance(message, dict) else str(message)
            )
            result = self._client.publish(down_topic(target), payload, qos=1)
            return {"success": result.rc == 0, "via": "mqtt"}
        except Exception as e:
            logger.warning("MQTT publish failed: %s", e)
            return {"success": False, "error": str(e)}

    async def is_available(self, target: str) -> bool:
        """连着 broker 不等于对方在听:只有从 MQTT 上来过的设备(或直接给主题的)才算能到。"""
        return self._connected and ("/" in target or target in self._heard)

    async def close(self) -> None:
        if self._client:
            self._client.loop_stop()
            self._client.disconnect()
            self._connected = False
