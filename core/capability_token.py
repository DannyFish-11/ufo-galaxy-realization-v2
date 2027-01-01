"""core/capability_token.py — Mesh 能力令牌(作用域 · 过期 · 可撤销 · 签名)
==============================================================================

借鉴 Astrid 的能力令牌思路(借魂不借壳):Mesh 设备网络里,一台设备要跨设备调用
能力(或"永久允许"落成的长效授权),不再"入网即全信",而是**持一张签名令牌**,令牌
声明:
  - subject   —— 谁(设备/会话 id)
  - scopes    —— 能干什么(动作作用域,支持 globset/fnmatch,如 "node:Node_36_*:*"
                 或 "device:tap")
  - exp       —— 到什么时候(过期检查)
  - jti       —— 令牌唯一 id(全局可撤销:撤销表命中即失效)

签名选型(诚实说明)
------------------
Astrid 用 ed25519(跨方公钥验证)。本系统是**单一属主**的 Mesh——签发方=验证方
(同一把主密钥),故用 stdlib ``hmac`` + SHA-256 即可给到"作用域+过期+可撤销+防篡改",
零额外依赖、处处可跑。将来要做真正的多属主互信,再切 ed25519 公钥体系。

密钥来源:``GALAXY_MESH_SECRET`` 环境变量;缺省则在数据目录的 ``galaxy_mesh_key`` 生成并复用
(0600)。令牌格式:``v1.<payload_b64url>.<sig_b64url>``,均为无填充 base64url。
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import logging
import os
import shutil
import threading
import time
import uuid
from dataclasses import dataclass
from fnmatch import fnmatch
from typing import Any, Dict, List, Optional

from core.atomic_json import atomic_write_json

logger = logging.getLogger("Galaxy.CapabilityToken")

_TOKEN_PREFIX = "v1"


# ── 主密钥(单属主:签发=验证)────────────────────────────────────────────────
def _with_the_data(name: str) -> str:
    """密钥和撤销表跟着数据目录走:智能体换一台电脑、带着数据目录过去,发出去的令牌照样认,设备不用重新配对。

    以前放在程序目录里,重装、另拉一份程序就丢了。那里已经有的带过来一份;带不过来就继续用原来那份。
    """
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    legacy = os.path.join(root, name)
    new = os.path.join(os.getenv("GALAXY_DATA_DIR", "").strip() or os.path.join(root, "data"), name.lstrip("."))
    if os.path.exists(new) or not os.path.exists(legacy):
        return new
    try:
        os.makedirs(os.path.dirname(new), exist_ok=True)
        shutil.copy2(legacy, f"{new}.part")
        os.replace(f"{new}.part", new)
        return new
    except OSError as exc:
        logger.warning("没能把 %s 带进数据目录,继续用原来那份: %s", name, exc)
        return legacy


def _key_path() -> str:
    return _with_the_data(".galaxy_mesh_key")


_secret_lock = threading.Lock()
_secret_cache: Optional[bytes] = None


def _mesh_secret() -> bytes:
    global _secret_cache
    if _secret_cache is not None:
        return _secret_cache
    with _secret_lock:
        if _secret_cache is not None:
            return _secret_cache
        env = os.getenv("GALAXY_MESH_SECRET", "").strip()
        if env:
            _secret_cache = env.encode("utf-8")
            return _secret_cache
        path = _key_path()
        try:
            with open(path, "rb") as f:
                _secret_cache = f.read().strip()
                if _secret_cache:
                    return _secret_cache
        except Exception:  # noqa: BLE001 — 无文件 → 生成
            pass
        # 生成一把并落盘(0600);os.urandom 不可用时退回 uuid(测试环境足够)
        try:
            # 写成十六进制:读回来要去空白,原始字节的头尾碰巧是空白时,重启后就不是同一把了(约二十分之一)
            raw = os.urandom(32).hex().encode("ascii")
        except Exception:  # noqa: BLE001
            raw = (uuid.uuid4().hex + uuid.uuid4().hex).encode("utf-8")
        try:
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(raw)
            try:
                os.chmod(path, 0o600)
            except OSError:
                pass
        except Exception as exc:  # noqa: BLE001 — 落盘失败仍可内存内用
            logger.warning("Mesh 主密钥落盘失败(本进程内存内仍可用): %s", exc)
        _secret_cache = raw
        return _secret_cache


def reset_secret_cache() -> None:
    """测试用。"""
    global _secret_cache
    with _secret_lock:
        _secret_cache = None


def _b64e(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")


def _b64d(s: str) -> bytes:
    pad = "=" * (-len(s) % 4)
    return base64.urlsafe_b64decode(s + pad)


def _sign(payload_b64: str) -> str:
    sig = hmac.new(_mesh_secret(), payload_b64.encode("ascii"), hashlib.sha256).digest()
    return _b64e(sig)


# ── 撤销表(jti 全局可撤销,持久化)────────────────────────────────────────────
def _revoked_path() -> str:
    return _with_the_data(".galaxy_revoked_tokens.json")


_revoked_lock = threading.Lock()
_revoked_cache: Optional[set] = None
#: jti → 到这一刻才作废(续期换下来的旧令牌)
_retiring: Dict[str, float] = {}
#: subject → 这一刻及之前签给它的令牌全部作废(设备被移除 / 拉黑)
_subject_cutoff: Dict[str, float] = {}


def _load_revoked() -> set:
    global _revoked_cache
    if _revoked_cache is not None:
        return _revoked_cache
    with _revoked_lock:
        if _revoked_cache is not None:
            return _revoked_cache
        try:
            with open(_revoked_path(), encoding="utf-8") as f:
                data = json.load(f)
            _retiring.update({str(k): float(v) for k, v in (data.get("retiring") or {}).items()})
            _subject_cutoff.update({str(k): float(v) for k, v in (data.get("subjects") or {}).items()})
            _revoked_cache = set(data.get("revoked", []))
        except Exception:  # noqa: BLE001
            _revoked_cache = set()
        return _revoked_cache


def _save_revoked() -> None:
    try:
        table: Dict[str, Any] = {"revoked": sorted(_load_revoked())}
        if _retiring:
            table["retiring"] = dict(_retiring)
        if _subject_cutoff:
            table["subjects"] = dict(_subject_cutoff)
        atomic_write_json(_revoked_path(), table, ensure_ascii=False, indent=2)
    except Exception as exc:  # noqa: BLE001
        logger.warning("撤销表持久化失败: %s", exc)


def revoke(jti: str) -> None:
    # 修复死锁:原来在持有 _revoked_lock(非重入)的情况下调 _load_revoked(),
    # 冷缓存(进程内首次访问)时 _load_revoked 会再次 with _revoked_lock → 卡死。
    # 先在锁外确保缓存加载(它自己拿锁),再持锁做纯内存修改。
    revoked = _load_revoked()
    with _revoked_lock:
        revoked.add(jti)
    _save_revoked()
    logger.info("能力令牌已撤销 jti=%s", jti)


def retire(jti: str, after_s: float, *, now: Optional[float] = None) -> None:
    """过 ``after_s`` 秒再作废(续期换下来的旧令牌用)。

    当场作废的话,设备没收到那条带新令牌的回包(弱网常事),手里就只剩一枚死令牌 —— 得有人走过去重新配对。
    留一小段时间,它拿旧的再续一次就行。
    """
    _load_revoked()
    cur = float(now if now is not None else time.time())
    with _revoked_lock:
        for old in [j for j, at in _retiring.items() if at < cur - 30 * 86400]:  # 令牌本身早已过期,不必再记
            del _retiring[old]
        _retiring[jti] = min(_retiring.get(jti, float("inf")), cur + float(after_s))  # 再续一次不把期限往后推
    _save_revoked()


def revoke_subject(subject: str, *, now: Optional[float] = None) -> None:
    """作废此前签给这个主体的**全部**令牌(设备被移除 / 拉黑)。之后重新配对签的新令牌不受影响。"""
    _load_revoked()
    with _revoked_lock:
        _subject_cutoff[subject] = float(now if now is not None else time.time())
    _save_revoked()
    logger.info("已作废签给 %s 的全部能力令牌", subject)


def _is_revoked(jti: str, subject: str, issued_at: float, now: float) -> bool:
    revoked = _load_revoked()
    if jti in revoked or now >= _retiring.get(jti, float("inf")):
        return True
    return subject in _subject_cutoff and issued_at <= _subject_cutoff[subject]


def reset_revoked_cache() -> None:
    """测试用。"""
    global _revoked_cache
    with _revoked_lock:
        _revoked_cache = None
        _retiring.clear()
        _subject_cutoff.clear()


# ── 签发 / 验证 ───────────────────────────────────────────────────────────────
#: 设备配对令牌的有效期,也是上限。设备大约每天续一次(手机、手表、笔记本客户端同一个规矩),
#: 所以一周没连上过才需要重新配对。
PAIRED_TOKEN_TTL_S = 7 * 24 * 3600.0


def paired_token_ttl(requested_s: float) -> float:
    """设备要的有效期可以更短,不能更长:这个数是设备自己报的,不封顶就能给自己签一枚永不过期的。"""
    return requested_s if requested_s <= PAIRED_TOKEN_TTL_S else PAIRED_TOKEN_TTL_S  # NaN 也落到上限


def issue_token(subject: str, scopes: List[str], *, ttl_s: float = 3600.0, now: Optional[float] = None) -> str:
    """签发一张能力令牌。``now`` 可注入(测试/确定性)。"""
    issued = float(now if now is not None else time.time())
    claims = {
        "jti": uuid.uuid4().hex[:16],
        "sub": subject,
        "scopes": list(scopes),
        "iat": issued,
        "exp": issued + float(ttl_s),
    }
    payload_b64 = _b64e(json.dumps(claims, sort_keys=True).encode("utf-8"))
    return f"{_TOKEN_PREFIX}.{payload_b64}.{_sign(payload_b64)}"


@dataclass(frozen=True)
class TokenVerdict:
    valid: bool
    reason: str = ""
    subject: str = ""
    jti: str = ""
    scopes: tuple = ()

    def to_dict(self) -> Dict[str, Any]:
        return {
            "valid": self.valid,
            "reason": self.reason,
            "subject": self.subject,
            "jti": self.jti,
            "scopes": list(self.scopes),
        }


def _scope_grants(scopes: List[str], required: str) -> bool:
    return any(required == s or fnmatch(required, s) for s in scopes)


def verify_token(token: str, *, required_scope: Optional[str] = None, now: Optional[float] = None) -> TokenVerdict:
    """验证令牌:格式 → 签名(防篡改)→ 过期 → 撤销 → 作用域。任一不过即 invalid。"""
    t = (token or "").strip()
    parts = t.split(".")
    if len(parts) != 3 or parts[0] != _TOKEN_PREFIX:
        return TokenVerdict(False, "格式非法")
    _, payload_b64, sig = parts
    # 常数时间比对签名,防篡改(改了 payload 或 sig 都过不了)
    if not hmac.compare_digest(sig, _sign(payload_b64)):
        return TokenVerdict(False, "签名不匹配(被篡改或非本 Mesh 签发)")
    try:
        claims = json.loads(_b64d(payload_b64))
    except Exception:  # noqa: BLE001
        return TokenVerdict(False, "载荷解析失败")

    jti = str(claims.get("jti", ""))
    subject = str(claims.get("sub", ""))
    scopes = [str(s) for s in claims.get("scopes", [])]
    exp = float(claims.get("exp", 0))
    cur = float(now if now is not None else time.time())

    if cur >= exp:
        return TokenVerdict(False, "已过期", subject, jti, tuple(scopes))
    if _is_revoked(jti, subject, float(claims.get("iat", 0) or 0), cur):
        return TokenVerdict(False, "已撤销", subject, jti, tuple(scopes))
    if required_scope is not None and not _scope_grants(scopes, required_scope):
        return TokenVerdict(False, f"作用域不含 {required_scope!r}", subject, jti, tuple(scopes))
    return TokenVerdict(True, "ok", subject, jti, tuple(scopes))
