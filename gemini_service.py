"""Cấu hình Gemini dùng chung cho mapping, hỏi đáp và báo cáo."""

from __future__ import annotations

import os
from dataclasses import dataclass
from hashlib import sha256
from pathlib import Path
from collections.abc import Iterator
from typing import Any

from google import genai
from google.genai import errors, types

MODEL_NAME = "gemini-2.5-flash"
FALLBACK_MODELS = ("gemini-2.5-flash-lite", "gemini-2.5-pro")
RETRYABLE_STATUS_CODES = (500, 503, 504)


def _load_environment() -> None:
    """Nạp cấu hình Gemini từ .env, ưu tiên biến môi trường đã đặt."""
    path = Path(__file__).with_name(".env")
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        name, _, value = line.partition("=")
        name = name.strip()
        if name in {"GEMINI_API_KEY", "GEMINI_MODEL", "GEMINI_FALLBACK_MODELS"}:
            os.environ.setdefault(name, value.strip().strip("\"'"))


_load_environment()


def create_client() -> genai.Client:
    """Khởi tạo client có giới hạn thời gian và thử lại lỗi tạm thời."""
    try:
        return genai.Client(
            api_key=os.environ["GEMINI_API_KEY"],
            http_options=types.HttpOptions(
                timeout=20_000,
                retry_options=types.HttpRetryOptions(
                    attempts=2, initial_delay=0.5, max_delay=1.5, jitter=0.1,
                    http_status_codes=list(RETRYABLE_STATUS_CODES),
                ),
            ),
        )
    except Exception as exc:
        raise GeminiServiceError(error_message(exc)) from exc


class GeminiServiceError(RuntimeError):
    """Lỗi tại biên SDK với thông báo phù hợp cho giao diện."""


class GeminiUnavailableError(GeminiServiceError):
    """Gemini hoặc model được cấu hình đang không khả dụng."""


def configured_models() -> tuple[str, ...]:
    primary = os.getenv("LLM_MODEL", "").strip() or os.getenv("GEMINI_MODEL", "").strip() or MODEL_NAME
    primary = primary.removeprefix("gemini/")
    fallbacks = os.getenv("GEMINI_FALLBACK_MODELS", ",".join(FALLBACK_MODELS))
    return tuple(dict.fromkeys([primary, *(name.strip() for name in fallbacks.split(",") if name.strip())]))


def connection_cache_key() -> tuple[str, tuple[str, ...]]:
    key = os.getenv("GEMINI_API_KEY", "")
    return sha256(key.encode()).hexdigest(), configured_models()


@dataclass(frozen=True)
class ConnectionStatus:
    model: str | None
    warning: str = ""


def _can_try_next(error: Exception) -> bool:
    return (getattr(error, "code", None) in (404, *RETRYABLE_STATUS_CODES)
            or getattr(error, "status", None) in ("NOT_FOUND", "UNAVAILABLE", "INTERNAL", "DEADLINE_EXCEEDED"))


def check_connection() -> ConnectionStatus:
    """Kiểm tra API key và quyền đọc model qua metadata, không tạo nội dung."""
    if not os.getenv("GEMINI_API_KEY", "").strip():
        return ConnectionStatus(None, "Thiếu GEMINI_API_KEY. Các chức năng phân tích cục bộ vẫn hoạt động.")
    warnings: list[str] = []
    try:
        with create_client() as client:
            for model in configured_models():
                try:
                    metadata = client.models.get(model=model, config=types.GetModelConfig(
                        http_options=types.HttpOptions(timeout=4_000, retry_options=types.HttpRetryOptions(attempts=1))
                    ))
                except errors.APIError as exc:
                    warnings.append(f"{model} — {error_message(exc)}")
                    if _can_try_next(exc):
                        continue
                    break
                if metadata.supported_actions is not None and "generateContent" not in metadata.supported_actions:
                    warnings.append(f"{model} không hỗ trợ generateContent.")
                    continue
                if warnings:
                    warnings.append(f"Dùng model dự phòng {model}.")
                return ConnectionStatus(model, " ".join(warnings))
    except Exception as exc:  # noqa: BLE001 - lỗi transport của SDK phải cho phép ứng dụng chạy offline.
        warnings.append(error_message(exc))
    return ConnectionStatus(None, " ".join(warnings))


class GeminiSession:
    """Giữ model đã tạo phản hồi trong các vòng function calling kế tiếp."""

    def __init__(self, client: genai.Client, preferred_model: str | None = None) -> None:
        self.client = client
        self.model_names = configured_models()
        if preferred_model in self.model_names:
            self.model_names = self.model_names[self.model_names.index(preferred_model):]
        self.active_model: str | None = None

    def generate(self, *, contents: Any, config: types.GenerateContentConfig) -> Any:
        models = (self.active_model,) if self.active_model else self.model_names
        for model in models:
            try:
                response = self.client.models.generate_content(
                    model=model, contents=contents, config=config
                )
            except Exception as exc:
                if not _can_try_next(exc):
                    raise GeminiServiceError(error_message(exc)) from exc
                continue
            self.active_model = model
            return response
        raise GeminiUnavailableError(
            "Gemini đang quá tải hoặc model được cấu hình không khả dụng. "
            "Hãy thử lại sau."
        )

    def generate_stream(
        self, *, contents: Any, config: types.GenerateContentConfig
    ) -> Iterator[str]:
        """Yield text chunks directly from the Gemini streaming endpoint."""
        models = (self.active_model,) if self.active_model else self.model_names
        for model in models:
            yielded = False
            try:
                stream = self.client.models.generate_content_stream(
                    model=model, contents=contents, config=config
                )
                for chunk in stream:
                    text = getattr(chunk, "text", None)
                    if text:
                        yielded = True
                        yield str(text)
                self.active_model = model
                return
            except Exception as exc:
                if yielded or not _can_try_next(exc):
                    raise GeminiServiceError(error_message(exc)) from exc
        raise GeminiUnavailableError(
            "Gemini đang quá tải hoặc model được cấu hình không khả dụng. "
            "Hãy thử lại sau."
        )


def generate_content(
    client: genai.Client, *, contents: Any, config: types.GenerateContentConfig, preferred_model: str | None = None
) -> Any:
    """Tạo một phản hồi văn bản hoặc dữ liệu có cấu trúc."""
    return GeminiSession(client, preferred_model).generate(contents=contents, config=config)


def error_message(error: Exception) -> str:
    """Trả thông báo có thể hiển thị mà không đưa chi tiết SDK ra giao diện."""
    if isinstance(error, GeminiServiceError):
        return str(error)
    code = getattr(error, "code", None)
    if code == 401 or (code == 400 and "api key" in str(getattr(error, "message", "")).lower()):
        return "Gemini từ chối API key. Khóa có thể không hợp lệ hoặc đã hết hạn."
    if code == 403:
        return "Gemini từ chối quyền truy cập (403). Kiểm tra quyền của API key."
    if code == 404:
        return "Gemini không tìm thấy model (404). Kiểm tra cấu hình model."
    if code == 429:
        return "Gemini đã chạm giới hạn yêu cầu. Hãy thử lại sau."
    return "Không thể nhận phản hồi từ Gemini. Hãy kiểm tra kết nối và cấu hình."
