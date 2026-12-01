"""앱 결과 파일명 끝에 추출 시각(YYYYMMDD_HHMM) — 나중에 어떤 실행 결과인지 구분 (2026-12-01 요청)."""
import io
import re
import zipfile

from fastapi.testclient import TestClient

from mtpe import server
from test_postcheck import GOOD, _run_app

STAMP = re.compile(r"^\d{8}_\d{4}$")


def test_app_run_names_carry_extraction_time(tmp_path, monkeypatch):
    evs, _ = _run_app(tmp_path, monkeypatch, [(GOOD, [])])
    fin = next(e for e in evs if e["type"] == "episode_final")
    done = next(e for e in evs if e["type"] == "all_done")
    assert STAMP.match(fin["stamp"])
    # 작품명은 한 번만, 끝에 추출 시각 (txt 다운로드·Word 자동 저장 공통)
    assert fin["file_base"] == f"작품_EP1_{fin['stamp']}"
    assert done["auto"]["files"][0]["name"] == f"작품_EP1_{fin['stamp']}.docx"
    # 실행 폴더 이름도 같은 시각으로 시작
    assert done["auto"]["dir"].split("/")[-1].startswith(fin["stamp"] + "_")


def test_zip_members_carry_extraction_time(tmp_path, monkeypatch):
    monkeypatch.setattr(server, "WORKS_ROOT", tmp_path)
    (tmp_path / "작품").mkdir()
    c = TestClient(server.app)
    r = c.post("/api/export-zip", json={"work": "작품", "lang": "zh-ko", "format": "txt", "items": [
        {"episode": "작품_EP1.txt", "stamp": "20261201_2031", "text": "가"},
        {"episode": "EP2.txt", "stamp": "", "text": "나"},                   # 시각 없음(예전 화면) → 그대로
        {"episode": "EP3.txt", "stamp": "../../evil", "text": "다"},        # 이상한 값은 무시
    ]}).json()
    assert r["ok"]
    data = c.get(r["url"]).content
    names = sorted(zipfile.ZipFile(io.BytesIO(data)).namelist())
    assert names == ["작품_EP1_20261201_2031.txt", "작품_EP2.txt", "작품_EP3.txt"]
