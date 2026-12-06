"""Kiểm thử Adapter xuất PDF với cơ chế dự phòng WeasyPrint -> Playwright."""

from __future__ import annotations

import logging
import sys
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any

import pytest

import db
import pdf_exporter
import report as report_service


def _install_fake_playwright(
    monkeypatch: pytest.MonkeyPatch,
    *,
    pdf_bytes: bytes = b"%PDF-1.4\nplaywright-ok\n",
    recorded: dict[str, Any] | None = None,
) -> None:
    """Cài đặt module playwright.sync_api giả để kiểm thử không cần trình duyệt thật."""
    calls = recorded if recorded is not None else {}

    class FakePage:
        def set_content(self, html: str, *, wait_until: str) -> None:
            calls["html"] = html
            calls["wait_until"] = wait_until

        def pdf(self, **kwargs: Any) -> bytes:
            calls["pdf_kwargs"] = kwargs
            return pdf_bytes

    class FakeBrowser:
        def new_page(self) -> FakePage:
            calls["new_page_called"] = True
            return FakePage()

        def close(self) -> None:
            calls["browser_closed"] = True

    class FakeSyncPlaywrightCM:
        def __enter__(self) -> SimpleNamespace:
            return SimpleNamespace(
                chromium=SimpleNamespace(
                    launch=lambda **kwargs: (calls.setdefault("launch_kwargs", kwargs), FakeBrowser())[1]
                )
            )

        def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> bool:
            return False

    class FakePlaywrightError(Exception):
        pass

    playwright_pkg = ModuleType("playwright")
    sync_api_mod = ModuleType("playwright.sync_api")
    sync_api_mod.Error = FakePlaywrightError
    sync_api_mod.sync_playwright = lambda: FakeSyncPlaywrightCM()
    monkeypatch.setitem(sys.modules, "playwright", playwright_pkg)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", sync_api_mod)


def test_export_html_to_pdf_falls_back_to_playwright_when_weasyprint_raises_oserror(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Khi WeasyPrint ném OSError (thiếu GTK/Pango DLL), tự động fallback sang Playwright."""
    monkeypatch.delenv("PDF_EXPORT_BACKEND", raising=False)

    class BrokenWeasyPrintHTML:
        def __init__(self, *, string: str, base_url: str | None = None) -> None:
            raise OSError("cannot load library 'libgobject-2.0-0'")

    monkeypatch.setitem(sys.modules, "weasyprint", SimpleNamespace(HTML=BrokenWeasyPrintHTML))
    recorded: dict[str, Any] = {}
    _install_fake_playwright(monkeypatch, recorded=recorded)

    output_file = tmp_path / "nested" / "report.pdf"
    with caplog.at_level(logging.WARNING):
        result = pdf_exporter.export_html_to_pdf(
            "<html><body><h1>Báo cáo</h1></body></html>",
            output_path=output_file,
            base_url=str(tmp_path),
        )

    assert result == b"%PDF-1.4\nplaywright-ok\n"
    assert output_file.read_bytes() == result
    assert recorded["wait_until"] == "networkidle"
    assert recorded["pdf_kwargs"] == {
        "format": "A4",
        "print_background": True,
        "prefer_css_page_size": True,
    }
    assert recorded["browser_closed"] is True
    assert any("Playwright" in rec.message for rec in caplog.records)


def test_export_html_to_pdf_respects_env_backend_playwright(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("PDF_EXPORT_BACKEND", "playwright")
    weasy_called = False

    class UnusedWeasyHTML:
        def __init__(self, **kwargs: Any) -> None:
            nonlocal weasy_called
            weasy_called = True

    monkeypatch.setitem(sys.modules, "weasyprint", SimpleNamespace(HTML=UnusedWeasyHTML))
    recorded: dict[str, Any] = {}
    _install_fake_playwright(monkeypatch, recorded=recorded)

    result = pdf_exporter.export_html_to_pdf("<html><body>Env override</body></html>")

    assert result.startswith(b"%PDF-")
    assert weasy_called is False
    assert recorded["html"] == "<html><body>Env override</body></html>"


def test_export_html_to_pdf_raises_dependency_error_when_both_backends_unavailable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("PDF_EXPORT_BACKEND", raising=False)

    class BrokenWeasyPrintHTML:
        def __init__(self, **kwargs: Any) -> None:
            raise OSError("missing libpango")

    monkeypatch.setitem(sys.modules, "weasyprint", SimpleNamespace(HTML=BrokenWeasyPrintHTML))
    monkeypatch.setitem(sys.modules, "playwright", None)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", None)
    monkeypatch.setattr(pdf_exporter, "_find_system_chromium", lambda: None)

    with pytest.raises(pdf_exporter.PDFExportDependencyError) as exc_info:
        pdf_exporter.export_html_to_pdf("<html></html>")

    message = str(exc_info.value)
    assert "playwright install chromium" in message
    assert "Docker" in message


def test_export_html_to_pdf_uses_installed_chromium_when_other_backends_are_missing(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.delenv("PDF_EXPORT_BACKEND", raising=False)

    class BrokenWeasyPrintHTML:
        def __init__(self, **kwargs: Any) -> None:
            raise OSError("missing GTK")

    monkeypatch.setitem(sys.modules, "weasyprint", SimpleNamespace(HTML=BrokenWeasyPrintHTML))
    monkeypatch.setitem(sys.modules, "playwright", None)
    monkeypatch.setitem(sys.modules, "playwright.sync_api", None)
    executable = tmp_path / "edge.exe"
    executable.touch()
    monkeypatch.setattr(pdf_exporter, "_find_system_chromium", lambda: executable)
    recorded: dict[str, Any] = {}

    def fake_run(command: list[str], **kwargs: Any) -> SimpleNamespace:
        recorded["command"] = command
        html_url = command[-1]
        html_path = Path(html_url.removeprefix("file:///"))
        recorded["html"] = html_path.read_text(encoding="utf-8")
        pdf_path = Path(next(arg.split("=", 1)[1] for arg in command if arg.startswith("--print-to-pdf=")))
        pdf_path.write_bytes(b"%PDF-1.4\nsystem-chromium\n")
        return SimpleNamespace(returncode=0, stderr="")

    monkeypatch.setattr(pdf_exporter.subprocess, "run", fake_run)
    result = pdf_exporter.export_html_to_pdf("<html><body>headless fallback</body></html>")

    assert result == b"%PDF-1.4\nsystem-chromium\n"
    assert "headless fallback" in recorded["html"]
    assert recorded["command"][0] == str(executable)


def test_export_html_to_pdf_rejects_unknown_backend() -> None:
    with pytest.raises(ValueError, match="Backend xuất PDF không hợp lệ"):
        pdf_exporter.export_html_to_pdf("<html></html>", backend="unknown")


def test_report_render_pdf_uses_playwright_fallback_on_weasyprint_oserror(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    monkeypatch.setattr(db, "DB_PATH", tmp_path / "runs.db")
    monkeypatch.delenv("PDF_EXPORT_BACKEND", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)

    class BrokenWeasyPrintHTML:
        def __init__(self, **kwargs: Any) -> None:
            raise OSError("missing GTK DLL")

    monkeypatch.setitem(sys.modules, "weasyprint", SimpleNamespace(HTML=BrokenWeasyPrintHTML))
    recorded: dict[str, Any] = {}
    _install_fake_playwright(monkeypatch, recorded=recorded)
    monkeypatch.setattr(
        report_service.go.Figure,
        "to_image",
        lambda self, **kwargs: b'<svg xmlns="http://www.w3.org/2000/svg"></svg>',
    )

    import pandas as pd

    store = {
        "mapping_confirmed": True,
        "df": pd.DataFrame(
            {
                "timestamp": pd.to_datetime(["2025-01-01", "2025-01-02"]),
                "production_t": [10.0, 20.0],
                "cdd": [0.0, 1.0],
                "kwh_production": [100.0, 200.0],
                "kwh_chiller": [20.0, 30.0],
            }
        ),
        "config": {"tariff_vnd_per_kwh": 2000, "seu_threshold": 0.8, "opportunities": []},
    }
    report_data = report_service.build_report_data(store)
    pdf_bytes = report_service.render_pdf(report_data, store)

    assert pdf_bytes == b"%PDF-1.4\nplaywright-ok\n"
    assert "data:image/svg+xml;base64," in recorded["html"]
