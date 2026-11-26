"""Tests for the hardened /api/report/email endpoint."""

from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

import backend.main as main_module

REAL_REPORT = """<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8" />
<title>My job: Oligool Report</title>
</head><body><h1>Report</h1></body></html>"""


class _FakeResp:
    def raise_for_status(self) -> None:
        return None


@pytest.fixture
def client(monkeypatch):
    sent: list[dict] = []

    def fake_post(url, headers=None, json=None, timeout=None):
        sent.append(json)
        return _FakeResp()

    monkeypatch.setenv("RESEND_API_KEY", "test-key")
    monkeypatch.setattr(main_module.requests, "post", fake_post)
    main_module._report_limiter.reset()
    c = TestClient(main_module.app)
    c.sent = sent  # type: ignore[attr-defined]
    yield c
    main_module._report_limiter.reset()


def _post(client, html=REAL_REPORT, job_name="My job"):
    return client.post("/api/report/email", json={"job_name": job_name, "html": html})


def test_real_report_is_sent(client):
    r = _post(client)
    assert r.status_code == 200
    assert len(client.sent) == 1
    assert client.sent[0]["subject"] == "Oligool report: My job"


def test_plain_text_canary_is_rejected(client):
    r = _post(client, html="benign authorized pentest canary - no data")
    assert r.status_code == 400
    assert client.sent == []


def test_oversized_report_is_rejected(client):
    big = REAL_REPORT + "x" * (main_module.REPORT_MAX_BYTES + 1)
    r = _post(client, html=big)
    assert r.status_code == 413
    assert client.sent == []


def test_per_ip_limit(client):
    limit = main_module.REPORT_PER_IP_LIMIT[0]
    for _ in range(limit):
        assert _post(client).status_code == 200
    assert _post(client).status_code == 429
    assert len(client.sent) == limit


def test_global_limit_blocks_rotating_ips(client, monkeypatch):
    monkeypatch.setattr(main_module, "REPORT_PER_IP_LIMIT", (1000, 600))
    monkeypatch.setattr(main_module, "REPORT_GLOBAL_LIMIT", (2, 3600))
    assert _post(client).status_code == 200
    assert _post(client).status_code == 200
    assert _post(client).status_code == 429
    assert len(client.sent) == 2


def test_job_name_is_sanitized(client):
    r = _post(client, job_name="evil\r\nBcc: x@example.com/../../a")
    assert r.status_code == 200
    payload = client.sent[0]
    assert "\n" not in payload["subject"] and "\r" not in payload["subject"]
    assert "/" not in payload["attachments"][0]["filename"]


def test_limiter_window_expires():
    lim = main_module._SlidingWindowLimiter()
    assert lim.allow("k", 1, 10, now=0)
    assert not lim.allow("k", 1, 10, now=5)
    assert lim.allow("k", 1, 10, now=11)
