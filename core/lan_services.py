"""core/lan_services.py — 局域网里的广播 → 是什么设备、Home Assistant 用哪个集成接它。**只有这一张表。**

扫描端(:mod:`core.lan_discovery`)浏览哪些 mDNS 类型,接入端(``core/device_onboarding/join_paths.py``)认得哪些,
都从这里取。原先是两份名单:接入端会接 Hue、Shelly、米家、WLED……,扫描端却没在听它们的广播,会接也扫不到。
**加一种设备 = 在表里加一行。** 服务类型以 Home Assistant 自己的 zeroconf / ssdp 清单为准。

电脑的那几类广播在 :mod:`core.lan_computers`:一台机器同时发好几条,要另外合并、猜平台。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import List, Mapping, Optional, Tuple

from core.lan_computers import COMPUTER_SERVICE_TYPES

#: Home Assistant 自己的广播
HOME_ASSISTANT = "_home-assistant._tcp"


@dataclass(frozen=True)
class LanService:
    #: mDNS 服务类型(不带 ``.local.``);SSDP 的是设备类型里的那个词
    service: str
    #: 给人看的一句「这是什么」
    label: str
    #: 交给 taxonomy.classify_type 的类型词
    kind: str = "iot"
    #: 能接它的 HA 集成,最合适的在前
    ha: Tuple[str, ...] = ()


#: 同一台设备常同时发好几种广播(电视:投屏 + AirPlay + DLNA)。**排在前面的更能说明它是什么**,列表里只显示那一条。
MDNS: Tuple[LanService, ...] = (
    LanService("_galaxy._tcp", "本系统的设备", ""),
    LanService("_galaxy-aip3._tcp", "本系统的设备", ""),
    LanService(HOME_ASSISTANT, "Home Assistant(智能家居中枢)", "homeassistant"),
    LanService("_matterc._udp", "等着配网的 Matter 设备", "matter", ("matter",)),
    LanService("_matter._tcp", "Matter 设备", "matter", ("matter",)),
    LanService("_androidtvremote2._tcp", "安卓电视", "tv", ("androidtv_remote",)),
    LanService("_viziocast._tcp", "电视", "tv", ("vizio",)),
    LanService("_philipstv_rpc._tcp", "飞利浦电视", "tv", ("philips_js",)),
    LanService("_philipstv_s_rpc._tcp", "飞利浦电视", "tv", ("philips_js",)),
    LanService("_hue._tcp", "Hue 灯桥", ha=("hue",)),
    LanService("_miio._udp", "米家设备", ha=("xiaomi_miio", "yeelight", "xiaomi_aqara")),
    LanService("_shelly._tcp", "Shelly 开关 / 插座", ha=("shelly",)),
    LanService("_esphomelib._tcp", "ESPHome 设备", ha=("esphome",)),
    LanService("_wled._tcp", "WLED 灯带", ha=("wled",)),
    LanService("_lifx._udp", "LIFX 灯", ha=("lifx",)),
    LanService("_nanoleafapi._tcp", "Nanoleaf 灯", ha=("nanoleaf",)),
    LanService("_elg._tcp", "Elgato 灯", ha=("elgato",)),
    LanService("_bond._tcp", "Bond 遥控桥", ha=("bond",)),
    LanService("_lutron._tcp", "Lutron 灯控", ha=("lutron_caseta",)),
    LanService("_plugwise._tcp", "Plugwise 温控", ha=("plugwise",)),
    LanService("_hwenergy._tcp", "HomeWizard 电表", ha=("homewizard",)),
    LanService("_mieleathome._tcp", "美诺家电", ha=("miele",)),
    LanService("_homeconnect._tcp", "博世 / 西门子家电", ha=("home_connect",)),
    LanService("_axis-video._tcp", "摄像头", "camera", ("axis",)),
    LanService("_octoprint._tcp", "3D 打印机", "printer_3d", ("octoprint",)),
    LanService("_ipp._tcp", "打印机", ha=("ipp", "hp_printer")),
    LanService("_ipps._tcp", "打印机", ha=("ipp", "hp_printer")),
    LanService("_printer._tcp", "打印机", ha=("brother", "ipp")),
    LanService("_sonos._tcp", "Sonos 音箱", ha=("sonos",)),
    LanService("_heos-audio._tcp", "音响", ha=("heos",)),
    LanService("_linkplay._tcp", "音箱", ha=("linkplay", "wiim")),
    LanService("_musc._tcp", "Bluesound 音箱", ha=("bluesound",)),
    LanService("_soundtouch._tcp", "Bose 音箱", ha=("soundtouch",)),
    LanService("_hap._tcp", "HomeKit 配件", ha=("homekit_controller",)),
    LanService("_googlecast._tcp", "投屏设备 / 音箱", "tv", ("cast",)),
    LanService("_airplay._tcp", "AirPlay 设备", ha=("apple_tv", "samsungtv")),
)

SSDP: Tuple[LanService, ...] = (
    LanService("mediarenderer", "电视 / 播放器", "tv", ("dlna_dmr",)),
    LanService("mediaserver", "媒体服务器", ha=("dlna_dms",)),
    LanService("internetgatewaydevice", "路由器", ha=("upnp",)),
)


def service_types() -> List[str]:
    """扫描端要浏览的全部 mDNS 类型。"""
    return [f"{s.service}.local." for s in MDNS] + sorted(COMPUTER_SERVICE_TYPES)


def describe(service_type: str = "", device_type_urn: str = "") -> Optional[LanService]:
    """这条广播说的是什么设备;表里没有就是 ``None``。"""
    base = service_type.strip().lower().rstrip(".").removesuffix(".local")
    if base:
        return next((s for s in MDNS if s.service == base), None)
    urn = device_type_urn.lower()
    return next((s for s in SSDP if s.service in urn), None)


def rank(row: Optional[LanService]) -> int:
    """在表里排第几(越小越能说明它是什么);表里没有的排最后。"""
    table = MDNS + SSDP
    return table.index(row) if row in table else len(table)


def spoken_name(props: Mapping[str, str], instance: str) -> str:
    """人给它起的名字。很多设备的 mDNS 实例名是一串序列号,名字写在 TXT 里。"""
    for key in ("fn", "friendly_name", "location_name"):
        if str(props.get(key) or "").strip():
            return str(props[key]).strip()
    return instance
