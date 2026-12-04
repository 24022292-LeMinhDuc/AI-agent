from __future__ import annotations

from types import SimpleNamespace

import llm_provider


def test_provider_and_model_are_selected_from_environment(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "openai")
    monkeypatch.setenv("LLM_MODEL", "custom-model")
    monkeypatch.setenv("OPENAI_API_KEY", "test-key")
    assert llm_provider.provider_name() == "openai"
    assert llm_provider.model_name() == "custom-model"
    assert llm_provider.is_configured()


def test_openai_compatible_adapter_preserves_tool_calls(monkeypatch):
    monkeypatch.setenv("LLM_PROVIDER", "vllm")
    monkeypatch.setenv("LLM_MODEL", "local-model")
    monkeypatch.setenv("LLM_BASE_URL", "http://localhost:8000/v1")
    monkeypatch.delenv("OPENAI_API_KEY", raising=False)
    request_data = {}

    class FakeResponse:
        ok = True

        def json(self):
            return {"choices": [{"message": {
                "content": None,
                "tool_calls": [{
                    "id": "call-1",
                    "function": {"name": "dataset_summary", "arguments": "{}"},
                }],
            }}]}

    def fake_post(url, **kwargs):
        request_data.update(url=url, **kwargs)
        return FakeResponse()

    monkeypatch.setattr(llm_provider.requests, "post", fake_post)
    tool = SimpleNamespace(
        name="dataset_summary",
        description="Summarize the current dataset.",
        _input_schema={"type": "object", "properties": {}, "additionalProperties": False},
    )
    config = llm_provider.GenerationConfig(tools=[llm_provider.Tool([tool])], disable_function_calling=False)
    response = llm_provider.create_session().generate(
        contents=[llm_provider.Content("user", [llm_provider.Part(text="Summarize")])],
        config=config,
    )

    call = response.candidates[0].content.parts[0].function_call
    assert request_data["url"] == "http://localhost:8000/v1/chat/completions"
    assert request_data["json"]["tools"][0]["function"]["name"] == "dataset_summary"
    assert call.name == "dataset_summary" and call.args == {} and call.id == "call-1"
