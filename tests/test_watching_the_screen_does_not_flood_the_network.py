"""感知开着、模型在云端时,看屏幕不能把笔记本的上行带宽和厂商的频率额度占满。

实测(1080p,画面一直在变):30 秒里自己往云端发 12 次、每次约 0.5 MB;人说一句「现在几点了」附带 1.9 MB 截图。
"""

from __future__ import annotations

import base64
import io

import pytest
from PIL import Image

from core import ambient_yield
from core.agent.multimodal_messages import (
    KEYFRAME_EDGE,
    MODEL_IMAGE_EDGE,
    about_what_just_happened,
    build_user_message_content,
    fit_for_model,
)
from core.schemas.multimodal import MultiModalContext, MultiModalImage, MultiModalVideo, MultiModalVideoFrame


def _shot(width, height, seed=0):
    img = Image.effect_noise((width, height), 60 + seed)
    out = io.BytesIO()
    img.convert("RGB").save(out, "JPEG", quality=60)
    return base64.b64encode(out.getvalue()).decode()


def _size(url):
    return Image.open(io.BytesIO(base64.b64decode(url.split(",", 1)[1]))).size


@pytest.mark.parametrize("local, longest", [(False, ambient_yield._CLOUD_REST_S), (True, 6.0)])
def test_it_looks_by_itself_every_few_minutes_in_the_cloud_and_as_before_locally(monkeypatch, local, longest):
    monkeypatch.setattr("core.local_brain_policy.local_brain_wanted", lambda **_: (local, ""))
    assert ambient_yield._rest_after(2.0) == longest
    assert ambient_yield._CLOUD_REST_S >= 60


def test_a_big_screen_is_shrunk_and_a_small_picture_is_left_alone():
    big = _shot(2560, 1440)
    data, mime = fit_for_model(big, "image/jpeg")
    assert max(_size(f"data:{mime};base64,{data}")) == MODEL_IMAGE_EDGE and len(data) < len(big) * 0.6
    small = _shot(320, 200)
    assert fit_for_model(small, "image/jpeg") == (small, "image/jpeg")
    assert fit_for_model("x" * 90_000, "image/png") == ("x" * 90_000, "image/png"), "读不出来就发原样"


def test_what_is_attached_to_a_sentence_is_already_small():
    frames = [_shot(1920, 1080, i) for i in range(3)]
    context = MultiModalContext(
        images=[MultiModalImage(mime="image/jpeg", data=frames[-1], source="desktop_screen")],
        video=[
            MultiModalVideo(
                source="desktop_screen",
                frames=[MultiModalVideoFrame(data=f, offset_ms=i * 2000) for i, f in enumerate(frames)],
            )
        ],
    )
    parts = [p for p in build_user_message_content("刚才怎么了", context) if p["type"] == "image_url"]
    sizes = [max(_size(p["image_url"]["url"])) for p in parts]
    assert sizes == [MODEL_IMAGE_EDGE, KEYFRAME_EDGE, KEYFRAME_EDGE], "此刻那张不重复发,前面几张看个过程就够"


@pytest.mark.parametrize("message, wants", [("现在几点了", False), ("刚才那个报错是什么", True), ("点了没反应", True)])
def test_the_last_few_seconds_go_along_only_when_asked_about(message, wants):
    assert about_what_just_happened(message) is wants


def test_a_sentence_from_the_phone_does_not_carry_this_computers_screen(monkeypatch):
    from core.openclawd import _said_at_this_computer

    monkeypatch.setenv("GALAXY_DEVICE_ID", "my-laptop")
    assert _said_at_this_computer("") and _said_at_this_computer("my-laptop")
    assert not _said_at_this_computer("android-1234")


def test_the_consent_dialog_says_where_the_pictures_go():
    from pathlib import Path

    for shell in ("electron/main.js", "desktop-tauri/src-tauri/src/main.rs"):
        text = Path(shell).read_text(encoding="utf-8")
        assert "采集仅在本机处理" not in text and "就会发到那一家" in text, shell
