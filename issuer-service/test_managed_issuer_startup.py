import io
from pathlib import Path
from threading import Lock

import httpx
import pytest

import bridge
from bridge import ManagedIssuer, Registry


REGISTRY = Registry(1, 0, "http://127.0.0.1:8102", "", "")


class Process:
    def __init__(self, output=b"", code=None):
        self.stdout = io.BytesIO(output)
        self.code = code

    def poll(self):
        return self.code

    def terminate(self):
        self.code = 0

    def wait(self, timeout=None):
        return self.code


@pytest.fixture
def worker(monkeypatch):
    issuer = ManagedIssuer.__new__(ManagedIssuer)
    issuer.lock = Lock()
    issuer.executable = Path("test-issuer")
    issuer.states = {(1, 0): {}}
    now = [0.0]
    monkeypatch.setattr(bridge, "monotonic", lambda: now[0])

    def advance(seconds):
        now[0] += seconds

    monkeypatch.setattr(bridge, "sleep", advance)
    return issuer, now


def test_slow_start_probes_without_chain_and_dispatches_once(worker, monkeypatch):
    issuer, now = worker
    child = Process()
    monkeypatch.setattr(bridge.subprocess, "Popen", lambda *args, **kwargs: child)
    submitted = []

    def listener(request):
        if request.method == "HEAD":
            assert request.url.path == "/"
            if now[0] < 10:
                raise httpx.ConnectError("booting")
            return httpx.Response(405)
        submitted.append((request.method, request.url.path))
        return httpx.Response(200)

    with httpx.Client(transport=httpx.MockTransport(listener)) as client:
        assert issuer.submit(REGISTRY, {}, client).status_code == 200
    assert submitted == [("POST", "/v0/issue")]
    assert child.code == 0 and not issuer.lock.locked()


def test_early_exit_reports_only_allowlisted_cause(worker, monkeypatch, caplog):
    issuer, _ = worker
    child = Process(b"wallet: fixture-private-data\nerror: invalid peer certificate\n", 1)
    monkeypatch.setattr(bridge.subprocess, "Popen", lambda *args, **kwargs: child)
    with httpx.Client(transport=httpx.MockTransport(lambda req: pytest.fail("premature dispatch"))) as client:
        with pytest.raises(httpx.ConnectError):
            issuer.submit(REGISTRY, {}, client)
    assert "stage=process_exited registry=1 code=1 hint=tls" in caplog.text
    assert "fixture-private-data" not in caplog.text
    assert not issuer.lock.locked()


def test_startup_timeout_cannot_dispatch(worker, monkeypatch, caplog):
    issuer, now = worker
    child = Process()
    monkeypatch.setattr(bridge.subprocess, "Popen", lambda *args, **kwargs: child)

    def listener(request):
        assert request.method == "HEAD"
        raise httpx.ReadError("listener reset")

    with httpx.Client(transport=httpx.MockTransport(listener)) as client:
        with pytest.raises(httpx.ConnectTimeout):
            issuer.submit(REGISTRY, {}, client)
    assert 25 <= now[0] < 26 and "stage=listener_timeout" in caplog.text
    assert child.code == 0 and not issuer.lock.locked()


def test_issue_read_timeout_stays_ambiguous(worker, monkeypatch, caplog):
    issuer, _ = worker
    monkeypatch.setattr(bridge.subprocess, "Popen", lambda *args, **kwargs: Process())

    def listener(request):
        if request.method == "HEAD":
            return httpx.Response(404)
        raise httpx.ReadTimeout("after request")

    with httpx.Client(transport=httpx.MockTransport(listener)) as client:
        with pytest.raises(httpx.ReadTimeout):
            issuer.submit(REGISTRY, {}, client)
    assert "issuer startup stage=" not in caplog.text
    assert not issuer.lock.locked()
