"""모델 라이브러리(litellm) 불러오기 (2026-12-01 n8n 배치: 회차 2개가 동시에 처음 불러오다
'[Errno 4] Interrupted system call' 로 한 회차 실패)."""
import builtins
import errno
import sys
import threading
import time
import types

import pytest

from mtpe import llm


def _fake_litellm(monkeypatch, fail_times=0, delay=0.0):
    """sys.modules 에 가짜 litellm 을 넣고, 처음 fail_times 번은 EINTR 로 불러오기 실패하게 한다."""
    fake = types.SimpleNamespace(completion=lambda **k: None)
    monkeypatch.setitem(sys.modules, "litellm", fake)
    monkeypatch.setattr(llm, "_litellm_mod", None)
    real = builtins.__import__
    calls = {"n": 0}

    def fake_import(name, *a, **k):
        if name == "litellm":
            calls["n"] += 1
            if delay:
                time.sleep(delay)
            if calls["n"] <= fail_times:
                raise OSError(errno.EINTR, "Interrupted system call", "/x/openai/types/graders")
        return real(name, *a, **k)

    monkeypatch.setattr(builtins, "__import__", fake_import)
    return fake, calls


def test_retries_interrupted_import(monkeypatch):
    fake, calls = _fake_litellm(monkeypatch, fail_times=1)
    monkeypatch.setattr(llm._time_mod, "sleep", lambda s: None)
    assert llm.load_litellm() is fake and calls["n"] == 2
    assert llm.load_litellm() is fake and calls["n"] == 2      # 한 번 불러오면 다시 안 불러옴


def test_gives_up_after_limit(monkeypatch):
    _, calls = _fake_litellm(monkeypatch, fail_times=99)
    monkeypatch.setattr(llm._time_mod, "sleep", lambda s: None)
    with pytest.raises(OSError):
        llm.load_litellm()
    assert calls["n"] == llm._LITELLM_TRIES


def test_concurrent_first_load_imports_once(monkeypatch):
    fake, calls = _fake_litellm(monkeypatch, delay=0.05)
    got = []
    ts = [threading.Thread(target=lambda: got.append(llm.load_litellm())) for _ in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert calls["n"] == 1 and len(got) == 4 and all(g is fake for g in got)
