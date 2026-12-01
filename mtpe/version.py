"""앱 빌드 버전(화면 제목·창 제목 표시용).

GitHub Actions 빌드 때 태그 이름으로 mtpe/_build.py(BUILD = "v2026.12.01-1922")가 만들어져
exe/.app 에 들어간다. 소스로 실행하면 이 파일이 없어 빈 문자열.
"""


def build_version() -> str:
    try:
        from ._build import BUILD  # noqa: PLC0415 — 빌드 때만 생기는 파일
        return str(BUILD).strip()
    except Exception:  # noqa: BLE001
        return ""
