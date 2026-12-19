"""Tests for automatic Windows system TLS CA bundle wiring."""

from __future__ import annotations

from pathlib import Path

from src.ingest import market_data


def test_build_yf_session_auto_configures_system_tls(monkeypatch, tmp_path: Path) -> None:
    bundle = tmp_path / "ca.pem"
    bundle.write_text("DUMMY-PEM", encoding="utf-8")

    monkeypatch.delenv("CURL_CA_BUNDLE", raising=False)
    monkeypatch.delenv("REQUESTS_CA_BUNDLE", raising=False)

    called: list[bool] = []

    def fake_configure() -> str:
        called.append(True)
        return str(bundle)

    monkeypatch.setattr("src.tls.configure_system_tls", fake_configure)

    sess = market_data._build_yf_session()
    assert called == [True]
    assert sess is not None
