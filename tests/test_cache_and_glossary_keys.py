import sys, os
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
import asyncio
import types

import pytest

import glossary.glossary_text as gt  # noqa: E402
from ai import AiTarget  # noqa: E402
from trans.trans_ai import config  # noqa: E402
from trans.trans_ai import chunk_utils  # noqa: E402

GEMINI = int(AiTarget.GEMINI)
OLLAMA = int(AiTarget.OLLAMA)

LINE = "勇者は強い" + "あ" * 90 + "\n"
TEXT = LINE * 20
CHUNK = 400  # 4~5청크


class AuthErr(Exception):
    pass


class FakeRoute:
    def __init__(self, dead=(), delay=0.0):
        self.dead = set(dead)
        self.delay = delay
        self.used = []
        self.refreshed = []

    async def send_text(self, message, setting):
        key = setting.get("api_key")
        self.used.append(key)
        await asyncio.sleep(self.delay)
        if key in self.dead or (key is None and None in self.dead):
            raise AuthErr(f"bad key {key}")
        return types.SimpleNamespace(text="('勇者', '용사', '이름')\n", raw_response=None)

    def is_auth_error(self, err, target=None):
        return isinstance(err, AuthErr)

    def is_permanent_auth_error(self, err, target=None):
        return True

    def is_rate_limit_error(self, err, target=None):
        return False

    def is_daily_quota_error(self, err, target=None):
        return False

    def is_connection_error(self, err, target=None):
        return False

    def refresh_client(self, key, session_id=None, target=None):
        self.refreshed.append(key)


@pytest.fixture(autouse=True)
def key_state(monkeypatch):
    monkeypatch.setattr(config, "API_KEYS", ["kA", "kB"])
    monkeypatch.setattr(config, "API", "kA")
    monkeypatch.setattr(config, "API_INDEX", 0)
    monkeypatch.setattr(config, "_key_blocks", {})
    monkeypatch.setattr(config, "_switch_state", {})
    monkeypatch.setattr(config, "_cooldown_until", {})
    monkeypatch.setattr(config, "_dirty_targets", set())
    saved = []
    monkeypatch.setattr(config, "load_data", lambda: {})
    monkeypatch.setattr(config, "save_data", lambda d: saved.append(dict(d)))
    return saved


def _run(route, target=GEMINI, **kw):
    logs = []

    async def passthrough(terms_to_check, **_):
        return dict(terms_to_check)

    args = dict(all_text=TEXT, paserent=100, chunk=CHUNK, RPM=100000, max_retries=0,
                log_callback=logs.append, ai_target=target, model="m")
    args.update(kw)
    orig_get_route = gt._get_route
    gt._get_route = lambda model=None, ai_target=None: (route, int(target), "m")
    orig_filter = gt._filter_system_and_terms_async
    gt._filter_system_and_terms_async = passthrough
    try:
        result = asyncio.run(gt._extract_glossary_async(**args))
    finally:
        gt._get_route = orig_get_route
        gt._filter_system_and_terms_async = orig_filter
    return result, logs


# ---------- 캐시 ----------

def test_cache_missing_sidecar_is_reused_and_sidecar_written(tmp_path):
    f = tmp_path / "1.txt"
    f.write_text("옛 번역", encoding="utf-8")
    assert chunk_utils.read_chunk_cache(str(f), "원문") == "옛 번역"
    assert (tmp_path / "1.src.sha1").exists()
    # 사이드카가 생겼으니 원문이 바뀌면 이제 버려진다
    assert chunk_utils.read_chunk_cache(str(f), "다른 원문") is None


def test_cache_mismatched_sidecar_discarded(tmp_path):
    f = tmp_path / "1.txt"
    chunk_utils.write_chunk_cache(str(f), "번역", "원문")
    assert chunk_utils.read_chunk_cache(str(f), "원문") == "번역"
    assert chunk_utils.read_chunk_cache(str(f), "수정된 원문") is None


def test_cache_missing_file_none(tmp_path):
    assert chunk_utils.read_chunk_cache(str(tmp_path / "9.txt"), "x") is None


# ---------- 키 로테이션 ----------

def test_auth_error_rotates_to_next_key_and_succeeds(key_state):
    route = FakeRoute(dead={"kA"})
    result, logs = _run(route, concurrency=1)
    assert result.get("勇者") == "용사"
    assert config.get_active_key(GEMINI) == "kB"
    assert not config.is_key_usable(GEMINI, "kA")
    assert any("kB" not in l and "[1]번 키로 재시도" in l for l in logs)
    assert key_state and key_state[-1]["api_index"] == 1  # finally에서 저장됨


def test_concurrent_dead_key_switches_once(monkeypatch):
    calls = []
    orig = config._set_index
    monkeypatch.setattr(config, "_set_index", lambda t, i: (calls.append(i), orig(t, i))[1])
    route = FakeRoute(dead={"kA"}, delay=0.02)
    result, logs = _run(route, concurrency=5)
    assert result.get("勇者") == "용사"
    assert calls == [1]
    assert sum("키로 재시도" in l for l in logs) == 1


def test_all_keys_dead_stops_gracefully_with_log():
    route = FakeRoute(dead={"kA", "kB"})
    result, logs = _run(route, concurrency=1)
    assert result == {}
    assert any("유효한 API 키 없음" in l for l in logs)
    # 모든 키가 죽은 뒤에는 더 호출하지 않는다(키당 한 번씩만 시도)
    assert len(route.used) == 2


def test_refuses_when_no_usable_key_at_start():
    config.block_key(GEMINI, "kA")
    config.block_key(GEMINI, "kB")
    with pytest.raises(RuntimeError):
        _run(FakeRoute())


def test_ollama_does_not_rotate(monkeypatch):
    blocked = []
    monkeypatch.setattr(config, "block_key", lambda *a, **k: blocked.append(a))
    route = FakeRoute(dead={None})
    result, logs = _run(route, target=OLLAMA, concurrency=1)
    assert result == {}
    assert blocked == []
    assert config.get_active_key(GEMINI) == "kA"
    assert not any("유효한 API 키 없음" in l for l in logs)


def test_filter_step_rotates_key():
    route = FakeRoute(dead={"kA"})
    out = {}

    async def go():
        gt_get = gt._get_route
        gt._get_route = lambda model=None, ai_target=None: (route, GEMINI, "m")
        try:
            async def fake_send(message, setting):
                key = setting["api_key"]
                if key == "kA":
                    raise AuthErr("bad")
                return types.SimpleNamespace(text="一般語", raw_response=None)
            route.send_text = fake_send
            out["r"] = await gt._filter_system_and_terms_async(
                {"一般語": "일반어", "固有": "고유"}, gt.AsyncRateLimiter(100000), model="m", ai_target=GEMINI)
        finally:
            gt._get_route = gt_get

    asyncio.run(go())
    assert out["r"] == {"固有": "고유"}
    assert config.get_active_key(GEMINI) == "kB"
