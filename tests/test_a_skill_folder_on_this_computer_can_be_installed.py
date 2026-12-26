"""这台电脑上一个有 SKILL.md 的文件夹,说一声就装成技能,重启还在,也卸得掉(core/skill_md_loader.py)。

此前 ``POST /api/v1/protocols/skills/load`` 只认 skill.json,仓库自带的三个 SKILL.md 例子一个都装不上(400);
列表里也看不见 SKILL.md 技能。
"""

from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from core import skill_md_loader as md

EXAMPLES = Path(__file__).resolve().parents[1] / "skills" / "examples"


@pytest.fixture()
def loader(tmp_path, monkeypatch):
    monkeypatch.setenv("GALAXY_DATA_DIR", str(tmp_path / "data"))
    fresh = md.SkillMDLoader()
    monkeypatch.setattr(md, "skill_md_loader", fresh)
    return fresh


@pytest.fixture()
def web(loader, auth_headers):
    from core.routes.protocols import create_router

    app = FastAPI()
    app.include_router(create_router(None, None))
    with TestClient(app, headers=auth_headers) as client:
        yield client


@pytest.mark.parametrize("name", ["weather", "github", "web_search"])
def test_the_bundled_examples_install_over_http(web, name):
    got = web.post("/api/v1/protocols/skills/load", json={"path": str(EXAMPLES / name)})
    assert got.status_code == 200, got.text
    skill = got.json()["skill_id"]
    assert skill in [s["id"] for s in web.get("/api/v1/protocols/skills").json()["skills"]]
    assert web.delete(f"/api/v1/protocols/skills/{skill}").json()["success"]
    assert web.delete(f"/api/v1/protocols/skills/{skill}").status_code == 404


def test_it_survives_a_restart_updates_in_place_and_leaves_a_copy_when_removed(loader, tmp_path):
    mine = tmp_path / "mine"
    mine.mkdir()
    (mine / "SKILL.md").write_text("---\nname: Weekly Report\ndescription: 写周报\n---\n第一版", encoding="utf-8")
    (mine / "table.csv").write_text("a,b", encoding="utf-8")
    skill = asyncio.run(loader.install(str(mine)))["skill_id"]
    reborn = md.SkillMDLoader()
    asyncio.run(reborn.discover())
    assert reborn.instructions(skill)["instructions"] == "第一版"
    assert (Path(reborn.instructions(skill)["folder"]) / "table.csv").exists(), "带的文件也要一起抄进去"

    (mine / "SKILL.md").write_text("---\nname: Weekly Report\ndescription: 写周报\n---\n第二版!", encoding="utf-8")
    assert asyncio.run(loader.install(str(mine / "SKILL.md")))["skill_id"] == skill
    assert loader.instructions(skill)["instructions"] == "第二版!"

    asyncio.run(loader.remove("Weekly Report"))
    asyncio.run(loader.discover())
    assert loader.instructions(skill) is None
    assert list((tmp_path / "data" / "skills" / ".removed").glob("*/SKILL.md")), "说不定是手写的,留一份"


def test_a_skill_the_model_could_never_find_is_refused(loader, tmp_path):
    (tmp_path / "SKILL.md").write_text("只有正文", encoding="utf-8")
    assert "description" in asyncio.run(loader.install(str(tmp_path)))["error"]
    assert loader.folder_of("https://github.com/a/b") is None


@pytest.mark.parametrize("approved", [True, False])
def test_the_model_installs_with_the_same_tool_and_asks_first(loader, monkeypatch, approved):
    from core.github_installer import get_github_installer

    asked = []

    async def ask(**kw):
        asked.append(kw["what"])
        return SimpleNamespace(approved=approved, reason="不要")

    monkeypatch.setattr("core.approval_gate.request_approval", ask)
    got = asyncio.run(get_github_installer().install(str(EXAMPLES / "weather")))
    assert got["success"] is approved and len(asked) == 1
    assert ("weather" in loader.skills) is approved
    if approved:
        assert asyncio.run(get_github_installer().uninstall("weather"))["success"]
