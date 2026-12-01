"""LiteLLM 래퍼 — 모델 문자열 하나로 모든 LLM(provider) 호출."""

from __future__ import annotations


class EmptyResponseError(RuntimeError):
    """모델이 빈 응답을 반환(토큰 한도 초과·안전필터 차단 등). 파이프라인이 직전 결과로 대체."""


class ModelRefusalError(RuntimeError):
    """모델이 요청 자체를 거부(안전 필터). 거부 문장을 결과로 흘려보내지 않고 회차를 중단한다."""


class TruncatedResponseError(RuntimeError):
    """모델 출력이 길이 제한에 걸려 '끝에서 잘림'(내용은 있으나 불완전).
    받은 데까지는 partial 에 담아, 호출측(파이프라인)이 부분 번역은 살리되 크게 경고하도록 한다."""

    def __init__(self, message: str, partial: str = ""):
        super().__init__(message)
        self.partial = partial


import threading as _threading
import time as _time_mod

_LITELLM_LOCK = _threading.Lock()
_litellm_mod = None
_LITELLM_TRIES = 4


def load_litellm():
    """litellm 을 한 번만, 한 스레드씩 불러온다. (litellm 을 쓰는 곳은 모두 이 함수로)

    2026-12-01 n8n 배치: 서버 재시작 뒤 첫 실행에서 회차 2개가 동시에 litellm(→openai)을 처음 불러오다
    한 회차가 '[Errno 4] Interrupted system call'(라이브러리 폴더 읽기가 끊김)로 실패했다.
    → 잠금으로 동시 첫 불러오기를 막고, 이런 일시적인 파일 읽기 오류(OSError)는 잠깐 쉬고 다시 불러온다.
    """
    global _litellm_mod
    if _litellm_mod is not None:
        return _litellm_mod
    with _LITELLM_LOCK:
        if _litellm_mod is None:
            import importlib
            for attempt in range(1, _LITELLM_TRIES + 1):
                try:
                    import litellm as _m
                    _m.completion  # noqa: B018 — 핵심 함수까지 불러졌는지 확인
                    _litellm_mod = _m
                    break
                except ImportError:
                    raise
                except OSError as exc:
                    if attempt == _LITELLM_TRIES:
                        raise
                    try:
                        from .logbuf import log as _log
                        _log(f"⏳ 모델 라이브러리 불러오기 일시 오류({exc.strerror or exc}) → {attempt}초 후 재시도")
                    except Exception:  # noqa: BLE001
                        pass
                    importlib.invalidate_caches()
                    _time_mod.sleep(attempt)
    return _litellm_mod


def preload_litellm_async() -> None:
    """서버 시작 때 백그라운드에서 미리 불러 둔다(첫 번역 지연·동시 첫 불러오기 방지). 실패해도 무시."""
    def _run():
        try:
            load_litellm()
        except Exception:  # noqa: BLE001
            pass
    _threading.Thread(target=_run, name="litellm-preload", daemon=True).start()


import re as _re
_REFUSAL_RE = _re.compile(
    r"^\s*(I'm sorry|I am sorry|Sorry)[,.]?\s*(but\s+)?I (can't|cannot|can not|won't|am unable to)\s+(assist|help|comply|provide|fulfill|do that)"
    r"|^\s*I (can't|cannot) (assist|help) with (that|this)"
    r"|^\s*(죄송하지만|죄송합니다)[,.]?\s*(이|해당|그)?\s*요청(은|을)?\s*(도와드릴 수 없|처리할 수 없|수행할 수 없)"
    r"|^\s*申し訳ありません(が)?[、,]?\s*(この|その)?リクエスト(に|は)(お応え|対応)(でき|いたしかね)",
    _re.I,
)


def looks_like_refusal(text: str) -> bool:
    """짧은 응답이 정형화된 거부 문구로 시작하면 True."""
    t = (text or "").strip()
    return bool(t) and len(t) < 400 and bool(_REFUSAL_RE.search(t))


def call_llm(
    model: str,
    system_prompt: str,
    user_prompt: str,
    temperature: float = 0.3,
    max_tokens: int = 8192,
) -> str:
    """주어진 모델로 1회 호출하고 응답 텍스트를 반환한다.

    API 키는 환경변수에서 읽는다:
      ANTHROPIC_API_KEY / OPENAI_API_KEY / GEMINI_API_KEY ...
    """
    try:
        completion = load_litellm().completion
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError(
            "litellm 이 필요합니다: pip install litellm"
        ) from exc

    messages = []
    if system_prompt:
        messages.append({"role": "system", "content": system_prompt})
    messages.append({"role": "user", "content": user_prompt})

    kwargs = dict(
        model=model,
        messages=messages,
        temperature=temperature,
        max_tokens=max_tokens,
    )
    # gemini 는 기본 안전필터가 소설(폭력·욕설 등)을 빈 응답으로 차단할 수 있어 해제(전문 번역 용도).
    if "gemini" in model.lower():
        kwargs["safety_settings"] = [
            {"category": c, "threshold": "BLOCK_NONE"}
            for c in (
                "HARM_CATEGORY_HARASSMENT",
                "HARM_CATEGORY_HATE_SPEECH",
                "HARM_CATEGORY_SEXUALLY_EXPLICIT",
                "HARM_CATEGORY_DANGEROUS_CONTENT",
            )
        ]

    from .logbuf import log as _log
    import time as _time
    _n_in = len(system_prompt or "") + len(user_prompt or "")
    _log(f"▶ 요청  {model} · 입력 약 {_n_in:,}자 · max_tokens {kwargs.get('max_tokens')}"
         + (f" · temp {kwargs['temperature']}" if 'temperature' in kwargs else ""))
    _t0 = _time.time()
    try:
        response = _completion_with_retry(kwargs)
    except Exception as exc:  # noqa: BLE001
        _log(f"✖ 오류  {model} · {_time.time()-_t0:.1f}초 · {str(exc)[:200]}")
        raise
    choice = response.choices[0]
    content = (choice.message.content or "").strip()
    _fr = getattr(choice, "finish_reason", None) or "?"
    _log(f"◀ 응답  {model} · {_time.time()-_t0:.1f}초 · 출력 {len(content):,}자 · finish={_fr}")
    if looks_like_refusal(content):
        _log(f"✖ 거부  {model} · 모델이 요청을 거부(안전 필터)")
        raise ModelRefusalError(
            f"모델({model})이 요청을 거부했습니다(안전 필터): “{content[:80]}”\n"
            "웹소설의 폭력·선정 묘사 등에 반응한 것으로, 이 모델로는 이 회차를 번역하기 어렵습니다. "
            "다른 모델(Gemini 3.1 Pro / Claude / GPT-4.1·GPT-5 등)로 바꿔 다시 실행해 주세요."
        )
    if not content:
        # 빈 응답이면 이유를 알려준다(토큰 한도 초과 / 안전필터 차단 등). 호출측(파이프라인)이 처리.
        fr = getattr(choice, "finish_reason", None) or "unknown"
        raise EmptyResponseError(
            f"모델이 빈 응답을 반환했습니다 (finish_reason={fr}). "
            "출력 토큰 한도 초과거나 안전필터 차단일 수 있어요. "
            "max_tokens 를 늘리거나 회차를 나눠 다시 시도해 보세요."
        )
    # 내용은 있지만 길이 제한에 걸려 '끝에서 잘린' 경우(finish_reason=length/max_tokens 등).
    # 그대로 통과시키면 반 토막 번역이 조용히 최종본이 되므로, 부분 내용을 담아 경고 예외를 던진다.
    _frl = str(_fr).lower()
    if "length" in _frl or "max_token" in _frl or "max_output" in _frl:
        _log(f"⚠ 잘림  {model} · 출력이 max_tokens({max_tokens}) 한도에 걸려 끝에서 잘림(finish={_fr})")
        raise TruncatedResponseError(
            f"출력이 길이 제한(max_tokens={max_tokens})에 걸려 끝에서 잘렸습니다 (finish_reason={_fr}).",
            partial=content,
        )
    return content


def _model_max_output(model: str) -> int | None:
    """LiteLLM 모델 정보에서 출력 토큰 상한을 조회(모르면 None)."""
    try:
        litellm = load_litellm()
        info = litellm.get_model_info(model)
        v = info.get("max_output_tokens") or info.get("max_tokens")
        return int(v) if v else None
    except Exception:  # noqa: BLE001
        return None


# 일시 오류(분당 한도 429 / 서버 과부하 503·529 / 연결 끊김) 재시도 설정.
# 여러 회차를 동시에 돌리면 429 가 가장 흔한 실패 원인이라, 기다렸다 다시 보낸다.
RETRY_MAX = 6                      # 최대 재시도 횟수
RETRY_WAITS = (5, 10, 20, 40, 60, 90)  # 회차별 대기(초). 여기에 0~30% 무작위 가산


def _is_transient(exc: Exception) -> bool:
    name = type(exc).__name__
    if name in ("RateLimitError", "ServiceUnavailableError", "InternalServerError",
                "APIConnectionError", "Timeout", "APITimeoutError"):
        return True
    code = getattr(exc, "status_code", None)
    if code in (408, 429, 500, 502, 503, 504, 529):
        return True
    msg = str(exc).lower()
    return any(k in msg for k in ("rate limit", "rate_limit", "429", "quota", "overloaded",
                                  "resource has been exhausted", "resource_exhausted",
                                  "503", "529", "temporarily unavailable"))


def _completion_with_retry(kwargs: dict):
    """일시 오류면 대기 후 재시도(최대 RETRY_MAX 회). 그 외 오류는 즉시 전달."""
    import random
    import time as _t
    from .logbuf import log as _log

    attempt = 0
    while True:
        try:
            return _completion_with_fallback(dict(kwargs))
        except Exception as exc:  # noqa: BLE001
            if attempt >= RETRY_MAX or not _is_transient(exc):
                raise
            base = RETRY_WAITS[min(attempt, len(RETRY_WAITS) - 1)]
            wait = base * (1 + random.random() * 0.3)
            attempt += 1
            _log(f"⏳ 대기  {kwargs['model']} · 일시 오류({type(exc).__name__}) → "
                 f"{wait:.0f}초 후 재시도 {attempt}/{RETRY_MAX} · {str(exc)[:120]}")
            _t.sleep(wait)


def _completion_with_fallback(kwargs: dict):
    """모델별 파라미터 제약을 자동 흡수하며 호출한다.

    - 모델이 지원하지 않는 파라미터(예: Claude Opus 4.8 의 temperature≠1)는 버림(drop_params).
    - max_tokens 가 모델 상한보다 크면 상한으로 낮춤. 그래도 거부되면 오류 메시지의 상한값으로 1회 재시도.
    """
    import re
    litellm = load_litellm()
    completion = litellm.completion

    litellm.drop_params = True  # 지원하지 않는 파라미터는 조용히 제거

    cap = _model_max_output(kwargs["model"])
    if cap and kwargs.get("max_tokens") and kwargs["max_tokens"] > cap:
        kwargs["max_tokens"] = cap

    try:
        return completion(**kwargs)
    except Exception as exc:  # noqa: BLE001
        msg = str(exc)
        # 1) temperature 등 파라미터 거부 → 해당 파라미터 빼고 재시도
        if "temperature" in msg and ("does not support" in msg or "Only temperature" in msg):
            from .logbuf import log as _log
            _log(f"⚠ 재시도  {kwargs['model']} · temperature 미지원 → 제거 후 재요청")
            kwargs.pop("temperature", None)
            return completion(**kwargs)
        # 2) max_tokens 상한 초과 → 메시지의 상한값으로 재시도
        m = re.search(r"supports at most (\d+) (?:completion|output) tokens", msg) \
            or re.search(r"max_tokens.*?(\d{4,6})", msg)
        if m and "max_tokens" in kwargs:
            limit = int(m.group(1))
            if limit < kwargs["max_tokens"]:
                from .logbuf import log as _log
                _log(f"⚠ 재시도  {kwargs['model']} · max_tokens 상한 초과 → {limit}로 낮춰 재요청")
                kwargs["max_tokens"] = limit
                return completion(**kwargs)
        raise
