"""MTPE 로컬 웹 UI 백엔드 (FastAPI).

실행:  ./.venv/bin/python -m mtpe.server   (기본 http://127.0.0.1:8000)
키는 로컬 .env 에 저장되며, 모델은 UI 에서 선택한다.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import time
from datetime import date
from pathlib import Path
from urllib.parse import quote

import yaml
from fastapi import Body, FastAPI, File, Form, Request, UploadFile
from fastapi.responses import (
    FileResponse,
    HTMLResponse,
    JSONResponse,
    RedirectResponse,
    StreamingResponse,
)
from starlette.middleware.sessions import SessionMiddleware

from .bundle import Bundle, Step, list_bundles, normalize_lang
from .io_utils import read_text
from .paths import data_root, resource_root
from .pipeline import Pipeline
from . import postcheck as _postcheck
from .version import build_version

ROOT = Path(__file__).resolve().parent.parent
RESOURCE_ROOT = resource_root()          # 번들된 읽기전용 리소스(config/web/기본 prompts)
DATA_ROOT = data_root()                  # 쓰기 가능한 데이터(prompts 편집본/works/.env)
CONFIG_PATH = RESOURCE_ROOT / "config.yaml"
ENV_PATH = DATA_ROOT / ".env"
WEB_DIR = RESOURCE_ROOT / "mtpe" / "web"

# ── 운영 모드 (서버 배포용) ───────────────────────────────────
# MTPE_APP_PASSWORD 설정 시 로그인 게이트 활성화(사내 공유 비밀번호)
APP_PASSWORD = os.environ.get("MTPE_APP_PASSWORD", "")
# MTPE_KEY_MANAGED 설정 시 키 입력 UI 숨김(회사 공용 키를 서버 env 로 운영)
KEY_MANAGED = bool(os.environ.get("MTPE_KEY_MANAGED"))
SESSION_SECRET = os.environ.get("MTPE_SECRET") or "mtpe-dev-secret-change-me"
# MTPE_API_TOKEN 설정 시 자동화 API(/api/automate/*)를 이 토큰(헤더 X-API-Key)으로 보호(n8n 등)
API_TOKEN = os.environ.get("MTPE_API_TOKEN", "")

app = FastAPI(title="MTPE 번역 파이프라인")


@app.middleware("http")
async def _auth_gate(request: Request, call_next):
    """MTPE_APP_PASSWORD 설정 시 로그인 안 된 요청을 차단."""
    if not APP_PASSWORD:
        return await call_next(request)
    path = request.url.path
    # /api/automate/* 는 세션 로그인 대신 API 토큰(X-API-Key)으로 별도 보호되므로 게이트 통과
    allow = (path in ("/login",) or path.startswith("/api/login")
             or path.startswith("/api/logout") or path.startswith("/api/automate"))
    # 유효한 자동화 토큰(X-API-Key / ?api_key=)이 오면 모든 /api/* 를 허용
    #   → n8n 이 TB 교체·회차 등록·결과 다운로드 등 라이브러리 API 도 쓸 수 있게
    if not allow and API_TOKEN and path.startswith("/api/"):
        supplied = request.headers.get("x-api-key", "") or request.query_params.get("api_key", "")
        if supplied == API_TOKEN:
            allow = True
    if allow or request.session.get("authed"):
        return await call_next(request)
    if path.startswith("/api/"):
        return JSONResponse({"error": "로그인이 필요합니다."}, status_code=401)
    return RedirectResponse("/login")


# SessionMiddleware 는 auth_gate 보다 바깥에서 동작해야 하므로 뒤에 추가
app.add_middleware(SessionMiddleware, secret_key=SESSION_SECRET, same_site="lax")

# 모델 문자열 → 필요한 환경변수 키 (UI 안내용)
PROVIDER_KEYS = {
    "claude": "ANTHROPIC_API_KEY",
    "anthropic": "ANTHROPIC_API_KEY",
    "gpt": "OPENAI_API_KEY",
    "o1": "OPENAI_API_KEY",
    "o3": "OPENAI_API_KEY",
    "gemini": "GEMINI_API_KEY",
}

# UI 모델 프리셋 (사용자가 직접 입력도 가능)
MODEL_PRESETS = [
    {"label": "🧪 키 없이 테스트 (모의 응답)", "model": "mock"},
    # Google — 기본값. 안전필터 해제 적용, 웹소설 번역에 가장 안정적
    {"label": "Gemini 3.1 Pro (기본)", "model": "gemini/gemini-3.1-pro-preview"},
    {"label": "Gemini 2.5 Pro", "model": "gemini/gemini-2.5-pro"},
    {"label": "Gemini 3.8 Flash (빠름·저렴)", "model": "gemini/gemini-3.8-flash"},
    {"label": "Gemini 2.5 Flash (빠름·저렴)", "model": "gemini/gemini-2.5-flash"},
    # Anthropic — 최신 세대 (2026-11-20: Opus/Sonnet 5.5 추가, 중한 '아전가재고대당배방' 세트가 Opus 5.5 사용)
    {"label": "Claude Opus 5.5", "model": "claude-opus-5-5"},
    {"label": "Claude Sonnet 5.5", "model": "claude-sonnet-5-5"},
    {"label": "Claude Opus 5", "model": "claude-opus-5"},
    {"label": "Claude Sonnet 5", "model": "claude-sonnet-5"},
    {"label": "Claude Haiku 4.5 (빠름·저렴)", "model": "claude-haiku-4-5-20251001"},
    # OpenAI — 최신 세대 (GPT-4o는 웹소설 거부 잦음·o3는 종료 예정이라 제외)
    {"label": "OpenAI GPT-5.6", "model": "gpt-5.6"},
    {"label": "OpenAI GPT-5.6 Terra (중간)", "model": "gpt-5.6-terra"},
    {"label": "OpenAI GPT-4.1", "model": "gpt-4.1"},
]


# 대소문자·공백 변형까지 허용: <center>, <CENTER>, < center >, </ center > 등
_CENTER_LINE_RE = re.compile(r'^\s*<\s*center\s*>(.*?)<\s*/\s*center\s*>\s*$', re.S | re.I)
_CENTER_TAG_RE = re.compile(r'<\s*/?\s*center\s*>', re.I)


_JP_BODY_PT = 10          # 가이드: 본문 10pt 통일
_JP_TITLE_PT = 10        # 가이드: 제목도 10pt 통일(볼드만). 필요 시 이 값만 조정.
_NOVEL_MARK = "−ノベル版−"  # −ノベル版− (− 는 U+2212)
_ELLIPSIS_ASCII_RE = re.compile(r'\.{3,}')
_ELLIPSIS_RUN_RE = re.compile(r'…+')
_FW_DIGITS = str.maketrans('0123456789', '０１２３４５６７８９')
_JP_EPNO_LINE_RE = re.compile(
    r'(?:第\s*[0-9０-９]+\s*話|[0-9０-９]+\s*화|제\s*[0-9０-９]+\s*화|EP\.?\s*[0-9０-９]+|[0-9０-９]+\.?)\s*[.:：]?',
    re.I)  # 본문 맨 앞 원문/번역 화수줄(예: 172. / 第684話 / 684화) — 제목블록이 대신함
_JP_SCENE_RE = re.compile(r'[\*＊][\s\*＊]*')  # 장면전환 별표만으로 된 줄


def _is_jp(lang) -> bool:
    return str(lang or "").lower() in ("ko-jp", "ko-ja", "jp", "ja", "japanese", "일본어")


def _norm_ellipsis(s: str) -> str:
    """말줄임표를 짝수 개(최소 2)로 정규화. …… 유지, … → ……, ……… → …………(4)."""
    s = s.replace('‥', '…')                       # ‥ → …
    s = _ELLIPSIS_ASCII_RE.sub(lambda m: '…' * (len(m.group(0)) // 3), s)  # ... → …

    def _rep(m):
        n = len(m.group(0))
        n = max(2, n + (n % 2))
        return '…' * n
    return _ELLIPSIS_RUN_RE.sub(_rep, s)


_CLOSE_BRACKETS = "｣」』）\)\]］＞’”"
_JP_PERIOD_BEFORE_CLOSE_RE = re.compile(r'。(?=[' + _CLOSE_BRACKETS + r'])')
_JP_SPACE_AFTER_QE_RE = re.compile(r'([？！])[ \u3000]+')
# 줄 전체가 『…』 하나로 된 대사(문장 내 인용이 아닌 독립 대사)만 낫표로 바꾼다
_JP_DBL_BRACKET_DIALOG_RE = re.compile(r'^\s*『([^『』]*)』\s*$')
_JP_SQUOTE_RE = re.compile(r"[‘']([^‘’'\n]{1,200}?)[’']")
_JP_TRAILING_PERIOD_RE = re.compile(r'。$')
_JP_DQUOTE_RE = re.compile(r'[“"]([^“”"\n]{1,200}?)[”"]')


def _jp_text_transform(line: str) -> str:
    """한일 표기 규칙 자동 교정:
    - 대사 괄호 전각「」→ 반각 ｢｣
    - 말줄임표 짝수(……) 정규화
    - 닫는 괄호(｣」』) 앞 마침표(。) 제거
    - 물음표·느낌표(？！) 뒤 공백 제거"""
    line = line.replace("「", "｢").replace("」", "｣")
    # 겹낫표로 나온 대사 → 반각 낫표 (모델이 대사에 『』를 쓰는 경우)
    line = _JP_DBL_BRACKET_DIALOG_RE.sub(lambda m: "｢" + m.group(1) + "｣", line)
    # 속마음(작은따옴표)은 MTPE 가이드대로 ' ' 그대로 둔다(화면·txt와 같게). 닫는 ' 앞 。만 뺀다.
    # 강조·인용(큰따옴표) → 『 』  ※ 일본 출판 관행
    line = _JP_SQUOTE_RE.sub(lambda m: m.group(0)[0] + _JP_TRAILING_PERIOD_RE.sub("", m.group(1)) + m.group(0)[-1], line)
    line = _JP_DQUOTE_RE.sub(lambda m: "『" + m.group(1) + "』", line)
    line = _norm_ellipsis(line)
    line = _JP_PERIOD_BEFORE_CLOSE_RE.sub("", line)
    line = _JP_SPACE_AFTER_QE_RE.sub(r"\1", line)
    return line


def _work_jp_title(work) -> str:
    """작품별 일본어 제목(라이브러리 설정 jp_title). 없으면 빈 문자열."""
    try:
        return (_read_lib_cfg(work) or {}).get("jp_title", "") or ""
    except Exception:
        return ""


def _ep_number(episode) -> str:
    m = re.search(r'\d+', str(episode or ""))
    return m.group(0) if m else ""


def _set_run_font(run, name: str, size_pt: float) -> None:
    """런의 글꼴을 (동아시아 문자 포함) 지정."""
    from docx.oxml.ns import qn
    from docx.shared import Pt
    run.font.name = name
    run.font.size = Pt(size_pt)
    rpr = run._element.get_or_add_rPr()
    rfonts = rpr.find(qn('w:rFonts'))
    if rfonts is None:
        rfonts = rpr.makeelement(qn('w:rFonts'), {})
        rpr.insert(0, rfonts)
    for attr in ('w:ascii', 'w:hAnsi', 'w:eastAsia', 'w:cs'):
        rfonts.set(qn(attr), name)


def _add_doc_paragraphs(doc, text: str, *, lang=None, work=None, episode=None) -> None:
    """번역문을 docx 문단으로 추가.
    - 공통: <center>…</center> 줄 → 태그 제거 + 가운데 정렬 + 볼드.
    - 한일(ko-ja): 가이드 서식 반영.
      · 상단 제목 블록(작품명[크게·볼드] / −ノベル版−[볼드] / 第N話[볼드, 한자릿수 전각]) 가운데.
      · 본문 양쪽정렬, 대사 ｢｣·말줄임표 …… 변환.
      · 끝에 본문 2줄 띄우고 「つづく」 우측정렬 + 1줄.
      · 폰트 Yu Gothic, 본문 10pt, 줄간격 1.15, 단락 뒤 공백 0."""
    if _is_jp(lang):
        # 빈 줄(런 없는 단락)은 문서 기본 글꼴을 따르므로 기본값도 Yu Gothic 으로 (MS Mincho 섞임 방지)
        try:
            from docx.oxml.ns import qn
            from docx.shared import Pt
            st = doc.styles["Normal"]
            st.font.name = "Yu Gothic"; st.font.size = Pt(_JP_BODY_PT)
            rpr = st.element.get_or_add_rPr()
            rf = rpr.find(qn("w:rFonts"))
            if rf is None:
                rf = rpr.makeelement(qn("w:rFonts"), {}); rpr.append(rf)
            for k in ("w:ascii", "w:hAnsi", "w:eastAsia", "w:cs"):
                rf.set(qn(k), "Yu Gothic")
        except Exception:  # noqa: BLE001
            pass
    from docx.enum.text import WD_ALIGN_PARAGRAPH
    from docx.shared import Pt
    jp = _is_jp(lang)

    # ── 한일 제목 블록 ──
    if jp:
        jp_title = _work_jp_title(work)
        if jp_title:
            para = doc.add_paragraph()
            para.alignment = WD_ALIGN_PARAGRAPH.CENTER
            r = para.add_run(jp_title); r.bold = True
            _set_run_font(r, "Yu Gothic", _JP_TITLE_PT)      # 제목만 크게

            para = doc.add_paragraph()
            para.alignment = WD_ALIGN_PARAGRAPH.CENTER
            r = para.add_run(_NOVEL_MARK); r.bold = True
            _set_run_font(r, "Yu Gothic", _JP_BODY_PT)

            epno = _ep_number(episode)
            if epno:
                disp = epno.translate(_FW_DIGITS) if len(epno) == 1 else epno  # 한 자릿수 전각
                para = doc.add_paragraph()
                para.alignment = WD_ALIGN_PARAGRAPH.CENTER
                r = para.add_run(f"第{disp}話"); r.bold = True
                _set_run_font(r, "Yu Gothic", _JP_BODY_PT)
            doc.add_paragraph()  # 제목 블록과 본문 사이 빈 줄

    # ── 본문 ──
    lines = (text or "").split("\n")
    if jp:
        # 본문 맨 앞에 남은 원문 화수줄(예: "172.")·빈줄 제거 — 第N話가 제목블록에 있음
        k = 0
        while k < len(lines) and (not lines[k].strip()
                                  or _JP_EPNO_LINE_RE.fullmatch(lines[k].strip())):
            k += 1
        lines = lines[k:]
        # 연속 빈 줄은 하나로 (원문 장면전환 전후 이중 개행 등)
        _c = []
        for _l in lines:
            if not _l.strip() and _c and not _c[-1].strip():
                continue
            _c.append(_l)
        lines = _c
    for line in lines:
        m = _CENTER_LINE_RE.match(line)
        if m:
            para = doc.add_paragraph()
            para.alignment = WD_ALIGN_PARAGRAPH.CENTER
            para.add_run(m.group(1).strip()).bold = True
        else:
            content = _CENTER_TAG_RE.sub("", line)
            stripped = content.strip()
            if jp and stripped and _JP_SCENE_RE.fullmatch(stripped):
                # 장면전환 기호는 형태 불문 "* * *" 가운데정렬로 통일
                para = doc.add_paragraph()
                para.alignment = WD_ALIGN_PARAGRAPH.CENTER
                para.add_run("* * *")
                continue
            if jp:
                content = _jp_text_transform(content)
            para = doc.add_paragraph(content)
            if jp:
                para.alignment = WD_ALIGN_PARAGRAPH.JUSTIFY

    # ── 한일: 끝맺음(つづく) + 폰트/단락 서식 일괄 ──
    if jp:
        doc.add_paragraph()
        doc.add_paragraph()               # 본문에서 2줄 띄움
        para = doc.add_paragraph()
        para.alignment = WD_ALIGN_PARAGRAPH.RIGHT
        para.add_run("つづく")
        doc.add_paragraph()               # 아래 1줄
        for para in doc.paragraphs:
            pf = para.paragraph_format
            pf.line_spacing = 1.15
            pf.space_after = Pt(0)
            for run in para.runs:
                if run.font.size is None:     # 이미 지정된(제목 등) 건 유지
                    _set_run_font(run, "Yu Gothic", _JP_BODY_PT)
                elif run.font.name != "Yu Gothic":
                    _set_run_font(run, "Yu Gothic", run.font.size.pt)


def _load_config() -> dict:
    return yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))


def postcheck_settings(lang: str) -> dict | None:
    """배치 자동 점검·재추출 설정(config.yaml 'postcheck'). 이 언어쌍에 안 쓰면 None."""
    try:
        pc = (_load_config() or {}).get("postcheck") or {}
    except Exception:  # noqa: BLE001
        return None
    langs = [normalize_lang(x) for x in (pc.get("langs") or [])]
    if not pc.get("enabled", True) or normalize_lang(lang) not in langs:
        return None
    return {"max_retries": max(0, int(pc.get("max_retries", 1)))}


def _run_with_postcheck(attempt, lang: str, *, can_retry: bool = True, cancelled=lambda: False) -> dict:
    """회차 1개를 attempt() 로 추출하고, 자동 점검에 걸리면 같은 회차를 다시 추출한 뒤 정리한다.

    attempt() 는 {"final", "truncated", "sec", "tin", "tout", "cost", ...} 를 돌려주는 함수(1회 추출).
    반환: {"tries": [시도들], "best": 고른 시도, "final": 정리된 최종본, "note": 확인 필요 문구, "info": 기록용 요약}
    이 언어쌍에 점검을 안 쓰면 1번만 추출하고 그대로 돌려준다(final = 원래 최종본)."""
    from .logbuf import log as _log
    pc = postcheck_settings(lang)
    tries = [attempt()]
    if not pc:
        return {"tries": tries, "best": tries[0], "final": tries[0]["final"], "note": "", "info": None}
    tries[0]["issues"] = _postcheck.inspect(tries[0]["final"], tries[0]["truncated"])
    while (tries[-1]["issues"].needs_retry and len(tries) <= pc["max_retries"]
           and can_retry and not cancelled()):
        _log(f"⟳ 자동 재추출 {len(tries)}/{pc['max_retries']} · 사유: {tries[-1]['issues'].summary()}")
        try:
            t = attempt()
        except Exception as _re:  # noqa: BLE001 — 재추출 실패 시 앞 결과로 진행
            _log(f"⚠ 재추출 실패, 앞 결과 사용 · {str(_re)[:160]}")
            break
        t["issues"] = _postcheck.inspect(t["final"], t["truncated"])
        tries.append(t)
    best = min(tries, key=lambda t: t["issues"].rank())
    final = _postcheck.clean(best["final"])
    if not _postcheck.has_target_text(final):
        raise RuntimeError("번역문이 비었거나 원문 그대로입니다(자동 재추출 후에도).")
    bi = best["issues"]
    used = tries.index(best) + 1
    if len(tries) > 1:
        _log(f"⟳ 재추출 결과: {len(tries)}개 중 {used}번째 사용"
             + (f" · 남은 문제: {bi.summary()}" if bi.needs_retry else " · 문제 없음"))
    left = []
    if bi.truncated or bi.warning_line:
        left.append(f"출력 잘림({', '.join(f'STEP{i}' for i in bi.truncated) or '단계 미상'})"
                    " — 번역 끝부분 확인 필요")
    if bi.untranslated:
        left.append(f"번역 안 된 원문 줄 {bi.untranslated}개를 자동으로 지움 — 번역 누락 확인 필요")
    info = {"tries": len(tries), "used": used, "first": tries[0]["issues"].summary(),
            "left": bi.summary(), "cleaned": final != best["final"],
            "extra_cost": round(sum(t["cost"] for t in tries if t is not tries[0]), 4)}
    return {"tries": tries, "best": best, "final": final, "note": "; ".join(left), "info": info}


_HISTORY_LOCK = __import__("threading").Lock()
_HISTORY_NAME = "자동점검_기록.csv"


def _postcheck_history(work: str, via: str, run_name: str, episode: str, res: dict) -> None:
    """재추출했거나 확인이 필요한 회차를 작품 폴더의 '자동점검_기록.csv' 에 한 줄씩 남긴다(엑셀로 열림).
    문제 없던 회차·제목 아래 빈 줄만 정리한 회차는 남기지 않는다."""
    info = res.get("info")
    if not info or (info["tries"] == 1 and not res.get("note")):
        return
    import csv
    from datetime import datetime as _dt
    path = _work_dir(work) / _HISTORY_NAME
    row = [_dt.now().strftime("%Y-%m-%d %H:%M"), via, run_name, Path(episode).stem,
           info["first"] or "-", info["tries"] - 1, f"{info['used']}번째",
           info["left"] or "없음", res.get("note") or "", f"{info['extra_cost']:.2f}"]
    try:
        with _HISTORY_LOCK:
            new = not path.exists()
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8-sig" if new else "utf-8", newline="") as f:
                w = csv.writer(f)
                if new:
                    w.writerow(["시각", "실행", "실행폴더", "회차", "처음 결과 문제", "재추출 횟수",
                                "사용한 결과", "남은 문제(정리 전)", "확인 필요", "추가 비용(USD)"])
                w.writerow(row)
    except Exception as exc:  # noqa: BLE001 — 기록 실패가 번역을 막으면 안 됨
        from .logbuf import log as _log
        _log(f"⚠ 자동점검 기록 저장 실패 · {str(exc)[:120]}")


def _save_postcheck_files(outd: Path, res: dict) -> None:
    """정리 전 원본(final_raw.txt)·쓰지 않은 시도의 단계별 결과(steps_tryN.json)를 결과 폴더에 보관."""
    best = res["best"]
    try:
        if res["final"] != best["final"]:
            (outd / "final_raw.txt").write_text(best["final"], encoding="utf-8")
        for k, t in enumerate(res["tries"], 1):
            if t is not best and t.get("step_outputs") is not None:
                (outd / f"steps_try{k}.json").write_text(json.dumps(
                    t["step_outputs"], ensure_ascii=False, indent=1), encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def _resolve_run_model(requested: str | None, pipe) -> tuple[str | None, list[str]]:
    """자동화 실행 모델 결정.
    - 요청(배치지시서 '모델' 칸)에 값이 있으면 그 모델로 전 단계 강제.
    - 비어 있으면 프롬프트 세트(meta.yaml)의 단계별 모델을 쓰고, 지정 없는 단계는 config 기본 모델.
    반환: (run_iter 에 넘길 model_override[None=세트 모델 사용], 실제 쓰일 모델 목록)."""
    default = _load_config().get("default_model") or "mock"
    if requested:
        return requested, [requested]
    steps = list(getattr(pipe.bundle, "steps", []) or [])
    if not any(getattr(st_, "model", None) for st_ in steps):
        return default, [default]
    used: list[str] = []
    for st_ in steps:
        m = getattr(st_, "model", None) or default
        if m not in used:
            used.append(m)
    return None, used


SET_MODEL = "__set__"   # 앱 '세트 지정 모델(단계별)' 선택값 — 자동화의 '지시서 모델 칸 비움'과 같은 동작


def _app_model(requested: str | None, pipe) -> tuple[str | None, list[str], str]:
    """앱(번역 탭·튜닝·평가표)에서 고른 모델 해석.
    - '__set__': 프롬프트 세트의 단계별 모델 사용(지정 없는 단계는 config 기본 모델)
    - 그 외: 그 모델로 전 단계 강제(기존 동작)
    반환: (run_iter 에 넘길 model_override, 실제 쓰일 모델 목록, 표시·폴더명용 이름)."""
    if requested != SET_MODEL:
        m = requested or ""
        return m, [m], m
    override, used = _resolve_run_model(None, pipe)
    return override, used, (override or "+".join(used))


def _missing_keys(models: list[str]) -> list[str]:
    """모델 목록 실행에 필요한데 서버 env 에 없는 API 키 이름들."""
    out = []
    for m in models:
        need = required_key_for(m)
        if need and not os.environ.get(need) and need not in out:
            out.append(need)
    return out


def required_key_for(model: str) -> str | None:
    m = (model or "").lower()
    if m == "mock":
        return None
    for prefix, env in PROVIDER_KEYS.items():
        if m.startswith(prefix):
            return env
    return None


def _mock_llm(model, system_prompt, user_prompt, temperature, max_tokens):
    """키 없이 흐름을 확인하기 위한 가짜 LLM 응답(실제 호출 안 함)."""
    preview = " ".join(user_prompt.split())[:180]
    return (
        "■ 모의 응답입니다 (실제 LLM 호출 안 함 / 비용 0).\n"
        "상단 모델을 실제 모델로 바꾸고 API 키를 저장하면 이 자리에 진짜 결과가 나옵니다.\n\n"
        f"· 이 단계가 받은 프롬프트 앞부분: {preview} …"
    )


def load_env_into_os() -> None:
    """.env 의 KEY=VALUE 를 os.environ 에 반영(덮어쓰기 포함)."""
    if not ENV_PATH.exists():
        return
    for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        os.environ[k.strip()] = v.strip().strip('"').strip("'")


def upsert_env(key: str, value: str) -> None:
    """.env 에 KEY=VALUE 를 추가/갱신하고 os.environ 에도 반영."""
    lines = []
    found = False
    if ENV_PATH.exists():
        for line in ENV_PATH.read_text(encoding="utf-8").splitlines():
            if line.strip().startswith(f"{key}=") or line.strip().startswith(f"# {key}="):
                lines.append(f"{key}={value}")
                found = True
            else:
                lines.append(line)
    if not found:
        lines.append(f"{key}={value}")
    ENV_PATH.write_text("\n".join(lines) + "\n", encoding="utf-8")
    os.environ[key] = value


@app.get("/", response_class=HTMLResponse)
def index() -> HTMLResponse:
    html = (WEB_DIR / "index.html").read_text(encoding="utf-8")
    # 브라우저가 옛 UI 를 캐시하지 않도록(기능 업데이트 즉시 반영)
    return HTMLResponse(html, headers={
        "Cache-Control": "no-store, no-cache, must-revalidate",
        "Pragma": "no-cache",
    })


@app.get("/api/bootstrap")
def bootstrap() -> JSONResponse:
    """UI 초기화 데이터: 번들 목록, 모델 프리셋, 기본값, 키 상태."""
    cfg = _load_config()
    load_env_into_os()
    key_status = {
        env: bool(os.environ.get(env))
        for env in sorted(set(PROVIDER_KEYS.values()))
    }
    return JSONResponse({
        "bundles": list_bundles(_prompts_root()),
        "models": MODEL_PRESETS,
        "defaults": {
            "work": cfg.get("default_work"),
            "lang": cfg.get("default_lang"),
            "model": cfg.get("default_model"),
            "concurrency": _run_concurrency(None),
        },
        "key_status": key_status,
        "key_managed": KEY_MANAGED,   # True 면 UI 에서 키 입력 숨김(회사 공용 키 운영)
        "auth_required": bool(APP_PASSWORD),
        "app_version": build_version() or "소스 실행",   # 빌드 태그(예: v2026.12.01-1922)
    })


LOGIN_HTML = """<!DOCTYPE html><html lang="ko"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0"><title>MTPE 로그인</title>
<style>body{margin:0;height:100vh;display:flex;align-items:center;justify-content:center;
background:#0f1115;color:#e6e8ee;font:14px -apple-system,sans-serif}
.box{background:#171a21;border:1px solid #262b36;border-radius:12px;padding:32px;width:320px}
h1{font-size:18px;margin:0 0 4px}.sub{color:#9aa3b2;font-size:13px;margin-bottom:20px}
input{width:100%;box-sizing:border-box;background:#0d0f14;color:#e6e8ee;border:1px solid #262b36;
border-radius:8px;padding:11px;font-size:14px;margin-bottom:12px}
button{width:100%;background:#4f8cff;color:#fff;border:0;border-radius:8px;padding:11px;font-weight:600;cursor:pointer}
.err{color:#ff5c5c;font-size:13px;min-height:18px;margin-top:8px}</style></head>
<body><div class="box"><h1>MTPE 번역 파이프라인</h1>
<div class="sub">접속 비밀번호를 입력하세요</div>
<input type="password" id="pw" placeholder="비밀번호" autofocus>
<button id="go">로그인</button><div class="err" id="err"></div></div>
<script>
async function login(){const fd=new FormData();fd.append("password",document.getElementById("pw").value);
const r=await fetch("/api/login",{method:"POST",body:fd});const d=await r.json();
if(d.ok)location.href="/";else document.getElementById("err").textContent=d.error||"실패";}
document.getElementById("go").onclick=login;
document.getElementById("pw").addEventListener("keydown",e=>{if(e.key==="Enter")login();});
</script></body></html>"""


@app.get("/login", response_class=HTMLResponse)
def login_page() -> HTMLResponse:
    return HTMLResponse(LOGIN_HTML)


@app.post("/api/login")
def do_login(request: Request, password: str = Form(...)) -> JSONResponse:
    if APP_PASSWORD and password == APP_PASSWORD:
        request.session["authed"] = True
        return JSONResponse({"ok": True})
    return JSONResponse({"ok": False, "error": "비밀번호가 올바르지 않습니다."}, status_code=401)


@app.post("/api/logout")
def do_logout(request: Request) -> JSONResponse:
    request.session.clear()
    return JSONResponse({"ok": True})


@app.post("/api/save-key")
def save_key(provider_key: str = Form(...), value: str = Form(...)) -> JSONResponse:
    """API 키를 로컬 .env 에 저장. (회사 공용 키 운영 시엔 비활성)"""
    if KEY_MANAGED:
        return JSONResponse({"ok": False, "error": "서버에서 키를 관리합니다."}, status_code=403)
    if provider_key not in PROVIDER_KEYS.values():
        return JSONResponse({"ok": False, "error": "알 수 없는 키 이름"}, status_code=400)
    if not value.strip():
        return JSONResponse({"ok": False, "error": "빈 값"}, status_code=400)
    upsert_env(provider_key, value.strip())
    return JSONResponse({"ok": True, "saved": provider_key})


@app.post("/api/translate")
async def translate(
    source: UploadFile,
    work: str = Form(...),
    lang: str = Form(...),
    model: str = Form(...),
    version: str = Form(""),
    glossary: UploadFile | None = None,
) -> StreamingResponse:
    """파일을 받아 5단계 파이프라인을 실행하며 NDJSON 으로 단계별 결과를 스트리밍."""
    load_env_into_os()

    # 업로드 파일을 임시 저장 후 read_text 로 형식별 파싱(docx/xlsx 포함)
    import tempfile

    def _save_tmp(uf: UploadFile, data: bytes) -> str:
        suffix = Path(uf.filename or "").suffix or ".txt"
        fd, tmp = tempfile.mkstemp(suffix=suffix)
        with os.fdopen(fd, "wb") as f:
            f.write(data)
        return tmp

    src_tmp = _save_tmp(source, await source.read())
    glo_tmp = _save_tmp(glossary, await glossary.read()) if glossary else None

    def stream():
        try:
            source_text = read_text(src_tmp)
            glossary_text = read_text(glo_tmp) if glo_tmp else ""
            pipe = Pipeline.from_config(
                CONFIG_PATH, work=work, lang=lang, version=version or None
            )
            b = pipe.bundle
            override, used, label = _app_model(model, pipe)
            missing = _missing_keys(used)
            if missing:
                yield json.dumps({"type": "error",
                    "message": f"{', '.join(missing)} 가 설정되지 않았습니다. 상단에서 키를 저장하세요."},
                    ensure_ascii=False) + "\n"
                return

            yield json.dumps({"type": "start", "work": b.work, "lang": b.lang,
                "version": b.version, "model": label,
                "steps": [{"id": s.id, "name": s.name} for s in b.steps]},
                ensure_ascii=False) + "\n"

            for r in pipe.run_iter(source_text, glossary_text, model_override=override):
                yield json.dumps({"type": "step", "id": r.id, "name": r.name,
                    "model": r.model, "chars": len(r.output), "output": r.output},
                    ensure_ascii=False) + "\n"

            yield json.dumps({"type": "final", "output": pipe.final_output},
                ensure_ascii=False) + "\n"
        except Exception as exc:  # noqa: BLE001
            yield json.dumps({"type": "error", "message": str(exc)},
                ensure_ascii=False) + "\n"
        finally:
            for t in (src_tmp, glo_tmp):
                if t and os.path.exists(t):
                    os.remove(t)

    return StreamingResponse(stream(), media_type="application/x-ndjson")


# ── 프롬프트 번들 편집 (작품/버전 관리) ──────────────────────

def _prompts_root() -> Path:
    return DATA_ROOT / _load_config().get("prompts_root", "prompts")


def _safe_seg(s: str) -> str:
    s = (s or "").strip()
    if not s or "/" in s or "\\" in s or ".." in s:
        raise ValueError(f"잘못된 경로 요소: {s!r}")
    return s


@app.get("/api/bundle")
def get_bundle(work: str, lang: str, version: str) -> JSONResponse:
    """편집용: meta + 각 단계 프롬프트 원문을 반환."""
    try:
        path = _prompts_root() / _safe_seg(work) / _safe_seg(lang) / _safe_seg(version)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    mp = path / "meta.yaml"
    if not mp.exists():
        return JSONResponse({"error": "번들을 찾을 수 없습니다."}, status_code=404)
    meta = yaml.safe_load(mp.read_text(encoding="utf-8")) or {}
    steps = []
    for s in meta.get("steps", []):
        f = path / s.get("file", "")
        steps.append({
            "id": s["id"],
            "name": s.get("name", f"STEP {s['id']}"),
            "inputs": s.get("inputs", []),
            "model": s.get("model") or "",
            "extract": s.get("extract") or "",
            "final": s.get("output") == "final",
            "content": f.read_text(encoding="utf-8") if f.exists() else "",
        })
    hs_path = path / "house_style.md"
    house_style = hs_path.read_text(encoding="utf-8") if hs_path.exists() else ""
    return JSONResponse({
        "work": meta.get("work", work), "lang": meta.get("lang", lang),
        "version": version, "source_lang": meta.get("source_lang", "auto"),
        "target_lang": meta.get("target_lang", "한국어"),
        "notes": meta.get("notes", ""),
        "house_style": house_style, "steps": steps,
    })


@app.get("/api/bundle/next-version")
def next_version(work: str, lang: str) -> JSONResponse:
    """해당 작품/언어의 다음 버전 이름(v+1)을 제안."""
    try:
        ld = _prompts_root() / _safe_seg(work) / _safe_seg(lang)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    nums = []
    if ld.is_dir():
        for p in ld.iterdir():
            if p.is_dir():
                m = re.search(r"(\d+)", p.name)
                if m:
                    nums.append(int(m.group(1)))
    n = (max(nums) + 1) if nums else 1
    return JSONResponse({"version": f"v{n}"})


@app.post("/api/bundle/save")
def save_bundle(payload: dict = Body(...)) -> JSONResponse:
    """프롬프트 + meta 를 번들 경로에 저장(없으면 생성). 새 버전/새 작품도 동일 처리."""
    try:
        work = _safe_seg(payload["work"])
        # 언어쌍·버전은 소문자로 통일(ko-EN / V1 등 대소문자 혼용 방지 → 평가표·번들 매칭 안정)
        # 언어쌍은 ISO 639-1 표준 표기로 저장(구표기 ko-jp 입력 → ko-ja 폴더)
        lang = normalize_lang(_safe_seg(payload["lang"]))
        version = _safe_seg(payload["version"]).lower()
    except (KeyError, ValueError) as e:
        return JSONResponse({"ok": False, "error": f"입력 오류: {e}"}, status_code=400)

    steps_in = payload.get("steps", [])
    if not steps_in:
        return JSONResponse({"ok": False, "error": "단계가 없습니다."}, status_code=400)

    path = _prompts_root() / work / lang / version
    path.mkdir(parents=True, exist_ok=True)

    meta_steps = []
    for s in steps_in:
        sid = int(s["id"])
        fname = f"step{sid}.txt"
        (path / fname).write_text(s.get("content", ""), encoding="utf-8")
        inputs = s.get("inputs", [])
        if isinstance(inputs, str):
            inputs = [x.strip() for x in inputs.split(",")]
        entry = {
            "id": sid,
            "name": s.get("name", f"STEP {sid}"),
            "file": fname,
            "inputs": [x for x in inputs if x],
        }
        if s.get("model"):
            entry["model"] = s["model"]
        if s.get("extract"):
            entry["extract"] = s["extract"]
        if s.get("final"):
            entry["output"] = "final"
        meta_steps.append(entry)

    meta = {
        "work": work, "lang": lang, "version": version,
        "source_lang": payload.get("source_lang", "auto"),
        "target_lang": payload.get("target_lang", "한국어"),
        "notes": payload.get("notes", ""),
        "steps": meta_steps,
    }
    (path / "meta.yaml").write_text(
        yaml.safe_dump(meta, allow_unicode=True, sort_keys=False), encoding="utf-8"
    )

    # 작품별 공통 규칙(HOUSE STYLE). payload 에 house_style 키가 있을 때만 반영.
    #   내용 있음 → house_style.md 저장 / 비어 있음 → 파일 삭제(=공통 규칙 끔)
    if "house_style" in payload:
        hs = (payload.get("house_style") or "").strip()
        hs_path = path / "house_style.md"
        if hs:
            hs_path.write_text(hs, encoding="utf-8")
        elif hs_path.exists():
            hs_path.unlink()

    return JSONResponse({"ok": True, "work": work, "lang": lang, "version": version,
                         "path": str(path)})


@app.delete("/api/bundle")
def delete_bundle(work: str, lang: str, version: str) -> JSONResponse:
    """저장된 프롬프트 버전을 삭제(폴더 통째로). 상위 폴더가 비면 함께 정리."""
    try:
        path = _prompts_root() / _safe_seg(work) / _safe_seg(lang) / _safe_seg(version)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    if not (path / "meta.yaml").exists():
        return JSONResponse({"ok": False, "error": "해당 버전을 찾을 수 없습니다."}, status_code=404)
    shutil.rmtree(path)
    # 언어/작품 폴더가 비면 정리
    for d in (path.parent, path.parent.parent):
        try:
            if d.is_dir() and not any(d.iterdir()):
                d.rmdir()
        except OSError:
            break
    return JSONResponse({"ok": True})


# ── 자료 라이브러리 (작품별 회차 원문 + 설정집) ─────────────────
WORKS_ROOT = DATA_ROOT / "works"
SOURCE_EXTS = {".txt", ".md", ".docx", ".srt", ".vtt"}


def _work_dir(work: str) -> Path:
    return WORKS_ROOT / _safe_seg(work)


def _natkey(s: str):
    return [int(t) if t.isdigit() else t.lower() for t in re.split(r"(\d+)", s)]


def _read_lib_cfg(work: str) -> dict:
    p = _work_dir(work) / "library.json"
    if p.exists():
        return json.loads(p.read_text(encoding="utf-8"))
    return {}


def _write_lib_cfg(work: str, cfg: dict) -> None:
    d = _work_dir(work)
    d.mkdir(parents=True, exist_ok=True)
    (d / "library.json").write_text(
        json.dumps(cfg, ensure_ascii=False, indent=2), encoding="utf-8"
    )


def _list_episodes(work: str) -> list[dict]:
    eps: dict[str, dict] = {}
    up = _work_dir(work) / "episodes"
    if up.is_dir():
        for f in up.iterdir():
            if f.is_file() and f.suffix.lower() in SOURCE_EXTS:
                eps[f.name] = {"id": f.name, "name": f.name,
                               "origin": "업로드", "size": f.stat().st_size}
    sd = _read_lib_cfg(work).get("source_dir")
    if sd and Path(sd).is_dir():
        for f in Path(sd).iterdir():
            if f.is_file() and f.suffix.lower() in SOURCE_EXTS and f.name not in eps:
                eps[f.name] = {"id": f.name, "name": f.name,
                               "origin": "폴더", "size": f.stat().st_size}
    return sorted(eps.values(), key=lambda e: _natkey(e["name"]))


def _episode_path(work: str, eid: str) -> Path | None:
    eid = _safe_seg(eid)
    up = _work_dir(work) / "episodes" / eid
    if up.exists():
        return up
    sd = _read_lib_cfg(work).get("source_dir")
    if sd:
        p = Path(sd) / eid
        if p.exists():
            return p
    # 확장자·대소문자만 다른 경우(예: 목록은 .docx, 실제 파일은 .DOCX)도 찾아준다
    stem = Path(eid).stem.lower()
    for base in ([_work_dir(work) / "episodes"] + ([Path(sd)] if sd else [])):
        if base.is_dir():
            for f in base.iterdir():
                if f.is_file() and f.stem.lower() == stem and f.suffix.lower() in SOURCE_EXTS:
                    return f
    return None


def _tb_path(work: str) -> Path | None:
    d = _work_dir(work) / "tb"
    if d.is_dir():
        files = sorted(f for f in d.iterdir() if f.is_file())
        if files:
            return files[0]
    return None


def _tb_sheets(tb: Path) -> list[str]:
    """엑셀 TB 의 시트 이름 목록(엑셀이 아니면 빈 리스트)."""
    if tb.suffix.lower() not in (".xlsx", ".xlsm"):
        return []
    import openpyxl

    wb = openpyxl.load_workbook(str(tb), read_only=True)
    names = list(wb.sheetnames)
    wb.close()
    return names


def _read_tb_text(work: str) -> str:
    """선택된 시트만 반영해 TB 를 텍스트로 변환(선택 없으면 전체)."""
    tb = _tb_path(work)
    if not tb:
        return ""
    if tb.suffix.lower() in (".xlsx", ".xlsm"):
        from .io_utils import _read_xlsx
        sel = _read_lib_cfg(work).get("tb_sheets")  # None → 전체
        return _read_xlsx(tb, sheets=sel)
    return read_text(str(tb))


@app.get("/api/library")
def library(work: str) -> JSONResponse:
    try:
        _safe_seg(work)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    tb = _tb_path(work)
    tb_info = None
    if tb:
        sheets = _tb_sheets(tb)
        sel = _read_lib_cfg(work).get("tb_sheets")
        from .io_utils import tb_sheet_matches
        tb_info = {
            "name": tb.name,
            "sheets": sheets,
            # 저장된 선택이 별칭(예: 인물)이어도 실제 탭(예: Characters)에 체크되도록 실제 탭 이름으로 변환
            "selected": ([t for t in sheets if any(tb_sheet_matches(t, w) for w in sel)]
                         if sel is not None else sheets),
        }
    return JSONResponse({
        "work": work,
        "source_dir": _read_lib_cfg(work).get("source_dir", ""),
        "jp_title": _read_lib_cfg(work).get("jp_title", ""),
        "episodes": _list_episodes(work),
        "tb": tb_info,
    })


@app.post("/api/library/tb-sheets")
def set_tb_sheets(payload: dict = Body(...)) -> JSONResponse:
    """이 작품 TB 에서 AI 에 전달할 시트 목록을 저장."""
    try:
        work = _safe_seg(payload["work"])
    except (KeyError, ValueError) as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    sheets = payload.get("sheets", [])
    cfg = _read_lib_cfg(work)
    cfg["tb_sheets"] = [str(s) for s in sheets]
    _write_lib_cfg(work, cfg)
    return JSONResponse({"ok": True})


@app.post("/api/library/source-dir")
def set_source_dir(work: str = Form(...), path: str = Form("")) -> JSONResponse:
    try:
        _safe_seg(work)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    path = path.strip()
    if path and not Path(path).is_dir():
        return JSONResponse({"ok": False, "error": "폴더가 존재하지 않습니다."}, status_code=400)
    cfg = _read_lib_cfg(work)
    cfg["source_dir"] = path
    _write_lib_cfg(work, cfg)
    return JSONResponse({"ok": True, "episodes": _list_episodes(work)})


@app.post("/api/library/jp-title")
def set_jp_title(work: str = Form(...), title: str = Form("")) -> JSONResponse:
    """한일(ko-ja) 제목 블록에 쓸 '일본어 작품 제목'을 작품별로 저장."""
    try:
        _safe_seg(work)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    cfg = _read_lib_cfg(work)
    cfg["jp_title"] = title.strip()
    _write_lib_cfg(work, cfg)
    return JSONResponse({"ok": True})


@app.post("/api/library/episode")
async def add_episode(work: str = Form(...), file: UploadFile = File(...)) -> JSONResponse:
    try:
        _safe_seg(work)
        name = _safe_seg(Path(file.filename or "").name)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    d = _work_dir(work) / "episodes"
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_bytes(await file.read())
    return JSONResponse({"ok": True, "episodes": _list_episodes(work)})


@app.delete("/api/library/episode")
def delete_episode(work: str, episode: str) -> JSONResponse:
    """업로드한 회차만 삭제(폴더 경로의 원문은 앱에서 삭제하지 않음)."""
    try:
        _safe_seg(work)
        name = _safe_seg(episode)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    f = _work_dir(work) / "episodes" / name
    if not f.exists():
        return JSONResponse({"ok": False,
            "error": "업로드된 회차가 아닙니다. (폴더 경로 원문은 앱에서 삭제하지 않습니다)"},
            status_code=400)
    f.unlink()
    return JSONResponse({"ok": True, "episodes": _list_episodes(work)})


@app.delete("/api/library/tb")
def delete_tb(work: str) -> JSONResponse:
    """현재 설정집을 삭제(없음 상태로)."""
    try:
        _safe_seg(work)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    d = _work_dir(work) / "tb"
    if d.is_dir():
        for f in d.iterdir():
            if f.is_file():
                f.unlink()
    return JSONResponse({"ok": True, "tb": None})


@app.get("/api/tb-template")
def tb_template(lang: str = "") -> StreamingResponse:
    """설정집(TB) 표준 양식 템플릿(.xlsx)을 생성해 다운로드.

    실제 운영 TB(예: 천성태자 TB)와 같은 3시트 구조: 인물 / 용어 / 호칭.
    호칭(화자×청자 매트릭스)은 중한(zh-ko)에서만 포함한다. lang 파라미터로 언어쌍 지정.
    """
    import io

    import openpyxl
    from openpyxl.styles import Alignment, Font, PatternFill

    lang = (lang or "").lower()
    is_zh = lang.startswith("zh")
    src_lbl, tgt_lbl = {
        "ko-en": ("한국어", "영어"), "ko-ja": ("한국어", "일본어"), "zh-ko": ("중국어", "한국어"),
    }.get(normalize_lang(lang), ("원문", "번역"))

    wb = openpyxl.Workbook()
    bold = Font(bold=True)
    head_fill = PatternFill("solid", start_color="DCE6F1", end_color="DCE6F1")

    # ── 인물 ──
    ws = wb.active; ws.title = "인물"
    ws.append(["NO", f"{src_lbl}명", f"{tgt_lbl}명", "성별", "첫 등장시기", "메모", "말버릇"])
    ws.append([1, "", "", "", "1화", "", ""])
    # ── 용어 ──
    ws2 = wb.create_sheet("용어")
    ws2.append([None, None, None, None, None,
                "빨간색 글씨: 수정, 노란색 셀: 추가\n\n※ 한글만 보고 이해하기 어려운 단어는\n한자 병기, 역주 필수입니다. ※" if is_zh
                else f"열 순서는 반드시 「{src_lbl} → {tgt_lbl}」 (출발어 → 도착어) 입니다."])
    ws2.append(["NO", "범주", "등장회차", f"{src_lbl}명", f"{tgt_lbl}명", "메모"])
    ws2.append([1, "명칭", 1, "", "", ""])
    ws2["F1"].alignment = Alignment(wrap_text=True, vertical="top")
    ws2.row_dimensions[1].height = 60
    # ── 호칭 (중한 전용) ──
    if is_zh:
        ws3 = wb.create_sheet("호칭")
        ws3.append(["NO", "F=존대/I=반말", "1 (인물A)", "1 (인물B)", "2 (인물C)"])
        ws3.append([1, "1 (인물A)", None, "F(당신, 저\n~해요)", "F(\n~합니다)"])
        ws3.append([2, "1 (인물B)", "I(\n~느냐)", None, None])
        ws3.append([])
        ws3.append(["※ 행=화자, 열=청자. 칸에 F/I + (호칭, 어미) 형식으로. 열 머리글의 숫자는 첫 등장 회차."])

    for w in wb.worksheets:
        hdr_row = 2 if w.title == "용어" else 1
        for c in w[hdr_row]:
            if c.value is not None:
                c.font = bold; c.fill = head_fill
        w.column_dimensions["A"].width = 6
        for col in "BCDEFG":
            w.column_dimensions[col].width = 18

    bio = io.BytesIO()
    wb.save(bio)
    bio.seek(0)
    fname = f"TB_template_{lang or 'common'}.xlsx"
    return StreamingResponse(
        bio,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f'attachment; filename="{fname}"'},
    )


@app.post("/api/library/tb")
async def set_tb(work: str = Form(...), file: UploadFile = File(...)) -> JSONResponse:
    """설정집을 교체(최신 1개만 유지)."""
    try:
        _safe_seg(work)
        name = _safe_seg(Path(file.filename or "").name)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    d = _work_dir(work) / "tb"
    if d.exists():
        for f in d.iterdir():
            if f.is_file():
                f.unlink()
    d.mkdir(parents=True, exist_ok=True)
    (d / name).write_bytes(await file.read())
    # 새 파일은 시트 구성이 다를 수 있으므로 이전 시트 선택을 초기화(=전체)
    cfg = _read_lib_cfg(work)
    if "tb_sheets" in cfg:
        cfg.pop("tb_sheets")
        _write_lib_cfg(work, cfg)
    return JSONResponse({"ok": True, "tb": {"name": name}})


def _run_concurrency(payload: dict | None = None) -> int:
    """동시 실행 회차 수. 요청값 > config(concurrency) > 3. 범위 1~6.
    제약은 PC 성능이 아니라 모델 API 의 분당 한도(429)라 과하게 올리지 않는다."""
    v = None
    if payload is not None:
        v = payload.get("concurrency")
    if v in (None, "", 0):
        v = _load_config().get("concurrency", 3)
    try:
        n = int(v)
    except (TypeError, ValueError):
        n = 3
    return max(1, min(6, n))


@app.post("/api/run")
def run_episodes(payload: dict = Body(...)) -> StreamingResponse:
    """선택한 회차들을 번역하며 NDJSON 으로 진행을 스트리밍.

    회차는 동시에 최대 N개(concurrency, 기본 3) 실행. 회차 안의 단계는 순차.
    이벤트에는 항상 episode 가 붙으므로 UI 는 회차별로 갱신하면 된다.
    한 회차의 오류는 그 회차만 episode_error 로 끝내고 나머지는 계속 진행한다.
    """
    load_env_into_os()
    work = payload.get("work")
    lang = payload.get("lang")
    version = payload.get("version") or None
    model = payload.get("model")
    eids = payload.get("episodes", [])
    concurrency = _run_concurrency(payload)

    def emit(obj):
        return json.dumps(obj, ensure_ascii=False) + "\n"

    def stream():
        import queue as _queue
        import threading as _threading
        from concurrent.futures import ThreadPoolExecutor
        from .logbuf import set_context as _set_ctx, log as _log
        try:
            if not eids:
                yield emit({"type": "error", "message": "선택된 회차가 없습니다."})
                return
            # '__set__'(세트 지정 모델·단계별)이면 단계마다 세트 모델, 아니면 고른 모델로 전 단계
            override, used, label = _app_model(
                model, Pipeline.from_config(CONFIG_PATH, work=work, lang=lang, version=version))
            missing = _missing_keys(used)
            if missing:
                yield emit({"type": "error",
                            "message": f"{', '.join(missing)} 가 설정되지 않았습니다. 상단에서 키를 저장하세요."})
                return
            tb = _tb_path(work)
            tb_text = _read_tb_text(work)
            total = len(eids)
            workers = min(concurrency, total)
            yield emit({"type": "run_start", "total": total,
                        "tb": (tb.name if tb else None), "concurrency": workers})
            _log(f"■ 실행 시작 · {total}회차 · 동시 {workers}개 · {label}"
                 + (" (세트 단계별 모델)" if model == SET_MODEL else ""))
            import re as _re_zip
            safe_work = _re_zip.sub(r'[\\/:*?"<>|]', "", str(work)).strip() or "WORK"
            run_tag = _run_tag("+".join(m.split("/")[-1] for m in used))  # 단계별이면 모델들 이어서
            run_stamp = "_".join(run_tag.split("_", 2)[:2])  # 추출 시각 20261201_2031 — 결과 파일명 끝에 붙임
            out_root = _work_dir(work) / "output" / run_tag
            out_root.mkdir(parents=True, exist_ok=True)

            q: "_queue.Queue" = _queue.Queue()
            lock = _threading.Lock()
            totals = {"sec": 0.0, "in": 0, "out": 0, "cost": 0.0}
            saved_docs = []  # [(idx, stem, fname, path)] — 완료 시 자동 저장된 Word 파일들
            llm = _mock_llm if used == ["mock"] else None

            def worker(idx: int, eid: str):
                _set_ctx(Path(eid).stem)
                try:
                    p = _episode_path(work, eid)
                    if not p:
                        q.put({"type": "episode_error", "episode": eid, "index": idx,
                               "message": "원문 파일을 찾을 수 없습니다."})
                        return
                    source = None
                    _last = None
                    for _try in range(3):
                        try:
                            source = read_text(str(p)); break
                        except Exception as _e:  # noqa: BLE001 — 다른 프로그램이 파일을 잡고 있는 경우 등
                            _last = _e; import time as _t; _t.sleep(0.8)
                    if source is None:
                        raise RuntimeError(f"원문 파일을 읽을 수 없습니다({p.name}): {_last}. 파일이 다른 프로그램(Word 등)에서 열려 있으면 닫고 다시 시도하세요.")
                    if not source.strip():
                        raise RuntimeError(f"원문 파일이 비어 있습니다({p.name}). 파일을 다시 업로드하세요.")
                    pipe = Pipeline.from_config(CONFIG_PATH, work=work, lang=lang, version=version)
                    b = pipe.bundle
                    q.put({"type": "episode_start", "episode": eid,
                           "index": idx, "total": total, "version": b.version,
                           "steps": [{"id": s.id, "name": s.name} for s in b.steps]})
                    def attempt(pipe=None) -> dict:
                        # 1회 추출. 단계 결과는 화면으로 바로 보냄(재추출이면 같은 단계 칸이 새 결과로 바뀜).
                        pipe = pipe or Pipeline.from_config(CONFIG_PATH, work=work, lang=lang, version=version)
                        a = {"sec": 0.0, "tin": 0, "tout": 0, "cost": 0.0, "events": [], "step_outputs": []}
                        for r in pipe.run_iter(source, tb_text, model_override=override, llm=llm):
                            a["sec"] += r.seconds; a["tin"] += r.in_tokens
                            a["tout"] += r.out_tokens; a["cost"] += r.cost
                            ev_step = {"type": "step", "episode": eid, "id": r.id,
                                       "name": r.name, "model": r.model,
                                       "chars": len(r.output), "output": r.output,
                                       "skipped": r.skipped, "error": r.error,
                                       "seconds": round(r.seconds, 2), "in_tokens": r.in_tokens,
                                       "out_tokens": r.out_tokens, "cost": r.cost}
                            a["events"].append(ev_step); q.put(ev_step)
                            a["step_outputs"].append({"id": r.id, "name": r.name, "model": r.model,
                                                      "output": r.output})
                        a["final"] = pipe.final_output
                        a["truncated"] = list(getattr(pipe, "truncated_steps", []) or [])
                        return a

                    # 자동 점검·재추출(중한): 문제 있으면 그 회차만 한 번 더 추출하고 정리. 화면 알림 없이 기록만 남김.
                    _first = [pipe]
                    res = _run_with_postcheck(lambda: attempt(_first.pop() if _first else None),
                                              lang, can_retry=llm is None)
                    tries, best, final_text = res["tries"], res["best"], res["final"]
                    if best is not tries[-1]:  # 앞 시도를 쓰면 화면의 단계 칸도 그 결과로 되돌림
                        for _ev in best["events"]:
                            q.put(_ev)
                    ep_sec = sum(t["sec"] for t in tries); ep_in = sum(t["tin"] for t in tries)
                    ep_out = sum(t["tout"] for t in tries); ep_cost = sum(t["cost"] for t in tries)
                    outd = out_root / Path(eid).stem
                    outd.mkdir(parents=True, exist_ok=True)
                    try:
                        (outd / "final.txt").write_text(final_text, encoding="utf-8")
                    except Exception as _e:  # noqa: BLE001 — 이전 결과 파일이 열려 있어 잠긴 경우
                        _log(f"⚠ final.txt 저장 실패(파일 열려 있음?) · {str(_e)[:120]} — 결과는 화면에 표시됨")
                    _save_postcheck_files(outd, res)
                    _postcheck_history(work, "앱", run_tag, eid, res)
                    # 완료 즉시 Word(.docx) 자동 저장 — 창을 닫아도 결과가 남도록
                    file_base = f"{_out_base(safe_work, Path(eid).stem)}_{run_stamp}"
                    doc_name = f"{file_base}.docx"
                    try:
                        import docx as _docx
                        _d = _docx.Document()
                        _add_doc_paragraphs(_d, final_text, lang=lang, work=work, episode=eid)
                        _d.save(str(outd / doc_name))
                        with lock:
                            saved_docs.append((idx, Path(eid).stem, doc_name, str(outd / doc_name)))
                    except Exception:
                        doc_name = None
                    with lock:
                        totals["sec"] += ep_sec; totals["in"] += ep_in
                        totals["out"] += ep_out; totals["cost"] += ep_cost
                    q.put({"type": "episode_final", "episode": eid, "index": idx,
                           "output": final_text, "file_base": file_base, "stamp": run_stamp,
                           "saved": str(outd / "final.txt"),
                           "seconds": round(ep_sec, 2), "in_tokens": ep_in,
                           "out_tokens": ep_out, "cost": ep_cost})
                except Exception as exc:  # noqa: BLE001 — 이 회차만 실패 처리
                    _log(f"✖ 회차 실패 · {str(exc)[:200]}")
                    q.put({"type": "episode_error", "episode": eid, "index": idx,
                           "message": str(exc)})
                finally:
                    _set_ctx(None)
                    q.put(None)  # 이 회차 종료 신호

            pool = ThreadPoolExecutor(max_workers=workers, thread_name_prefix="mtpe-ep")
            for i, e in enumerate(eids):
                pool.submit(worker, i, e)
            pool.shutdown(wait=False)

            finished = 0
            t_wall = time.time()
            while finished < total:
                try:
                    ev = q.get(timeout=15)
                except _queue.Empty:
                    yield emit({"type": "ping"})  # 연결 유지(브라우저·프록시 타임아웃 방지)
                    continue
                if ev is None:
                    finished += 1
                    continue
                yield emit(ev)
            wall = time.time() - t_wall

            # 자동 전달 정보: 저장 폴더 + 회차별 Word 링크 (+2회차 이상이면 ZIP 묶음)
            saved_docs.sort(key=lambda x: x[0])
            auto = {"dir": str(out_root), "files": [], "zip": None}
            for _i, _stem, _fname, _ in saved_docs:
                auto["files"].append({"name": _fname,
                    "url": f"/api/export-docx-download?work={quote(work)}&episode={quote(run_tag + '/' + _stem)}&name={quote(_fname)}"})
            if len(saved_docs) >= 2:
                try:
                    import zipfile as _zip
                    from datetime import datetime as _dt
                    zip_name = f"{safe_work}_batch_{_dt.now():%Y%m%d_%H%M}.zip"
                    with _zip.ZipFile(str(out_root / zip_name), "w", _zip.ZIP_DEFLATED) as zf:
                        for _i, _stem, _fname, _fpath in saved_docs:
                            if Path(_fpath).exists():
                                zf.write(_fpath, arcname=_fname)
                    auto["zip"] = {"name": zip_name,
                        "url": f"/api/export-zip-download?work={quote(work)}&name={quote(run_tag + '/' + zip_name)}"}
                except Exception:
                    auto["zip"] = None
            _log(f"■ 실행 종료 · 완료 {len(saved_docs)}/{total} · 실제 {wall:.0f}초")
            yield emit({"type": "all_done", "count": total, "done": len(saved_docs),
                        "seconds": round(totals["sec"], 2), "wall_seconds": round(wall, 1),
                        "in_tokens": totals["in"], "out_tokens": totals["out"],
                        "cost": totals["cost"], "concurrency": workers, "auto": auto})
        except Exception as exc:  # noqa: BLE001
            yield emit({"type": "error", "message": str(exc)})

    return StreamingResponse(stream(), media_type="application/x-ndjson")


def _model_tok_per_sec(model: str) -> float:
    """모델별 대략적 출력 속도(토큰/초). QA 실측(2026-09) 기반 보정값.
    gemini 3.1 pro ≈ 55 · gpt-5.6 ≈ 80 · gpt-5.6-terra ≈ 40 · claude opus 5 ≈ 30 · 기타 45"""
    m = (model or "").lower()
    if "terra" in m or "luna" in m:
        return 40.0
    if "gpt-5" in m or "gpt-4.1" in m:
        return 80.0
    if "opus" in m:
        return 30.0
    if "sonnet" in m or "haiku" in m:
        return 60.0
    if "flash" in m:
        return 120.0
    if "gemini" in m:
        return 55.0
    return 45.0


@app.post("/api/estimate")
def estimate_run(payload: dict = Body(...)) -> JSONResponse:
    """실행 전 예상: 실제 단계 구성(시스템+지시문+원문+설정집(TB)+누적출력)을 모사해
    회차·모델 기준 예상 토큰·비용·시간을 계산한다(러프하지만 실제와 근접)."""
    from .pipeline import estimate_pipeline_usage
    work = payload.get("work"); lang = payload.get("lang")
    version = payload.get("version") or None
    model = payload.get("model") or ""
    eids = payload.get("episodes", [])
    if not eids:
        return JSONResponse({"ok": False, "error": "회차를 선택하세요."}, status_code=400)
    try:
        pipe = Pipeline.from_config(CONFIG_PATH, work=work, lang=lang, version=version)
    except Exception as e:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": f"설정 로드 실패: {e}"}, status_code=400)
    nsteps = max(1, len(pipe.bundle.steps))
    # 단계마다 쓰일 모델('__set__'이면 세트 단계별 모델, 아니면 고른 모델 하나)
    override, _used, label = _app_model(model, pipe)
    step_models = [override or (st.model or pipe.default_model) for st in pipe.bundle.steps] or [label]
    glossary = _read_tb_text(work)  # 설정집(TB) — 실제 실행처럼 단계마다 재전송됨
    est_in = est_out = calls = 0
    read_ok = 0
    for eid in eids:
        pp = _episode_path(work, eid)
        src = ""
        if pp:
            try:
                src = read_text(str(pp)); read_ok += 1
            except Exception:
                src = ""
        i, o, c = estimate_pipeline_usage(pipe, src, glossary, step_models[0])
        est_in += i; est_out += o; calls += c
    # 비용·속도: 토큰을 단계 수로 나눠 단계별 모델 단가·속도로 합산(모델 하나면 기존과 같음)
    n_sm = len(step_models)
    cost = 0.0
    try:
        from .llm import load_litellm
        litellm = load_litellm()
        for m in step_models:
            pc, cc = litellm.cost_per_token(model=m, prompt_tokens=int(est_in / n_sm),
                                            completion_tokens=int(est_out / n_sm))
            cost += float(pc or 0) + float(cc or 0)
    except Exception:
        cost = 0.0
    # 시간: 호출당 지연(~2.5s) + 출력 토큰 처리량(~45토큰/s). 모델 속도에 따라 편차 큼.
    est_seconds = int(calls * 2.5 + sum((est_out / n_sm) / _model_tok_per_sec(m) for m in step_models))
    # 동시 실행이면 벽시계 시간은 대략 1/N (토큰·비용은 동일)
    _cc = _run_concurrency(payload)
    n_eps = max(1, len(payload.get("episodes", []) or []))
    est_seconds = int(est_seconds / min(_cc, n_eps)) if _cc > 1 else est_seconds
    return JSONResponse({"ok": True, "episodes": len(eids), "steps": nsteps,
                         "calls": calls, "read_ok": read_ok, "tb_used": bool(glossary),
                         "est_in": est_in, "est_out": est_out,
                         "est_cost": cost, "est_seconds": est_seconds})


# ── 자동화(n8n 등) API — 요청 1번 → JSON 1번(비스트리밍) ──────────
def _check_api_token(request: Request) -> JSONResponse | None:
    """자동화 API 인증. 토큰 설정 시 헤더 X-API-Key 로 검사. 배포(비번)인데 토큰 미설정이면 차단."""
    if API_TOKEN:
        supplied = ""
        if request is not None:
            supplied = request.headers.get("x-api-key", "") or request.query_params.get("api_key", "")
        if supplied != API_TOKEN:
            return JSONResponse({"ok": False, "error": "유효한 API 키가 필요합니다 (헤더 X-API-Key)."},
                                status_code=401)
        return None
    if APP_PASSWORD:  # 배포 서버인데 자동화 토큰 미설정 → 보안상 자동화 비활성
        return JSONResponse({"ok": False,
            "error": "자동화 API 가 비활성입니다. 서버에 MTPE_API_TOKEN 을 설정하세요."}, status_code=403)
    return None  # 로컬(비번·토큰 모두 없음)은 개방


@app.get("/api/automate/works")
def automate_works(request: Request) -> JSONResponse:
    """자동화용 — 작품/언어/버전/회차 목록(n8n 이 무엇을 번역할지 조회)."""
    err = _check_api_token(request)
    if err:
        return err
    works = []
    for b in list_bundles(_prompts_root()):
        works.append({
            "work": b["work"],
            "langs": b.get("langs", []),
            "episodes": [e.get("name") for e in _list_episodes(b["work"])],
        })
    return JSONResponse({"ok": True, "works": works})


@app.post("/api/automate/translate")
def automate_translate(request: Request, payload: dict = Body(...)) -> JSONResponse:
    """자동화용 — 회차 1개(또는 원문 텍스트)를 번역해 최종 결과를 단일 JSON 으로 반환.

    body:
      work, lang            (필수)  예: "장저견", "zh-ko"
      version               (선택)  미지정 시 최신
      model                 (선택)  기본 "mock". 실제 모델은 서버 env 에 키 필요
      episode               (원문 소스 ①) 라이브러리 회차 파일명. 주면 그 원문을 읽음
      source                (원문 소스 ②) 원문 텍스트 직접 전달(episode 없을 때)
      glossary              (선택)  설정집 텍스트 직접 전달(없으면 작품 TB 사용)
      save                  (선택, 기본 true) episode 일 때 output/<회차>/final.txt 저장
      include_steps         (선택, 기본 true) 단계별 결과 포함 여부
    """
    err = _check_api_token(request)
    if err:
        return err
    load_env_into_os()

    work = payload.get("work")
    lang = (payload.get("lang") or "").lower()
    version = payload.get("version") or None
    req_model = payload.get("model") or None   # 비우면 세트(meta)에 지정된 모델 사용
    episode = payload.get("episode")
    source = payload.get("source")
    glossary = payload.get("glossary")
    if not work or not lang:
        return JSONResponse({"ok": False, "error": "work, lang 이 필요합니다."}, status_code=400)

    # 원문 확보: episode 우선 → 없으면 source 텍스트
    if episode:
        p = _episode_path(work, episode)
        if not p:
            return JSONResponse({"ok": False, "error": "회차 원문을 찾을 수 없습니다."}, status_code=400)
        src_text = read_text(str(p))
    elif source:
        src_text = source
    else:
        return JSONResponse({"ok": False, "error": "episode 또는 source 중 하나가 필요합니다."},
                            status_code=400)

    # 설정집: 직접 전달 우선 → 없으면 작품 TB(회차 기반일 때)
    tb_text = glossary if glossary is not None else (_read_tb_text(work) if episode else "")

    try:
        pipe = Pipeline.from_config(CONFIG_PATH, work=work, lang=lang, version=version)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": f"프롬프트 번들을 찾을 수 없습니다: {exc}"}, status_code=400)
    model, used_models = _resolve_run_model(req_model, pipe)
    missing = _missing_keys(used_models)
    if missing:
        return JSONResponse({"ok": False,
            "error": f"{', '.join(missing)} 가 서버에 설정되지 않았습니다(서버 .env 에 저장하세요)."}, status_code=400)

    try:
        llm = _mock_llm if model == "mock" else None
        steps = []
        for r in pipe.run_iter(src_text, tb_text, model_override=model, llm=llm):
            steps.append({"id": r.id, "name": r.name, "chars": len(r.output),
                          "skipped": r.skipped, "error": r.error, "output": r.output})
        final = pipe.final_output
        bver = pipe.bundle.version
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": str(exc)}, status_code=400)

    saved = None
    if episode and payload.get("save", True):
        outd = _work_dir(work) / "output" / _run_tag(payload.get("model") or "+".join(used_models)) / Path(episode).stem
        outd.mkdir(parents=True, exist_ok=True)
        (outd / "final.txt").write_text(final, encoding="utf-8")
        saved = str(outd / "final.txt")

    result = {"ok": True, "work": work, "lang": lang, "version": bver,
              "episode": episode, "model": " + ".join(used_models), "final": final, "saved": saved}
    if payload.get("include_steps", True):
        result["steps"] = steps
    return JSONResponse(result)


# ═══════════════════════════════════════════════════════════════════
# 자동화 배치 API (n8n 용) — 드라이브 배치 폴더 하나 = 배치 하나
#   POST /api/automate/tb        TB(xlsx) 교체 (+ 보낼 시트 선택)
#   POST /api/automate/episodes  배치 폴더의 회차 파일 등록 → works/<작품>/episodes/<배치>/
#   POST /api/automate/batch     배치 실행 시작(즉시 batch_id 반환, 백그라운드 동시 N개)
#   GET  /api/automate/batch/{id}          진행 상태
#   GET  /api/automate/batch/{id}/file     회차 결과 파일 내려받기 (kind=docx|txt)
#   POST /api/automate/batch/{id}/cancel   아직 시작 안 한 회차 취소
#   GET  /api/automate/health    연결 테스트
# 상태는 메모리 + works/<작품>/output/<배치>/_batch.json 에 기록(서버 재시작 후에도 조회 가능).
# ═══════════════════════════════════════════════════════════════════

_BATCHES: dict[str, dict] = {}
_BATCH_LOCK = __import__("threading").Lock()
_BATCH_ROOT_NAME = "_batches"   # works/_batches/<batch_id>.json 인덱스(작품 모를 때 조회용)


def _safe_name(s: str) -> str:
    return re.sub(r'[\\/:*?"<>|]', "", str(s or "")).strip()


def _out_base(safe_work: str, stem: str) -> str:
    """결과 파일명 앞부분 '작품명_회차'. 원문 파일명이 이미 작품명으로 시작하면 작품명을 다시 붙이지 않는다.
    (예: 권총지오작의비_EP342 → '권총지오작의비_EP342', 1화 → '란가_1화'). 맥 자모 분리(NFD) 이름도 같게 본다."""
    import unicodedata as _ud
    w = _ud.normalize("NFC", str(safe_work or "")).strip()
    s = _ud.normalize("NFC", str(stem or "")).strip()
    if w and s.startswith(w):
        return s
    return f"{safe_work}_{stem}"


def _batch_ep_dir(work: str, batch: str) -> Path:
    return _work_dir(work) / "episodes" / _safe_seg(batch)



def _run_tag(model: str) -> str:
    """실행 단위 폴더명: 20261013_1432_gpt-5.6 (모델명은 파일명에 안전한 문자만)."""
    import re as _r
    from datetime import datetime as _dt
    m = _r.sub(r"[^A-Za-z0-9.\-]+", "-", (model or "model").split("/")[-1]).strip("-")[:40]
    return f"{_dt.now():%Y%m%d_%H%M}_{m}"


def _latest_episode_dir(work: str, stem: str) -> Path | None:
    """output/<실행폴더>/<회차> 중 가장 최근 실행의 회차 폴더. 구버전 output/<회차> 도 폴백."""
    root = _work_dir(work) / "output"
    if not root.is_dir():
        return None
    cands = []
    for d in root.iterdir():
        if d.is_dir():
            ep = d / stem
            if ep.is_dir() and (ep / "final.txt").exists():
                cands.append(ep)
    if cands:
        # 실행 폴더명이 YYYYmmdd_HHMM 로 시작하므로 이름 정렬이 곧 시간 순(동률·mtime 오차 방지)
        return max(cands, key=lambda d: (d.parent.name, d.stat().st_mtime))
    legacy = root / stem
    return legacy if (legacy / "final.txt").exists() else None


def _batch_out_dir(work: str, batch: str) -> Path:
    return _work_dir(work) / "output" / _safe_seg(batch)


def _batch_index_path(batch_id: str) -> Path:
    return WORKS_ROOT / _BATCH_ROOT_NAME / f"{_safe_seg(batch_id)}.json"


def _batch_save(st: dict) -> None:
    """상태를 파일로 저장(메모리 사본과 별개로 재시작 후 조회용)."""
    try:
        data = json.dumps(st, ensure_ascii=False, indent=1)
        outd = _batch_out_dir(st["work"], st["batch"])
        outd.mkdir(parents=True, exist_ok=True)
        (outd / "_batch.json").write_text(data, encoding="utf-8")
        ip = _batch_index_path(st["batch_id"])
        ip.parent.mkdir(parents=True, exist_ok=True)
        ip.write_text(data, encoding="utf-8")
    except Exception:  # noqa: BLE001
        pass


def _batch_get(batch_id: str) -> dict | None:
    with _BATCH_LOCK:
        st = _BATCHES.get(batch_id)
    if st:
        return st
    ip = _batch_index_path(batch_id)
    if ip.exists():
        try:
            st = json.loads(ip.read_text(encoding="utf-8"))
            # 서버가 재시작됐다면 '실행 중'이던 배치는 끊긴 것
            if st.get("status") in ("running", "queued"):
                st["status"] = "interrupted"
                st["error"] = "서버가 재시작되어 실행이 중단되었습니다. 미완료 회차만 다시 요청하세요."
                for e in st.get("episodes", []):
                    if e.get("status") in ("running", "queued"):
                        e["status"] = "interrupted"
            return st
        except Exception:  # noqa: BLE001
            return None
    return None


def _batch_public(st: dict) -> dict:
    """응답용(내부 필드 제외) + 집계."""
    eps = st.get("episodes", [])
    cnt = {k: sum(1 for e in eps if e.get("status") == k)
           for k in ("queued", "running", "done", "failed", "cancelled", "interrupted")}
    out = {k: v for k, v in st.items() if not k.startswith("_")}
    out["counts"] = cnt
    out["total"] = len(eps)
    out["progress"] = f"{cnt['done'] + cnt['failed'] + cnt['cancelled']}/{len(eps)}"
    return out


@app.get("/api/automate/health")
def automate_health(request: Request) -> JSONResponse:
    """연결 테스트: 토큰·데이터 폴더·키 상태·기본 모델."""
    err = _check_api_token(request)
    if err:
        return err
    load_env_into_os()
    cfg = _load_config()
    keys = {env: bool(os.environ.get(env)) for env in sorted(set(PROVIDER_KEYS.values()))}
    return JSONResponse({"ok": True, "data_dir": str(DATA_ROOT),
                         "default_model": cfg.get("default_model"),
                         "concurrency": _run_concurrency(None),
                         "keys": keys,
                         "works": [b["work"] for b in list_bundles(_prompts_root())]})


@app.post("/api/automate/tb")
async def automate_tb(request: Request, work: str = Form(...), file: UploadFile = File(...),
                      tb_sheets: str = Form("")) -> JSONResponse:
    """TB 교체(최신 1개만 유지) + AI 에 보낼 시트 선택(쉼표 구분, 비우면 전체)."""
    err = _check_api_token(request)
    if err:
        return err
    try:
        _safe_seg(work)
        name = _safe_seg(Path(file.filename or "TB.xlsx").name)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    d = _work_dir(work) / "tb"
    if d.exists():
        for f in d.iterdir():
            if f.is_file():
                f.unlink()
    d.mkdir(parents=True, exist_ok=True)
    data = await file.read()
    # 구글 드라이브 내보내기 등으로 확장자가 없을 때 xlsx 로 보정 (ZIP 매직바이트 PK\x03\x04).
    # 확장자가 없으면 _read_tb_text 가 텍스트로 읽어 UnicodeDecodeError 가 남.
    if not name.lower().endswith((".xlsx", ".xlsm", ".xls")) and data[:4] == b"PK\x03\x04":
        name = name + ".xlsx"
    (d / name).write_bytes(data)
    cfg = _read_lib_cfg(work)
    sheets_all = _tb_sheets(d / name)
    want = [s.strip() for s in (tb_sheets or "").split(",") if s.strip()]
    # 탭 이름 별칭 인식: '인물,용어,호칭' 으로 적어도 Characters/Term Localizations 탭을 같은 탭으로 찾음
    from .io_utils import tb_sheet_matches
    missing = [s for s in want if not any(tb_sheet_matches(t, s) for t in sheets_all)]
    if want and not missing:
        cfg["tb_sheets"] = want
    else:
        cfg.pop("tb_sheets", None)
    _write_lib_cfg(work, cfg)
    _sel = cfg.get("tb_sheets")
    return JSONResponse({"ok": True, "tb": name, "sheets": sheets_all,
                         "selected": ([t for t in sheets_all if any(tb_sheet_matches(t, w) for w in _sel)]
                                      if _sel else sheets_all),
                         "warning": (f"없는 시트 무시하고 전체 사용: {missing}" if missing else None),
                         "chars": len(_read_tb_text(work))})


@app.post("/api/automate/episodes")
async def automate_episodes(request: Request, work: str = Form(...), batch: str = Form(...),
                            files: list[UploadFile] = File(default=[]),
                            file: UploadFile | None = File(default=None),
                            replace: str = Form("false")) -> JSONResponse:
    """배치 폴더의 회차 파일을 works/<작품>/episodes/<배치>/ 에 저장.
    n8n 처럼 파일을 하나씩 올릴 때는 먼저 /api/automate/episodes/clear 를 1회 호출한 뒤 file 필드로 반복 호출.
    replace=true 면 이 호출 전에 배치 폴더를 비움(기본 false)."""
    err = _check_api_token(request)
    if err:
        return err
    try:
        _safe_seg(work)
        d = _batch_ep_dir(work, batch)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    if d.exists() and str(replace).lower() in ("1", "true", "yes"):
        for f in d.iterdir():
            if f.is_file():
                f.unlink()
    d.mkdir(parents=True, exist_ok=True)
    saved, skipped = [], []
    if file is not None:
        files = list(files) + [file]
    if not files:
        return JSONResponse({"ok": False, "error": "files 또는 file 이 필요합니다."}, status_code=400)
    for uf in files:
        try:
            name = _safe_seg(Path(uf.filename or "").name)
        except ValueError:
            skipped.append(uf.filename); continue
        if Path(name).suffix.lower() not in SOURCE_EXTS:
            skipped.append(name); continue
        (d / name).write_bytes(await uf.read())
        saved.append(name)
    saved.sort(key=_natkey)
    return JSONResponse({"ok": True, "work": work, "batch": batch,
                         "episodes": saved, "skipped": skipped, "count": len(saved)})


@app.post("/api/automate/episodes/clear")
def automate_episodes_clear(request: Request, payload: dict = Body(...)) -> JSONResponse:
    """배치 회차 폴더 비우기(n8n 이 파일을 하나씩 올리기 전에 1회 호출). body: work, batch"""
    err = _check_api_token(request)
    if err:
        return err
    try:
        d = _batch_ep_dir(payload.get("work") or "", payload.get("batch") or "")
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    n = 0
    if d.exists():
        for f in d.iterdir():
            if f.is_file():
                f.unlink(); n += 1
    d.mkdir(parents=True, exist_ok=True)
    return JSONResponse({"ok": True, "removed": n, "dir": str(d)})


def _batch_list_episodes(work: str, batch: str) -> list[str]:
    d = _batch_ep_dir(work, batch)
    if not d.is_dir():
        return []
    return sorted((f.name for f in d.iterdir()
                   if f.is_file() and f.suffix.lower() in SOURCE_EXTS), key=_natkey)


@app.post("/api/automate/batch")
def automate_batch_start(request: Request, payload: dict = Body(...)) -> JSONResponse:
    """배치 실행 시작. 즉시 batch_id 를 돌려주고 백그라운드에서 회차 N개 동시 실행.

    body: work, lang (필수) · batch (필수: 배치 폴더명) · version · model · concurrency
          · episodes (선택: 파일명 목록. 없으면 episodes/<batch>/ 전체)
    """
    err = _check_api_token(request)
    if err:
        return err
    load_env_into_os()
    work = payload.get("work"); lang = (payload.get("lang") or "").lower()
    batch = payload.get("batch"); version = payload.get("version") or None
    req_model = payload.get("model") or None   # 비우면 세트(meta)에 지정된 모델 사용
    concurrency = _run_concurrency(payload)
    if not work or not lang or not batch:
        return JSONResponse({"ok": False, "error": "work, lang, batch 가 필요합니다."}, status_code=400)
    try:
        _safe_seg(work); _safe_seg(batch)
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    eids = payload.get("episodes") or _batch_list_episodes(work, batch)
    if not eids:
        return JSONResponse({"ok": False, "error": f"배치 '{batch}' 에 회차 파일이 없습니다. /api/automate/episodes 로 먼저 등록하세요."},
                            status_code=400)
    # 번들 확인(작품/언어/버전 오타를 시작 전에 잡음)
    try:
        pipe0 = Pipeline.from_config(CONFIG_PATH, work=work, lang=lang, version=version)
        bver = pipe0.bundle.version
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": f"프롬프트 번들을 찾을 수 없습니다: {exc}"}, status_code=400)
    model_override, used_models = _resolve_run_model(req_model, pipe0)
    model = " + ".join(used_models)   # 상태·로그 표시용
    missing = _missing_keys(used_models)
    if missing:
        return JSONResponse({"ok": False, "error": f"{', '.join(missing)} 가 서버 .env 에 없습니다."}, status_code=400)
    # 같은 작품·배치가 실행 중이면 중복 시작 막기
    with _BATCH_LOCK:
        for st0 in _BATCHES.values():
            if st0["work"] == work and st0["batch"] == batch and st0["status"] in ("queued", "running"):
                return JSONResponse({"ok": False, "error": "이미 실행 중인 배치입니다.",
                                     "batch_id": st0["batch_id"]}, status_code=409)

    from datetime import datetime as _dt
    # URL 에 그대로 쓰도록 ASCII 만(작품·배치명은 상태 안에 있음)
    import secrets as _secrets
    batch_id = f"b{_dt.now():%Y%m%d_%H%M%S}_{_secrets.token_hex(2)}"
    tb = _tb_path(work)
    tb_text = _read_tb_text(work)
    st = {
        "ok": True, "batch_id": batch_id, "work": work, "lang": lang, "batch": batch,
        "version": bver, "model": model, "model_override": model_override,
        "model_source": ("지시서" if req_model else "세트(meta)"),
        "concurrency": min(concurrency, len(eids)),
        "tb": (tb.name if tb else None), "tb_chars": len(tb_text),
        "tb_sheets": _read_lib_cfg(work).get("tb_sheets"),
        "status": "queued", "started_at": _dt.now().isoformat(timespec="seconds"),
        "finished_at": None, "wall_seconds": None, "error": None,
        "totals": {"seconds": 0.0, "in_tokens": 0, "out_tokens": 0, "cost": 0.0},
        "output_dir": str(_batch_out_dir(work, batch)),
        "episodes": [{"name": e, "index": i, "status": "queued", "error": None,
                      "seconds": None, "in_tokens": None, "out_tokens": None, "cost": None,
                      "txt": None, "docx": None, "steps": None} for i, e in enumerate(eids)],
        "_cancel": False,
    }
    with _BATCH_LOCK:
        _BATCHES[batch_id] = st
    _batch_save(st)

    import threading as _threading
    _threading.Thread(target=_batch_runner, args=(st, tb_text), daemon=True,
                      name=f"batch-{batch_id}").start()
    return JSONResponse({"ok": True, "batch_id": batch_id, "total": len(eids),
                         "version": bver, "model": model, "concurrency": st["concurrency"],
                         "tb": st["tb"], "poll": f"/api/automate/batch/{batch_id}"})


def _batch_runner(st: dict, tb_text: str) -> None:
    """배치 백그라운드 실행(회차 N개 동시). 상태를 st 에 갱신하고 파일로 저장."""
    import threading as _threading
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime as _dt
    from .logbuf import set_context as _set_ctx, log as _log

    work, lang, batch = st["work"], st["lang"], st["batch"]
    version = st["version"]; model = st["model"]
    # model_override: None=세트 단계별 모델 사용(구버전 상태 파일은 model 을 그대로 강제)
    override = st["model_override"] if "model_override" in st else model
    out_root = _batch_out_dir(work, batch); out_root.mkdir(parents=True, exist_ok=True)
    safe_work = _safe_name(work) or "WORK"
    llm = _mock_llm if override == "mock" else None
    lock = _threading.Lock()
    t0 = time.time()
    st["status"] = "running"; _batch_save(st)
    _log(f"■ 배치 시작 [{st['batch_id']}] · {len(st['episodes'])}회차 · 동시 {st['concurrency']} · {model}")

    def worker(ep: dict):
        name = ep["name"]
        _set_ctx(f"{batch}/{Path(name).stem}")
        try:
            if st.get("_cancel"):
                ep["status"] = "cancelled"; return
            src = _batch_ep_dir(work, batch) / _safe_seg(name)
            if not src.exists():
                p2 = _episode_path(work, name)  # 배치 폴더에 없으면 일반 라이브러리에서
                if not p2:
                    raise FileNotFoundError(f"원문 파일 없음: {name}")
                src = p2
            ep["status"] = "running"; _batch_save(st)
            source = read_text(str(src))

            def attempt() -> dict:
                pipe = Pipeline.from_config(CONFIG_PATH, work=work, lang=lang, version=version)
                a = {"sec": 0.0, "tin": 0, "tout": 0, "cost": 0.0, "steps": [], "step_outputs": []}
                for r in pipe.run_iter(source, tb_text, model_override=override, llm=llm):
                    a["sec"] += r.seconds; a["tin"] += r.in_tokens
                    a["tout"] += r.out_tokens; a["cost"] += r.cost
                    a["steps"].append({"id": r.id, "name": r.name, "chars": len(r.output),
                                       "skipped": r.skipped, "error": r.error,
                                       "seconds": round(r.seconds, 1), "cost": r.cost})
                    a["step_outputs"].append({"id": r.id, "name": r.name, "model": r.model,
                                              "output": r.output})
                a["final"] = pipe.final_output
                a["truncated"] = list(getattr(pipe, "truncated_steps", []) or [])
                return a

            # 자동 점검·재추출(postcheck): 번역 안 된 원문 줄·본문 빈 줄·출력 잘림이 있으면 그 회차만 다시 추출.
            # 여러 번 돌렸으면 문제가 가장 적은 결과를 고르고, 마지막에 자동 정리(그 줄들 삭제)를 한다.
            res = _run_with_postcheck(attempt, lang, can_retry=llm is None,
                                      cancelled=lambda: bool(st.get("_cancel")))
            tries, best, final, note = res["tries"], res["best"], res["final"], res["note"]
            if res["info"]:
                ep["postcheck"] = {k: v for k, v in res["info"].items() if k != "extra_cost"}
            sec = sum(t["sec"] for t in tries); tin = sum(t["tin"] for t in tries)
            tout = sum(t["tout"] for t in tries); cost = sum(t["cost"] for t in tries)
            stem = Path(name).stem
            outd = out_root / stem; outd.mkdir(parents=True, exist_ok=True)
            (outd / "final.txt").write_text(final, encoding="utf-8")
            # 단계별 결과도 보관(재검토·비교용). 정리 전 원본·쓰지 않은 시도도 함께.
            try:
                (outd / "steps.json").write_text(json.dumps(
                    best["step_outputs"], ensure_ascii=False, indent=1), encoding="utf-8")
            except Exception:  # noqa: BLE001
                pass
            _save_postcheck_files(outd, res)
            _postcheck_history(work, "n8n 배치", f"{batch} ({st['batch_id']})", name, res)
            doc_name = f"{_out_base(safe_work, stem)}.docx"
            try:
                import docx as _docx
                _d = _docx.Document()
                _add_doc_paragraphs(_d, final, lang=lang, work=work, episode=name)
                _d.save(str(outd / doc_name))
                ep["docx"] = doc_name
            except Exception as exc:  # noqa: BLE001
                _log(f"⚠ docx 저장 실패 · {exc}")
                ep["docx"] = None
            ep["txt"] = "final.txt"
            ep.update({"status": "done", "seconds": round(sec, 1), "in_tokens": tin,
                       "out_tokens": tout, "cost": round(cost, 4), "steps": best["steps"],
                       "chars": len(final)})
            if note:
                ep["note"] = note
            with lock:
                st["totals"]["seconds"] += sec; st["totals"]["in_tokens"] += tin
                st["totals"]["out_tokens"] += tout; st["totals"]["cost"] += cost
        except Exception as exc:  # noqa: BLE001
            _log(f"✖ 회차 실패 · {str(exc)[:200]}")
            ep["status"] = "failed"; ep["error"] = str(exc)[:500]
        finally:
            _set_ctx(None)
            _batch_save(st)

    try:
        with ThreadPoolExecutor(max_workers=st["concurrency"], thread_name_prefix="mtpe-batch") as pool:
            list(pool.map(worker, st["episodes"]))
    except Exception as exc:  # noqa: BLE001
        st["error"] = str(exc)
    st["wall_seconds"] = round(time.time() - t0, 1)
    st["finished_at"] = _dt.now().isoformat(timespec="seconds")
    st["totals"]["cost"] = round(st["totals"]["cost"], 4)
    st["totals"]["seconds"] = round(st["totals"]["seconds"], 1)
    n_fail = sum(1 for e in st["episodes"] if e["status"] == "failed")
    n_done = sum(1 for e in st["episodes"] if e["status"] == "done")
    # 자동 재추출 뒤에도 남은 확인 사항(잘림 등)은 n8n 이 시트 '오류메시지'·슬랙에 싣는 st.error 로 전달.
    # (n8n 은 st.error 가 있으면 그것만 쓰므로 실패 회차 사유도 함께 넣는다)
    notes = [f"{e['name']}: 확인 필요 — {e['note']}" for e in st["episodes"] if e.get("note")]
    if notes and not st.get("error"):
        fails = [f"{e['name']}: {e.get('error') or ''}" for e in st["episodes"] if e["status"] != "done"]
        st["error"] = " | ".join(fails + notes)
    if st.get("_cancel"):
        st["status"] = "cancelled"
    elif n_fail == 0:
        st["status"] = "done"
    elif n_done == 0:
        st["status"] = "failed"
    else:
        st["status"] = "partial"
    _batch_save(st)
    _log(f"■ 배치 종료 [{st['batch_id']}] · {st['status']} · 완료 {n_done} 실패 {n_fail} · 실제 {st['wall_seconds']}초")


@app.get("/api/automate/batch/{batch_id}")
def automate_batch_status(request: Request, batch_id: str) -> JSONResponse:
    err = _check_api_token(request)
    if err:
        return err
    st = _batch_get(batch_id)
    if not st:
        return JSONResponse({"ok": False, "error": "배치를 찾을 수 없습니다."}, status_code=404)
    return JSONResponse(_batch_public(st))


@app.get("/api/automate/batches")
def automate_batches(request: Request, work: str = "", limit: int = 20) -> JSONResponse:
    """최근 배치 목록(인덱스 파일 기준)."""
    err = _check_api_token(request)
    if err:
        return err
    d = WORKS_ROOT / _BATCH_ROOT_NAME
    items = []
    if d.is_dir():
        for f in sorted(d.glob("*.json"), key=lambda p: p.stat().st_mtime, reverse=True):
            st = _batch_get(f.stem)
            if st and (not work or st.get("work") == work):
                pub = _batch_public(st); pub.pop("episodes", None); items.append(pub)
            if len(items) >= limit:
                break
    return JSONResponse({"ok": True, "batches": items})


@app.get("/api/automate/batch/{batch_id}/file")
def automate_batch_file(request: Request, batch_id: str, episode: str, kind: str = "docx"):
    """회차 결과 파일. kind=docx|txt|steps"""
    err = _check_api_token(request)
    if err:
        return err
    st = _batch_get(batch_id)
    if not st:
        return JSONResponse({"ok": False, "error": "배치를 찾을 수 없습니다."}, status_code=404)
    ep = next((e for e in st["episodes"] if e["name"] == episode), None)
    if not ep or ep.get("status") != "done":
        return JSONResponse({"ok": False, "error": "완료된 회차가 아닙니다."}, status_code=404)
    outd = _batch_out_dir(st["work"], st["batch"]) / Path(episode).stem
    if kind == "txt":
        p = outd / "final.txt"; media = "text/plain; charset=utf-8"
        dl = f"{_out_base(_safe_name(st['work']), Path(episode).stem)}.txt"
    elif kind == "steps":
        p = outd / "steps.json"; media = "application/json"
        dl = f"{_out_base(_safe_name(st['work']), Path(episode).stem)}_steps.json"
    else:
        if not ep.get("docx"):
            return JSONResponse({"ok": False, "error": "docx 가 없습니다(txt 로 받으세요)."}, status_code=404)
        p = outd / ep["docx"]; media = "application/vnd.openxmlformats-officedocument.wordprocessingml.document"
        dl = ep["docx"]
    if not p.exists():
        return JSONResponse({"ok": False, "error": "파일이 없습니다."}, status_code=404)
    return FileResponse(str(p), media_type=media, filename=dl)


@app.post("/api/automate/batch/{batch_id}/cancel")
def automate_batch_cancel(request: Request, batch_id: str) -> JSONResponse:
    """아직 시작하지 않은 회차를 취소(진행 중인 회차는 끝까지 감)."""
    err = _check_api_token(request)
    if err:
        return err
    with _BATCH_LOCK:
        st = _BATCHES.get(batch_id)
    if not st:
        return JSONResponse({"ok": False, "error": "실행 중인 배치가 아닙니다."}, status_code=404)
    st["_cancel"] = True
    _batch_save(st)
    return JSONResponse({"ok": True, "batch_id": batch_id, "message": "대기 중 회차를 취소합니다."})



# ── 프롬프트 튜닝 (단계별 결과 보며 프롬프트 개선) ───────────────

def _build_tune_pipeline(payload: dict):
    """화면의 편집 중인 단계 구성으로 인메모리 파이프라인을 만든다.

    반환: (Pipeline, {단계id: 프롬프트텍스트})
    """
    cfg = _load_config()
    steps: list[Step] = []
    overrides: dict[int, str] = {}
    for s in payload.get("steps", []):
        sid = int(s["id"])
        steps.append(Step(
            id=sid,
            name=s.get("name", f"STEP {sid}"),
            file=f"step{sid}.txt",
            inputs=list(s.get("inputs", [])),
            model=(s.get("model") or None),
            extract=(s.get("extract") or None),
            is_final=bool(s.get("final")),
        ))
        overrides[sid] = s.get("content", "")
    if steps and not any(st.is_final for st in steps):
        steps[-1].is_final = True
    bundle = Bundle(
        work=payload.get("work", "?"), lang=payload.get("lang", "?"),
        version=payload.get("version", "?"), path=ROOT,
        source_lang=payload.get("source_lang", "auto"),
        target_lang=payload.get("target_lang", "한국어"),
        steps=steps,
    )
    return Pipeline(cfg, ROOT, bundle), overrides


@app.post("/api/tune")
def tune(payload: dict = Body(...)) -> StreamingResponse:
    """샘플 회차에 대해 편집 중인 프롬프트로 시험 실행. 단계별 출력+보낸 프롬프트 스트리밍."""
    load_env_into_os()
    model = payload.get("model") or "mock"

    def emit(obj):
        return json.dumps(obj, ensure_ascii=False) + "\n"

    def stream():
        try:
            if not payload.get("steps"):
                yield emit({"type": "error", "message": "단계가 없습니다."})
                return
            # '__set__'이면 편집 중인 단계별 '사용 모델'로, 아니면 고른 모델로 전 단계
            pipe, overrides = _build_tune_pipeline(payload)
            override, used, label = _app_model(model, pipe)
            missing = _missing_keys(used)
            if missing:
                yield emit({"type": "error",
                            "message": f"{', '.join(missing)} 가 설정되지 않았습니다. 번역 탭에서 키를 저장하세요."})
                return

            raw_source = (payload.get("source") or "").strip()
            if raw_source:
                source = raw_source
            else:
                ep = payload.get("episode")
                ep_work = payload.get("episode_work") or payload.get("work")  # 회차는 번역 탭 작품 밑에 있을 수 있음
                p = _episode_path(ep_work, ep) if ep else None
                if not p:
                    yield emit({"type": "error", "message": "시험할 회차(원문)를 선택하세요."})
                    return
                source = read_text(str(p))

            # 설정집도 회차가 속한 작품 것을 우선 사용(없으면 프롬프트 세트 작품 것)
            tb_text = _read_tb_text(payload.get("episode_work") or payload.get("work")) or _read_tb_text(payload.get("work"))
            llm = _mock_llm if used == ["mock"] else None
            from_step = int(payload.get("from_step") or 0)
            seed = payload.get("seed") or {}

            yield emit({"type": "start", "from_step": from_step, "model": label})
            for r in pipe.run_iter(source, tb_text, model_override=override, llm=llm,
                                   prompt_overrides=overrides, seed_artifacts=seed,
                                   start_from=from_step):
                yield emit({"type": "step", "id": r.id, "name": r.name, "model": r.model,
                            "chars": len(r.output), "output": r.output,
                            "prompt": r.user_prompt})
            yield emit({"type": "done", "final": pipe.final_output})
        except Exception as exc:  # noqa: BLE001
            yield emit({"type": "error", "message": str(exc)})

    return StreamingResponse(stream(), media_type="application/x-ndjson")


# ── MT 추출본 평가 시트 자동 기입 ────────────────────────────

@app.post("/api/eval-sheet")
def eval_sheet(payload: dict = Body(...)) -> JSONResponse:
    """번역 완료된 회차를 v2 평가표(.xlsx)로 생성. 원문+MT 정렬 후 템플릿 기입."""
    load_env_into_os()
    from .evaluation.align import align, naive_align
    from .evaluation.sheet import TEMPLATES, generate_files

    work = payload.get("work")
    lang = normalize_lang(payload.get("lang"))   # ko-EN → ko-en, 구표기 ko-jp → ko-ja(ISO 639-1)
    version = (payload.get("version") or "v1").lower()
    episode = payload.get("episode")
    mode = payload.get("output_mode", "single")
    model = payload.get("model") or "mock"

    if not work or not episode:
        return JSONResponse({"ok": False, "error": "작품/회차가 필요합니다."}, status_code=400)
    if lang not in TEMPLATES:
        return JSONResponse({"ok": False,
            "error": f"'{lang}' 언어쌍은 평가표 템플릿이 없습니다. (한일 ko-ja / 한영 ko-en 만 지원)"},
            status_code=400)

    ep_path = _episode_path(work, episode)
    if not ep_path:
        return JSONResponse({"ok": False, "error": "회차 원문을 찾을 수 없습니다."}, status_code=400)
    source = read_text(str(ep_path))

    _epd = _latest_episode_dir(work, Path(episode).stem)
    final_path = (_epd / "final.txt") if _epd else (_work_dir(work) / "output" / Path(episode).stem / "final.txt")
    if not final_path.exists():
        return JSONResponse({"ok": False,
            "error": "이 회차의 번역 결과(final.txt)가 없습니다. 먼저 번역하세요."}, status_code=400)
    mt = final_path.read_text(encoding="utf-8")

    model_name = model
    if model == SET_MODEL:
        # 세트 단계별 모델: 문장 정렬은 최종 단계 모델로, 평가표 모델명 칸에는 쓰인 모델 전부
        try:
            _pipe = Pipeline.from_config(CONFIG_PATH, work=work, lang=lang, version=version)
            _ov, _used, model_name = _app_model(model, _pipe)
            _fin = next((st for st in _pipe.bundle.steps if st.is_final), _pipe.bundle.steps[-1])
            model = _ov or _fin.model or _pipe.default_model
        except Exception as exc:  # noqa: BLE001
            return JSONResponse({"ok": False, "error": f"세트 지정 모델 확인 실패: {exc}"}, status_code=400)

    need = required_key_for(model)
    if model != "mock" and need and not os.environ.get(need):
        return JSONResponse({"ok": False,
            "error": f"{need} 가 설정되지 않았습니다."}, status_code=400)

    try:
        aligned = naive_align(source, mt) if model == "mock" else align(source, mt, model=model)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": f"정렬 실패: {exc}"}, status_code=400)

    data = {
        "work_id": work,
        "work_title": payload.get("work_title", work),
        "language_pair": lang,
        "prompt_version": payload.get("prompt_version", version),
        "model_name": model_name,
        "chapter_range": payload.get("chapter_range", Path(episode).stem),
        "extraction_date": payload.get("extraction_date") or date.today().isoformat(),
        "source_sentences": aligned["source_sentences"],
        "mt_sentences": aligned["mt_sentences"],
        "scene_breakdown": aligned.get("scene_breakdown", []),
        "output_mode": mode,
        "samples_per_scene": int(payload.get("samples_per_scene", 3) or 3),
    }
    try:
        res = generate_files(data)
    except Exception as exc:  # noqa: BLE001
        return JSONResponse({"ok": False, "error": f"평가표 생성 실패: {exc}"}, status_code=400)

    out_dir = _work_dir(work) / "eval" / Path(episode).stem
    out_dir.mkdir(parents=True, exist_ok=True)
    files = []
    stem = Path(episode).stem
    for fname, blob in res.files:
        (out_dir / fname).write_bytes(blob)
        files.append({
            "filename": fname,
            "size_kb": round(len(blob) / 1024),
            "url": f"/api/eval-download?work={quote(work)}&episode={quote(stem)}&name={quote(fname)}",
        })
    return JSONResponse({"ok": True, "files": files, "warnings": res.warnings,
                         "dir": str(out_dir)})


@app.get("/api/log")
def api_log(since: int = 0):
    """앱 콘솔용 통신 로그(증분). since 이후의 줄만 반환."""
    from .logbuf import since as _since
    seq, lines = _since(int(since or 0))
    return JSONResponse({"seq": seq, "lines": lines})


@app.post("/api/log/clear")
def api_log_clear():
    from .logbuf import clear
    clear()
    return JSONResponse({"ok": True})


@app.get("/api/eval-download")
def eval_download(work: str, episode: str, name: str):
    """생성된 평가표 파일 다운로드."""
    try:
        fp = _work_dir(work) / "eval" / _safe_seg(episode) / _safe_seg(name)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    if not fp.exists():
        return JSONResponse({"error": "파일을 찾을 수 없습니다."}, status_code=404)
    return FileResponse(
        str(fp), filename=name,
        media_type="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    )


@app.post("/api/export-docx")
def export_docx(payload: dict = Body(...)) -> JSONResponse:
    """최종 번역 결과를 Word(.docx) 로 저장하고 다운로드 URL 을 반환."""
    import re as _re

    import docx  # python-docx

    work = payload.get("work")
    episode = payload.get("episode")
    text = payload.get("text") or ""
    if not work or not episode:
        return JSONResponse({"ok": False, "error": "작품/회차가 필요합니다."}, status_code=400)
    stem = Path(episode).stem
    safe_work = _re.sub(r'[\\/:*?"<>|]', "", str(work)).strip() or "WORK"
    from datetime import datetime as _dt
    fname = f"{_out_base(safe_work, stem)}_{_dt.now():%Y%m%d_%H%M}.docx"
    try:
        out_dir = _latest_episode_dir(work, _safe_seg(stem)) or (_work_dir(work) / "output" / _run_tag("manual") / _safe_seg(stem))
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    out_dir.mkdir(parents=True, exist_ok=True)
    doc = docx.Document()
    _add_doc_paragraphs(doc, text, lang=payload.get("lang"), work=work, episode=stem)
    doc.save(str(out_dir / fname))
    rel = out_dir.relative_to(_work_dir(work) / "output").as_posix()
    return JSONResponse({"ok": True, "filename": fname, "dir": str(out_dir),
        "url": f"/api/export-docx-download?work={quote(work)}&episode={quote(rel)}&name={quote(fname)}"})


@app.get("/api/export-docx-download")
def export_docx_download(work: str, episode: str, name: str):
    """생성된 최종 결과 Word 파일 다운로드."""
    try:
        parts = [_safe_seg(p) for p in str(episode).split("/") if p]
        fp = _work_dir(work) / "output"
        for p in parts:
            fp = fp / p
        fp = fp / _safe_seg(name)
        if not fp.exists():  # 구경로/최신 실행 폴백
            d = _latest_episode_dir(work, parts[-1]) if parts else None
            if d and (d / _safe_seg(name)).exists():
                fp = d / _safe_seg(name)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    if not fp.exists():
        return JSONResponse({"error": "파일을 찾을 수 없습니다."}, status_code=404)
    return FileResponse(
        str(fp), filename=name,
        media_type="application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    )


@app.post("/api/export-zip")
def export_zip(payload: dict = Body(...)) -> JSONResponse:
    """한 번에 뽑은 여러 회차의 최종 결과를 ZIP(회차별 .docx 또는 .txt)으로 묶어 저장."""
    import io as _io
    import re as _re
    import zipfile
    from datetime import datetime

    import docx  # python-docx

    work = payload.get("work")
    items = payload.get("items") or []   # [{episode, text}, ...]
    fmt = (payload.get("format") or "docx").lower()
    if not work or not items:
        return JSONResponse({"ok": False, "error": "작품과 회차 결과가 필요합니다."}, status_code=400)
    safe_work = _re.sub(r'[\\/:*?"<>|]', "", str(work)).strip() or "WORK"
    try:
        out_dir = _work_dir(work) / "output"
    except ValueError as e:
        return JSONResponse({"ok": False, "error": str(e)}, status_code=400)
    out_dir.mkdir(parents=True, exist_ok=True)
    zipname = f"{safe_work}_batch_{datetime.now():%Y%m%d_%H%M}.zip"
    zpath = out_dir / zipname
    n = 0
    with zipfile.ZipFile(str(zpath), "w", zipfile.ZIP_DEFLATED) as zf:
        for it in items:
            stem = Path(str(it.get("episode", ""))).stem or f"회차{n+1}"
            text = it.get("text") or ""
            safe_stem = _re.sub(r'[\\/:*?"<>|]', "", stem).strip() or f"회차{n+1}"
            member = _out_base(safe_work, safe_stem)
            stamp = str(it.get("stamp") or "")  # 그 회차를 추출한 시각(앱 실행 단위)
            if _re.fullmatch(r"\d{8}_\d{4}", stamp):
                member += f"_{stamp}"
            if fmt == "txt":
                zf.writestr(member + ".txt", text)
            else:
                doc = docx.Document()
                _add_doc_paragraphs(doc, text, lang=payload.get("lang"), work=work, episode=it.get("episode"))
                bio = _io.BytesIO()
                doc.save(bio)
                zf.writestr(member + ".docx", bio.getvalue())
            n += 1
    return JSONResponse({"ok": True, "filename": zipname, "count": n, "dir": str(out_dir),
        "url": f"/api/export-zip-download?work={quote(work)}&name={quote(zipname)}"})


@app.get("/api/export-zip-download")
def export_zip_download(work: str, name: str):
    """생성된 배치 ZIP 파일 다운로드."""
    try:
        fp = _work_dir(work) / "output"
        for p in [x for x in str(name).split("/") if x]:
            fp = fp / _safe_seg(p)
    except ValueError as e:
        return JSONResponse({"error": str(e)}, status_code=400)
    if not fp.exists() or fp.suffix.lower() != ".zip":
        return JSONResponse({"error": "파일을 찾을 수 없습니다."}, status_code=404)
    return FileResponse(str(fp), filename=name, media_type="application/zip")


@app.on_event("startup")
def _preload_llm_lib() -> None:
    """모델 라이브러리(litellm)를 서버 시작 때 백그라운드로 미리 불러 둔다.
    → 첫 배치에서 여러 회차가 동시에 처음 불러오다 실패하는 일 방지(2026-12-01 Errno 4)."""
    from .llm import preload_litellm_async
    preload_litellm_async()


@app.on_event("startup")
def _seed_data_dir() -> None:
    """데이터 폴더가 리소스와 다르면(서버 배포·패키징) 기본 프롬프트를 시드.
    - 최초 실행: prompts 전체를 복사.
    - 이후 실행: dst 에 '없는 작품 폴더만' 추가 복사(기존/사용자 편집본은 그대로 보존).
      → 새 버전 exe 에 새로 담긴 작품(예: 중한)이 기존 설치본에도 자동 반영됨."""
    if DATA_ROOT == RESOURCE_ROOT:
        return
    src = RESOURCE_ROOT / "prompts"
    dst = DATA_ROOT / "prompts"
    try:
        DATA_ROOT.mkdir(parents=True, exist_ok=True)
        (DATA_ROOT / "works").mkdir(parents=True, exist_ok=True)
        if not src.exists():
            return
        if not dst.exists():
            shutil.copytree(src, dst)               # 최초 1회: 전체 시드
            return
        # 이후: 번들(exe)에 담긴 작품 폴더를 항상 최신본으로 덮어써 갱신
        # → 새 작품 추가 + 기존 작품 수정 모두 반영. 번들에 없는(데이터 폴더 전용) 작품은 보존.
        for child in src.iterdir():
            if child.is_dir():
                shutil.copytree(child, dst / child.name, dirs_exist_ok=True)
            elif child.is_file():
                shutil.copy2(child, dst / child.name)
    except Exception:  # noqa: BLE001
        pass


def main() -> None:
    import uvicorn

    host = os.environ.get("MTPE_HOST", "127.0.0.1")
    port = int(os.environ.get("MTPE_PORT", "8001"))
    print(f"▶ MTPE 웹 UI: http://{host}:{port}")
    uvicorn.run(app, host=host, port=port, log_level="warning")


if __name__ == "__main__":
    main()
