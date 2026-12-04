"""Kiểm tra kết nối và chuyển model mà không gọi Google."""

from pathlib import Path
from unittest.mock import MagicMock, call

import pytest
from google.genai import errors, types
from streamlit.testing.v1 import AppTest

import gemini_service as gemini

APP = Path(__file__).resolve().parents[1] / "app.py"
MODELS = ("gemini-2.5-flash", "gemini-2.5-flash-lite", "gemini-2.5-pro")


def http_error(code, message="private SDK diagnostics"):
    return errors.ClientError(code, {"error": {"message": message}})


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("GEMINI_API_KEY", "test-only")
    monkeypatch.delenv("GEMINI_MODEL", raising=False)
    monkeypatch.delenv("GEMINI_FALLBACK_MODELS", raising=False)
    client = MagicMock()
    client.__enter__.return_value = client
    client.models.get.return_value = types.Model(supported_actions=["generateContent"])
    monkeypatch.setattr(gemini, "create_client", lambda: client)
    return client


@pytest.mark.parametrize(("code", "message", "expected"), [
    (400, "API key expired", "hết hạn"),
    (401, "private SDK diagnostics", "API key"),
    (403, "private SDK diagnostics", "quyền truy cập"),
    (429, "private SDK diagnostics", "giới hạn"),
])
def test_connection_stops_after_auth_or_quota_error(client, code, message, expected):
    client.models.get.side_effect = http_error(code, message)
    result = gemini.check_connection()
    assert result.model is None and expected in result.warning
    assert message not in result.warning
    client.models.get.assert_called_once()
    client.models.generate_content.assert_not_called()


def test_connection_reports_all_missing_models(client):
    client.models.get.side_effect = http_error(404)
    result = gemini.check_connection()
    assert result.model is None and "404" in result.warning
    assert [c.kwargs["model"] for c in client.models.get.call_args_list] == list(MODELS)
    assert all(model in result.warning for model in MODELS)


def test_checked_fallback_handles_generation_without_retrying_bad_models(client):
    client.models.get.side_effect = [
        http_error(404), types.Model(supported_actions=["embedContent"]),
        types.Model(supported_actions=["generateContent"]),
    ]
    status = gemini.check_connection()
    assert status.model == MODELS[2]
    assert "404" in status.warning and "generateContent" in status.warning
    config = types.GenerateContentConfig()
    gemini.generate_content(client, contents="question", config=config, preferred_model=status.model)
    client.models.generate_content.assert_called_once_with(model=MODELS[2], contents="question", config=config)


@pytest.mark.parametrize("code", [401, 429])
def test_generation_stops_without_model_switch_on_auth_or_quota_error(client, code):
    client.models.generate_content.side_effect = http_error(code)
    with pytest.raises(gemini.GeminiServiceError) as info:
        gemini.generate_content(client, contents="question", config=types.GenerateContentConfig())
    assert "private SDK diagnostics" not in str(info.value)
    client.models.generate_content.assert_called_once()


def test_generation_uses_fallback_after_404_and_keeps_it(client):
    client.models.generate_content.side_effect = [http_error(404), "ok", "next"]
    session = gemini.GeminiSession(client)
    config = types.GenerateContentConfig()
    assert session.generate(contents="question", config=config) == "ok"
    assert session.generate(contents="continue", config=config) == "next"
    assert client.models.generate_content.call_args_list == [
        call(model=MODELS[0], contents="question", config=config),
        call(model=MODELS[1], contents="question", config=config),
        call(model=MODELS[1], contents="continue", config=config),
    ]


def test_startup_caches_fallback_and_rechecks_changed_settings(client, monkeypatch):
    client.models.get.side_effect = [
        http_error(404), types.Model(supported_actions=["generateContent"]),
        http_error(429), types.Model(supported_actions=["generateContent"]), http_error(401),
    ]
    app = AppTest.from_file(str(APP), default_timeout=30).run()
    assert "404" in app.sidebar.warning[0].value and MODELS[1] in app.sidebar.warning[0].value
    app.button(key="nav_5_Hỏi đáp").click().run()
    assert not app.chat_input[0].disabled
    assert app.session_state["store"]["gemini_model"] == MODELS[1]
    assert client.models.get.call_count == 2
    monkeypatch.setenv("GEMINI_MODEL", "custom-model")
    app.run()
    assert client.models.get.call_args.kwargs["model"] == "custom-model"
    assert app.chat_input[0].disabled and "giới hạn" in app.sidebar.warning[0].value
    app.run()
    assert client.models.get.call_count == 3
    app.button(key="retry_gemini_connection").click().run()
    assert not app.chat_input[0].disabled and not app.sidebar.warning
    monkeypatch.setenv("GEMINI_API_KEY", "another-test-key")
    app.run()
    assert app.chat_input[0].disabled and "API key" in app.sidebar.warning[0].value
    assert client.models.get.call_count == 5
    assert not app.exception


def test_missing_key_is_shown_before_chat_without_sdk(monkeypatch):
    monkeypatch.delenv("GEMINI_API_KEY", raising=False)
    monkeypatch.setattr(gemini, "create_client", lambda: pytest.fail("SDK called without a key"))
    app = AppTest.from_file(str(APP), default_timeout=30).run()
    assert "Thiếu GEMINI_API_KEY" in app.sidebar.warning[0].value
    assert not app.exception
