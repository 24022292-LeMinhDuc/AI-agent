"""Adapter xuất HTML sang PDF dùng WeasyPrint, Playwright hoặc Chrome/Edge cài sẵn."""

from __future__ import annotations

import logging
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Protocol

logger = logging.getLogger(__name__)

SUPPORTED_BACKENDS: tuple[str, ...] = ("auto", "weasyprint", "playwright")


class PDFExportDependencyError(RuntimeError):
    """Không có backend PDF khả dụng trên máy hiện tại."""


class PDFExporterAdapter(Protocol):
    """Giao diện Adapter chuyển đổi HTML sang PDF dạng bytes."""

    def render(self, html_content: str, base_url: str | None = None) -> bytes:
        """Kết xuất nội dung HTML thành PDF bytes."""


class WeasyPrintAdapter:
    """Backend ưu tiên dùng WeasyPrint (nhanh, nhẹ trên Linux hoặc Windows có GTK/Pango)."""

    def render(self, html_content: str, base_url: str | None = None) -> bytes:
        from weasyprint import HTML

        return HTML(string=html_content, base_url=base_url).write_pdf()


class PlaywrightAdapter:
    """Backend dự phòng dùng Chromium headless qua Playwright."""

    def render(self, html_content: str, base_url: str | None = None) -> bytes:
        from playwright.sync_api import Error as PlaywrightError, sync_playwright

        try:
            with sync_playwright() as playwright:
                browser = playwright.chromium.launch(headless=True)
                try:
                    page = browser.new_page()
                    page.set_content(html_content, wait_until="networkidle")
                    return page.pdf(
                        format="A4",
                        print_background=True,
                        prefer_css_page_size=True,
                    )
                finally:
                    browser.close()
        except (PlaywrightError, OSError, RuntimeError) as exc:
            raise PDFExportDependencyError(_missing_dependency_message(exc)) from exc


class SystemChromiumAdapter:
    """Dùng Chrome hoặc Edge cài sẵn khi WeasyPrint và Playwright không khả dụng."""

    def __init__(self, executable: Path) -> None:
        self.executable = executable

    def render(self, html_content: str, base_url: str | None = None) -> bytes:
        del base_url  # Báo cáo hiện tự chứa CSS, biểu đồ SVG và hình ảnh dạng data URI.
        with tempfile.TemporaryDirectory(prefix="energy-audit-pdf-") as temp_dir:
            temp = Path(temp_dir)
            html_path = temp / "report.html"
            pdf_path = temp / "report.pdf"
            html_path.write_text(html_content, encoding="utf-8")
            command = [
                str(self.executable),
                "--headless",
                "--disable-gpu",
                "--no-first-run",
                "--no-default-browser-check",
                "--no-pdf-header-footer",
                f"--user-data-dir={temp / 'profile'}",
                f"--print-to-pdf={pdf_path}",
                html_path.resolve().as_uri(),
            ]
            try:
                process = subprocess.run(
                    command,
                    capture_output=True,
                    text=True,
                    timeout=90,
                    check=False,
                )
            except (OSError, subprocess.SubprocessError) as exc:
                raise PDFExportDependencyError(
                    f"Không chạy được Chrome/Edge headless để xuất PDF: {exc}"
                ) from exc
            if not pdf_path.is_file():
                detail = process.stderr.strip()[-1200:]
                raise PDFExportDependencyError(
                    "Chrome/Edge headless không tạo được tệp PDF. "
                    f"Mã thoát: {process.returncode}. {detail}"
                )
            pdf_bytes = pdf_path.read_bytes()
            if not pdf_bytes.startswith(b"%PDF-"):
                raise PDFExportDependencyError("Chrome/Edge trả về tệp không đúng định dạng PDF.")
            return pdf_bytes


def _find_system_chromium() -> Path | None:
    """Tìm trình duyệt Chromium có thể chạy headless trên máy hiện tại."""
    executable_names = ("msedge", "msedge.exe", "chrome", "chrome.exe", "chromium", "chromium-browser")
    for name in executable_names:
        located = shutil.which(name)
        if located:
            return Path(located)

    candidates: list[Path] = []
    if os.name == "nt":
        for variable in ("ProgramFiles(x86)", "ProgramFiles", "LOCALAPPDATA"):
            base = os.getenv(variable)
            if base:
                root = Path(base)
                candidates.extend(
                    (
                        root / "Microsoft" / "Edge" / "Application" / "msedge.exe",
                        root / "Google" / "Chrome" / "Application" / "chrome.exe",
                    )
                )
        candidates.extend(
            (
                Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"),
                Path(r"C:\Program Files\Microsoft\Edge\Application\msedge.exe"),
                Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe"),
                Path(r"C:\Program Files (x86)\Google\Chrome\Application\chrome.exe"),
            )
        )
    elif os.name == "darwin":
        candidates.extend(
            (
                Path("/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge"),
                Path("/Applications/Google Chrome.app/Contents/MacOS/Google Chrome"),
            )
        )
    return next((candidate for candidate in candidates if candidate.is_file()), None)


def _missing_dependency_message(cause: Exception | None = None) -> str:
    detail = f" Chi tiết: {cause}" if cause else ""
    return (
        "Không thể xuất PDF vì WeasyPrint (GTK/Pango), Playwright Chromium và Chrome/Edge headless đều không khả dụng. "
        "Trên Windows, hãy cài Playwright Chromium bằng lệnh `pip install playwright && playwright install chromium` "
        "hoặc chạy ứng dụng qua Docker (`docker compose up`)."
        f"{detail}"
    )


def _resolve_backend(backend: str) -> str:
    normalized = (backend or "auto").strip().lower()
    if normalized == "auto":
        env_backend = os.getenv("PDF_EXPORT_BACKEND", "auto").strip().lower()
        normalized = env_backend or "auto"
    if normalized not in SUPPORTED_BACKENDS:
        raise ValueError(
            f"Backend xuất PDF không hợp lệ: {normalized!r}. "
            f"Chỉ hỗ trợ: {', '.join(SUPPORTED_BACKENDS)}."
        )
    return normalized


def export_html_to_pdf(
    html_content: str,
    output_path: Path | None = None,
    base_url: str | None = None,
    backend: str = "auto",
) -> bytes:
    """Chuyển đổi HTML sang PDF theo thứ tự WeasyPrint -> Playwright -> Chrome/Edge."""
    selected = _resolve_backend(backend)
    pdf_bytes: bytes

    if selected == "weasyprint":
        try:
            pdf_bytes = WeasyPrintAdapter().render(html_content, base_url=base_url)
        except (ImportError, OSError) as exc:
            raise PDFExportDependencyError(
                "Backend WeasyPrint không khả dụng do thiếu thư viện GTK/Pango. "
                "Hãy cài MSYS2/Pango, chuyển `PDF_EXPORT_BACKEND=playwright` (kèm `playwright install chromium`), "
                f"hoặc chạy qua Docker. Chi tiết: {exc}"
            ) from exc
    elif selected == "playwright":
        try:
            pdf_bytes = PlaywrightAdapter().render(html_content, base_url=base_url)
        except ImportError as exc:
            raise PDFExportDependencyError(_missing_dependency_message(exc)) from exc
    else:
        try:
            pdf_bytes = WeasyPrintAdapter().render(html_content, base_url=base_url)
        except (ImportError, OSError) as weasy_exc:
            logger.warning(
                "WeasyPrint không khả dụng (%s); tự động chuyển sang backend Playwright Chromium.",
                weasy_exc,
            )
            try:
                pdf_bytes = PlaywrightAdapter().render(html_content, base_url=base_url)
            except (ImportError, PDFExportDependencyError) as pw_exc:
                executable = _find_system_chromium()
                if executable is None:
                    raise PDFExportDependencyError(_missing_dependency_message(pw_exc)) from pw_exc
                logger.warning(
                    "Playwright không khả dụng (%s); tự động chuyển sang Chrome/Edge headless.",
                    pw_exc,
                )
                pdf_bytes = SystemChromiumAdapter(executable).render(html_content, base_url=base_url)

    if output_path is not None:
        target = Path(output_path)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(pdf_bytes)

    return pdf_bytes
