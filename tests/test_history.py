from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import pytest

from server import history, pipeline
from server.sessions import Session


def _session(tmp_path: Path) -> Session:
    d = tmp_path / "sess"
    d.mkdir()
    pipeline.imwrite(d / "source.png", np.full((16, 16, 3), (10, 10, 10), np.uint8))
    return Session(sid="sess", owner="local", dir=d)


def _img(bgr: tuple[int, int, int]) -> np.ndarray:
    return np.full((16, 16, 3), bgr, np.uint8)


def test_history_apply_undo_redo(tmp_path: Path) -> None:
    s = _session(tmp_path)
    assert history.public_state(s) == {
        "index": 0,
        "total": 0,
        "can_undo": False,
        "can_redo": False,
        "entries": [],
    }

    st1 = history.apply_image(s, _img((0, 0, 255)), engine="opencv", note=None, ms=12, limit=5)
    assert st1 == {"index": 1, "total": 1, "can_undo": True, "can_redo": False}
    step1 = s.dir / "history" / "step_0001.png"
    assert step1.is_file() and (s.dir / "cleaned.png").is_file()
    assert (s.dir / "history.json").is_file()
    assert pipeline.imread(s.dir / "cleaned.png")[0, 0].tolist() == [0, 0, 255]

    st2 = history.apply_image(s, _img((0, 255, 0)), engine="lama", note="note", ms=34, limit=5)
    assert st2 == {"index": 2, "total": 2, "can_undo": True, "can_redo": False}
    assert (s.dir / "history" / "step_0002.png").is_file()
    assert pipeline.imread(s.dir / "cleaned.png")[0, 0].tolist() == [0, 255, 0]

    pub = history.public_state(s)
    assert [e["engine"] for e in pub["entries"]] == ["opencv", "lama"]
    assert [e["active"] for e in pub["entries"]] == [True, True]
    assert pub["entries"][1]["note"] == "note"

    st_u = history.undo(s)
    assert st_u == {"index": 1, "total": 2, "can_undo": True, "can_redo": True}
    assert pipeline.imread(s.dir / "cleaned.png")[0, 0].tolist() == [0, 0, 255]

    st_r = history.redo(s)
    assert st_r == {"index": 2, "total": 2, "can_undo": True, "can_redo": False}
    assert pipeline.imread(s.dir / "cleaned.png")[0, 0].tolist() == [0, 255, 0]

    history.undo(s)
    st_u2 = history.undo(s)
    assert st_u2["index"] == 0 and st_u2["can_undo"] is False and st_u2["can_redo"] is True
    assert not (s.dir / "cleaned.png").exists()
    assert [e["active"] for e in history.public_state(s)["entries"]] == [False, False]

    with pytest.raises(history.HistoryError):
        history.undo(s)

    history.redo(s)
    history.redo(s)
    with pytest.raises(history.HistoryError):
        history.redo(s)

    # Никаких временных файлов после атомарных записей.
    leftovers = [p for p in s.dir.rglob("*") if p.is_file() and p.name.startswith(".")]
    assert leftovers == []


def test_history_new_step_discards_redo_branch(tmp_path: Path) -> None:
    s = _session(tmp_path)
    history.apply_image(s, _img((1, 1, 1)), engine="opencv", note=None, ms=1, limit=5)
    history.apply_image(s, _img((2, 2, 2)), engine="opencv", note=None, ms=2, limit=5)
    history.apply_image(s, _img((3, 3, 3)), engine="opencv", note=None, ms=3, limit=5)
    history.undo(s)
    history.undo(s)  # index=1, в redo-ветке шаги 2 и 3

    st = history.apply_image(s, _img((9, 9, 9)), engine="comfyui", note=None, ms=4, limit=5)
    assert st == {"index": 2, "total": 2, "can_undo": True, "can_redo": False}
    # Старая redo-ветка (шаги 2 и 3) удалена; новый шаг получил id=2.
    assert not (s.dir / "history" / "step_0003.png").exists()
    step_files = sorted(p.name for p in (s.dir / "history").iterdir())
    assert step_files == ["step_0001.png", "step_0002.png"]
    assert pipeline.imread(s.dir / "cleaned.png")[0, 0].tolist() == [9, 9, 9]
    engines = [e["engine"] for e in history.public_state(s)["entries"]]
    assert engines == ["opencv", "comfyui"]
    assert [e["active"] for e in history.public_state(s)["entries"]] == [True, True]


def test_history_trim_limit_removes_oldest(tmp_path: Path) -> None:
    s = _session(tmp_path)
    for i in range(3):
        history.apply_image(
            s, _img((i + 1, i + 1, i + 1)), engine="opencv", note=None, ms=i, limit=2
        )
    pub = history.public_state(s)
    assert pub["total"] == 2 and pub["index"] == 2
    assert [e["id"] for e in pub["entries"]] == [2, 3]
    files = sorted(p.name for p in (s.dir / "history").iterdir())
    assert files == ["step_0002.png", "step_0003.png"]
    assert not (s.dir / "history" / "step_0001.png").exists()
    assert pipeline.imread(s.dir / "cleaned.png")[0, 0].tolist() == [3, 3, 3]

    history.undo(s)
    assert pipeline.imread(s.dir / "cleaned.png")[0, 0].tolist() == [2, 2, 2]
    history.undo(s)
    assert not (s.dir / "cleaned.png").exists()


def test_history_sanitizes_corrupt_json_and_unsafe_paths(tmp_path: Path) -> None:
    s = _session(tmp_path)
    (s.dir / "history.json").write_text("{not json", encoding="utf-8")
    assert history.public_state(s)["total"] == 0
    with pytest.raises(history.HistoryError):
        history.undo(s)

    # Внешний файл не должен попасть в историю; валидный шаг сохраняется.
    outside = tmp_path / "outside.png"
    pipeline.imwrite(outside, _img((5, 5, 5)))
    (s.dir / "history").mkdir(exist_ok=True)
    pipeline.imwrite(s.dir / "history" / "step_0002.png", _img((7, 7, 7)))
    data = {
        "version": 1,
        "index": 2,
        "entries": [
            {"id": 1, "file": "../outside.png", "engine": "opencv", "ms": 1},
            {"id": 2, "file": "history/step_0002.png", "engine": "lama", "ms": "42"},
        ],
    }
    (s.dir / "history.json").write_text(json.dumps(data), encoding="utf-8")
    pub = history.public_state(s)
    assert pub["total"] == 1
    assert pub["index"] == 1
    assert pub["can_undo"] is True
    assert pub["can_redo"] is False
    assert pub["entries"][0]["engine"] == "lama"
    assert pub["entries"][0]["ms"] == 42
    assert pub["entries"][0]["active"] is True


def test_history_goto_any_step(tmp_path: Path) -> None:
    s = _session(tmp_path)
    for i in range(3):
        history.apply_image(
            s, _img((10 * (i + 1), 0, 0)), engine="opencv", note=f"step {i + 1}", ms=i, limit=5
        )
    st = history.goto(s, 1)
    assert st == {"index": 1, "total": 3, "can_undo": True, "can_redo": True}
    assert pipeline.imread(s.dir / "cleaned.png")[0, 0].tolist() == [10, 0, 0]
    pub = history.public_state(s)
    assert [e["active"] for e in pub["entries"]] == [True, False, False]
    # Переход вперёд и на исходник (index=0) не удаляет шаги redo-ветки.
    history.goto(s, 3)
    assert pipeline.imread(s.dir / "cleaned.png")[0, 0].tolist() == [30, 0, 0]
    history.goto(s, 0)
    assert not (s.dir / "cleaned.png").exists()
    assert history.public_state(s)["can_redo"] is True
    history.goto(s, 2)
    assert pipeline.imread(s.dir / "cleaned.png")[0, 0].tolist() == [20, 0, 0]
    # Выход за диапазон — понятная ошибка, состояние не меняется.
    with pytest.raises(history.HistoryError):
        history.goto(s, 4)
    with pytest.raises(history.HistoryError):
        history.goto(s, -1)
    assert history.public_state(s)["index"] == 2


def test_history_empty_session(tmp_path: Path) -> None:
    s = _session(tmp_path)
    with pytest.raises(history.HistoryError):
        history.undo(s)
    with pytest.raises(history.HistoryError):
        history.redo(s)
    assert history.summary(history.load(s)) == {
        "index": 0,
        "total": 0,
        "can_undo": False,
        "can_redo": False,
    }
