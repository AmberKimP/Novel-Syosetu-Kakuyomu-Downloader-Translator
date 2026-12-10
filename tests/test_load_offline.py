"""인터넷이 없어도 런처가 종료하지 않고, 업데이트 확인만 건너뛰고 앱을 시작하는지 확인한다."""
import load


class _Root:
    def __init__(self):
        self.destroyed = False

    def winfo_exists(self):
        return True

    def after(self, ms, fn):
        fn()

    def destroy(self):
        self.destroyed = True


class _Label:
    def __init__(self):
        self.texts = []

    def config(self, text):
        self.texts.append(text)


def _run(monkeypatch, connected, release=None):
    checks, release_calls, started = [], [], []
    monkeypatch.setattr(load, "check_internet_async", lambda root, cb: (checks.append(1), cb(connected)))
    monkeypatch.setattr(load, "get_latest_release_async", lambda root, cb: (release_calls.append(1), cb(release, None)))
    root, label = _Root(), _Label()
    load.check_and_update(root, label, started.append)
    return root, label, checks, release_calls, started


def test_offline_starts_app_without_update_check(monkeypatch):
    root, label, checks, release_calls, started = _run(monkeypatch, connected=False)
    assert started == [True] and not root.destroyed
    assert release_calls == []                       # 업데이트 조회는 하지 않는다
    assert len(checks) == load.NET_CHECK_RETRIES + 1  # 처음 1번 + 재시도
    assert any("건너뛰고 시작" in t for t in label.texts)


def test_online_without_new_release_starts_app(monkeypatch):
    monkeypatch.setattr(load, "V", "v1.10.5")
    root, _, _, release_calls, started = _run(monkeypatch, connected=True, release={"tag_name": "v1.10.5"})
    assert started == [True] and release_calls == [1] and not root.destroyed
