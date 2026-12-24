"""主脑状态文件缺省落系统临时目录、不认 ``GALAXY_DATA_DIR``(本仓所有持久化点的约定)—— 多机模式清点时查出的真问题。"""

from __future__ import annotations

import tempfile
from pathlib import Path

from core.master_brain_state import STATE_FILE_NAME, default_state_path


def test_the_state_file_follows_the_data_dir(monkeypatch, tmp_path):
    monkeypatch.delenv("GALAXY_MASTER_BRAIN_STATE_PATH", raising=False)
    monkeypatch.setenv("GALAXY_DATA_DIR", str(tmp_path))
    assert default_state_path() == tmp_path / STATE_FILE_NAME
    assert Path(tempfile.gettempdir()) not in default_state_path().parents or tmp_path.is_relative_to(
        tempfile.gettempdir()
    )


def test_an_explicit_path_still_wins(monkeypatch, tmp_path):
    monkeypatch.setenv("GALAXY_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("GALAXY_MASTER_BRAIN_STATE_PATH", str(tmp_path / "mine.json"))
    assert default_state_path() == tmp_path / "mine.json"


def test_without_a_data_dir_it_is_the_repo_data_folder(monkeypatch):
    monkeypatch.delenv("GALAXY_MASTER_BRAIN_STATE_PATH", raising=False)
    monkeypatch.delenv("GALAXY_DATA_DIR", raising=False)
    assert default_state_path().parent.name == "data"
    assert default_state_path().name == STATE_FILE_NAME


def test_the_master_brain_really_persists_under_the_data_dir(monkeypatch, tmp_path):
    monkeypatch.delenv("GALAXY_MASTER_BRAIN_STATE_PATH", raising=False)
    monkeypatch.setenv("GALAXY_DATA_DIR", str(tmp_path))
    from core.master_brain import MasterBrain

    brain = MasterBrain()
    assert brain._state_path == tmp_path / STATE_FILE_NAME
    assert MasterBrain(state_path=tmp_path / "x.json")._state_path == tmp_path / "x.json"
