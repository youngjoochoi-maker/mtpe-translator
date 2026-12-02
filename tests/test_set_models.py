"""세트 지정 모델: 일부 단계만 모델을 지정한 세트를 '모델 하나짜리 세트'로 오인하지 않게 (2026-12-02 Step 4만 Gemini 사례)."""
from mtpe.bundle import list_bundles


def _write(root, ver, models):
    d = root / "작품" / "zh-ko" / ver
    d.mkdir(parents=True)
    steps = "\n".join(f"  - id: {i + 1}\n    name: s{i + 1}" + (f"\n    model: {m}" if m else "")
                      for i, m in enumerate(models))
    (d / "meta.yaml").write_text(f"steps:\n{steps}\n", encoding="utf-8")


def test_list_bundles_reports_unset_steps(tmp_path):
    _write(tmp_path, "v1", [None, None, None, "gemini/gemini-3.1-pro-preview"])   # Step 4만 지정
    _write(tmp_path, "v2", ["gpt-5.5", "gpt-5.5"])                                # 전 단계 같은 모델
    _write(tmp_path, "v3", [None, None])                                          # 지정 없음
    lang = list_bundles(tmp_path)[0]["langs"][0]
    assert lang["models"] == {"v1": ["gemini/gemini-3.1-pro-preview"], "v2": ["gpt-5.5"], "v3": []}
    assert lang["unset"] == {"v1": True, "v2": False, "v3": True}
