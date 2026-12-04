"""Provider-neutral chat interface with Gemini, hosted, and local adapters.

Business code uses the small message/config contract in this module. Gemini is
kept as a compatibility adapter for existing installations; other providers
use their HTTP APIs through the same message and tool-call representation.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, replace
from hashlib import sha256
from typing import Any, Iterable, Iterator
from uuid import uuid4

import requests

from google.genai import types as _google_types

import gemini_service


DEFAULT_MODELS = {
    "gemini": "gemini-2.5-flash",
    "openai": "gpt-4o-mini",
    "anthropic": "claude-sonnet-5",
    "ollama": "llama3.1",
    "vllm": "meta-llama/Llama-3.1-8B-Instruct",
}
HTTP_TIMEOUT_SECONDS = 45


class ProviderError(RuntimeError):
    """Safe provider request error suitable for API/UI responses."""


@dataclass
class FunctionCall:
    name: str
    args: dict[str, Any]
    id: str = field(default_factory=lambda: f"call_{uuid4().hex[:12]}")


@dataclass
class FunctionResponse:
    name: str
    response: Any
    id: str | None = None


@dataclass
class Part:
    text: str | None = None
    function_call: Any = None
    function_response: Any = None
    thought: bool = False
    thought_signature: Any = None

    @classmethod
    def from_text(cls, *, text: str) -> "Part":
        return cls(text=text)


@dataclass
class Content:
    role: str
    parts: list[Any]


@dataclass
class Tool:
    function_declarations: list[Any]


@dataclass
class GenerationConfig:
    system_instruction: str | None = None
    max_output_tokens: int = 2048
    tools: list[Any] | None = None
    response_mime_type: str | None = None
    response_json_schema: dict[str, Any] | None = None
    disable_function_calling: bool = True

    def model_copy(self, *, update: dict[str, Any] | None = None) -> "GenerationConfig":
        return replace(self, **(update or {}))


# The declaration remains SDK-compatible for callers that inspected the old
# contract. Provider adapters serialize it into their own function schema.
class CompatibleFunctionDeclaration(_google_types.FunctionDeclaration):
    pass


@dataclass
class _Candidate:
    content: Content


@dataclass
class _Response:
    text: str | None
    candidates: list[_Candidate]


def provider_name() -> str:
    selected = os.getenv("LLM_PROVIDER", "gemini").strip().lower()
    aliases = {"claude": "anthropic", "local": "ollama", "openai-compatible": "vllm"}
    selected = aliases.get(selected, selected)
    if selected not in DEFAULT_MODELS:
        raise ValueError("LLM_PROVIDER must be gemini, openai, anthropic, ollama, or vllm.")
    return selected


def model_name() -> str:
    provider = provider_name()
    configured = os.getenv("LLM_MODEL", "").strip()
    if configured:
        return _strip_provider_prefix(configured, provider)
    if provider == "gemini":
        legacy = os.getenv("GEMINI_MODEL", "").strip()
        return _strip_provider_prefix(legacy, provider) if legacy else DEFAULT_MODELS[provider]
    return DEFAULT_MODELS[provider]


def _strip_provider_prefix(model: str, provider: str) -> str:
    prefixes = {"gemini": "gemini/", "openai": "openai/", "anthropic": "anthropic/",
                "ollama": "ollama/", "vllm": "vllm/"}
    prefix = prefixes.get(provider, "")
    return model.removeprefix(prefix) if prefix else model


def is_configured() -> bool:
    provider = provider_name()
    if provider == "gemini":
        return bool(os.getenv("GEMINI_API_KEY", "").strip() or os.getenv("GOOGLE_API_KEY", "").strip())
    if provider == "openai":
        return bool(os.getenv("OPENAI_API_KEY", "").strip())
    if provider == "anthropic":
        return bool(os.getenv("ANTHROPIC_API_KEY", "").strip())
    return bool(os.getenv("LLM_BASE_URL", "").strip() or os.getenv("OLLAMA_BASE_URL", "").strip()
                or os.getenv("VLLM_BASE_URL", "").strip() or provider in {"ollama", "vllm"})


@dataclass(frozen=True)
class ConnectionStatus:
    model: str | None
    warning: str = ""


def connection_cache_key() -> tuple[str, str, str]:
    provider = provider_name()
    key_names = {
        "gemini": ("GEMINI_API_KEY", "GOOGLE_API_KEY"),
        "openai": ("OPENAI_API_KEY",),
        "anthropic": ("ANTHROPIC_API_KEY",),
        "ollama": ("LLM_API_KEY",),
        "vllm": ("LLM_API_KEY",),
    }[provider]
    key = next((os.getenv(name, "") for name in key_names if os.getenv(name, "")), "")
    model_fingerprint = ",".join(gemini_service.configured_models()) if provider == "gemini" else model_name()
    base_url = os.getenv({"openai": "OPENAI_BASE_URL", "anthropic": "ANTHROPIC_BASE_URL",
                          "ollama": "OLLAMA_BASE_URL", "vllm": "VLLM_BASE_URL"}.get(provider, ""), "")
    digest = sha256(f"{key}\n{base_url}".encode()).hexdigest()
    return provider, model_fingerprint, digest


def check_connection() -> ConnectionStatus:
    """Check local credentials/configuration without spending a generation call."""
    provider = provider_name()
    if provider == "gemini":
        return gemini_service.check_connection()
    if not is_configured():
        key_name = {"openai": "OPENAI_API_KEY", "anthropic": "ANTHROPIC_API_KEY"}.get(provider)
        return ConnectionStatus(None, f"Thiếu {key_name or 'LLM_BASE_URL'} cho provider {provider}.")
    return ConnectionStatus(model_name())


def create_client() -> Any:
    """Compatibility factory used by older mapping/report call sites."""
    return gemini_service.create_client() if provider_name() == "gemini" else None


def _as_mapping(value: Any) -> dict[str, Any]:
    if isinstance(value, dict):
        return value
    if hasattr(value, "model_dump"):
        return value.model_dump(mode="json", exclude_none=True)
    if hasattr(value, "to_dict"):
        return value.to_dict()
    return dict(value) if value is not None else {}


def _openai_tool_declaration(declaration: Any) -> dict[str, Any]:
    name = str(getattr(declaration, "name", ""))
    description = str(getattr(declaration, "description", ""))
    schema = getattr(declaration, "_input_schema", None)
    if not isinstance(schema, dict):
        schema = getattr(declaration, "parameters_json_schema", None)
    if not isinstance(schema, dict):
        schema = {"type": "object", "properties": {}, "additionalProperties": False}
    return {"type": "function", "function": {"name": name, "description": description, "parameters": schema}}


def _tool_declarations(config: GenerationConfig) -> list[Any]:
    declarations = config.tools or []
    if len(declarations) == 1 and isinstance(declarations[0], Tool):
        return declarations[0].function_declarations
    return declarations


def _messages(contents: Iterable[Any], system_instruction: str | None) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    if system_instruction:
        messages.append({"role": "system", "content": system_instruction})
    for content in contents:
        role = getattr(content, "role", "user")
        role = "assistant" if role in ("model", "assistant") else "user"
        text_parts: list[str] = []
        tool_calls: list[dict[str, Any]] = []
        tool_responses: list[dict[str, Any]] = []
        for part in getattr(content, "parts", ()) or ():
            text = getattr(part, "text", None)
            if text and not getattr(part, "thought", False):
                text_parts.append(str(text))
            call = getattr(part, "function_call", None)
            if call is not None:
                args = getattr(call, "args", {})
                if isinstance(args, str):
                    try:
                        args = json.loads(args)
                    except json.JSONDecodeError:
                        args = {}
                tool_calls.append({
                    "id": str(getattr(call, "id", None) or f"call_{uuid4().hex[:12]}"),
                    "type": "function",
                    "function": {
                        "name": str(getattr(call, "name", "")),
                        "arguments": json.dumps(_as_mapping(args), ensure_ascii=False),
                    },
                })
            response = getattr(part, "function_response", None)
            if response is not None:
                tool_responses.append({
                    "tool_call_id": str(getattr(response, "id", None) or "call_unknown"),
                    "name": str(getattr(response, "name", "")),
                    "content": json.dumps(_as_mapping(getattr(response, "response", {})), ensure_ascii=False, default=str),
                })
        if role == "assistant" and tool_calls:
            messages.append({"role": role, "content": " ".join(text_parts) or None, "tool_calls": tool_calls})
        elif text_parts:
            messages.append({"role": role, "content": "\n".join(text_parts)})
        for response in tool_responses:
            messages.append({"role": "tool", **response})
        if role == "user" and tool_calls:
            messages.append({"role": "assistant", "content": " ".join(text_parts) or None, "tool_calls": tool_calls})
    return messages


def _openai_request(messages: list[dict[str, Any]], config: GenerationConfig, *, stream: bool = False) -> Any:
    provider = provider_name()
    if provider == "openai":
        base_url = os.getenv("OPENAI_BASE_URL", "https://api.openai.com/v1")
        api_key = os.getenv("OPENAI_API_KEY", "")
    else:
        base_url = os.getenv("LLM_BASE_URL", "").strip()
        if not base_url:
            base_url = os.getenv("OLLAMA_BASE_URL" if provider == "ollama" else "VLLM_BASE_URL", "").strip()
        if not base_url:
            base_url = "http://localhost:11434/v1" if provider == "ollama" else "http://localhost:8000/v1"
        api_key = os.getenv("LLM_API_KEY", "ollama")
    payload: dict[str, Any] = {
        "model": model_name(), "messages": messages,
        "max_tokens": config.max_output_tokens, "stream": stream,
    }
    declarations = _tool_declarations(config)
    if declarations and not config.disable_function_calling:
        payload["tools"] = [_openai_tool_declaration(declaration) for declaration in declarations]
        payload["tool_choice"] = "auto"
    if config.response_mime_type == "application/json":
        payload["response_format"] = {"type": "json_object"}
    url = base_url.rstrip("/")
    if not url.endswith("/chat/completions"):
        url += "/chat/completions"
    response = requests.post(
        url,
        headers={"Authorization": f"Bearer {api_key}", "Content-Type": "application/json"},
        json=payload,
        timeout=HTTP_TIMEOUT_SECONDS,
        stream=stream,
    )
    if not response.ok:
        raise ProviderError(f"{provider} request failed with HTTP {response.status_code}.")
    return response


def _anthropic_request(messages: list[dict[str, Any]], config: GenerationConfig) -> dict[str, Any]:
    system = config.system_instruction or ""
    converted: list[dict[str, Any]] = []
    for message in messages:
        if message["role"] == "system":
            system = str(message.get("content", ""))
        elif message["role"] == "tool":
            converted.append({"role": "user", "content": [{
                "type": "tool_result", "tool_use_id": message["tool_call_id"], "content": message["content"]
            }]})
        elif message["role"] == "assistant" and message.get("tool_calls"):
            blocks = [{"type": "tool_use", "id": call["id"], "name": call["function"]["name"],
                      "input": json.loads(call["function"]["arguments"])} for call in message["tool_calls"]]
            if message.get("content"):
                blocks.insert(0, {"type": "text", "text": message["content"]})
            converted.append({"role": "assistant", "content": blocks})
        else:
            converted.append({"role": message["role"], "content": message.get("content", "")})
    payload: dict[str, Any] = {"model": model_name(), "max_tokens": config.max_output_tokens, "messages": converted}
    if system:
        payload["system"] = system
    declarations = _tool_declarations(config)
    if declarations and not config.disable_function_calling:
        payload["tools"] = [{"name": str(getattr(tool, "name", "")),
                             "description": str(getattr(tool, "description", "")),
                             "input_schema": getattr(tool, "_input_schema", {"type": "object", "properties": {}})}
                            for tool in declarations]
    response = requests.post(
        os.getenv("ANTHROPIC_BASE_URL", "https://api.anthropic.com/v1/messages"),
        headers={"x-api-key": os.getenv("ANTHROPIC_API_KEY", ""), "anthropic-version": "2023-06-01",
                 "content-type": "application/json"},
        json=payload, timeout=HTTP_TIMEOUT_SECONDS,
    )
    if not response.ok:
        raise ProviderError(f"anthropic request failed with HTTP {response.status_code}.")
    return response.json()


def _normalized_response(payload: Any) -> _Response:
    if isinstance(payload, dict) and "content" in payload:  # Anthropic messages response
        parts = []
        texts = []
        for block in payload.get("content", []):
            if block.get("type") == "text":
                parts.append(Part(text=block.get("text", "")))
                texts.append(block.get("text", ""))
            elif block.get("type") == "tool_use":
                call = FunctionCall(
                    id=str(block.get("id", "")), name=str(block.get("name", "")),
                    args=block.get("input") if isinstance(block.get("input"), dict) else {},
                )
                parts.append(Part(function_call=call))
        return _Response("\n".join(texts) or None, [_Candidate(Content("model", parts))])

    choice = payload["choices"][0]["message"]
    parts = []
    text = choice.get("content")
    if text:
        parts.append(Part(text=str(text)))
    for call in choice.get("tool_calls", []):
        function = call.get("function", {})
        args = function.get("arguments", "{}")
        try:
            parsed = json.loads(args) if isinstance(args, str) else args
        except json.JSONDecodeError:
            parsed = {}
        parts.append(Part(function_call=FunctionCall(
            id=str(call.get("id", "")), name=str(function.get("name", "")),
            args=parsed if isinstance(parsed, dict) else {},
        )))
    return _Response(str(text) if text else None, [_Candidate(Content("model", parts))])


class LLMSession:
    def __init__(self, preferred_model: str | None = None, client: Any = None) -> None:
        self.provider = provider_name()
        self.model = _strip_provider_prefix(preferred_model, self.provider) if preferred_model else model_name()
        self._gemini = None
        if self.provider == "gemini":
            self._gemini = gemini_service.GeminiSession(client or gemini_service.create_client(), self.model)

    def generate(self, *, contents: Iterable[Any], config: GenerationConfig) -> Any:
        if self.provider == "gemini":
            compatible_contents = contents if isinstance(contents, str) else _gemini_contents(contents)
            return self._gemini.generate(contents=compatible_contents, config=_gemini_config(config))
        content_items = [Content("user", [Part(text=contents)])] if isinstance(contents, str) else contents
        messages = _messages(content_items, config.system_instruction)
        if self.provider == "anthropic":
            return _normalized_response(_anthropic_request(messages, config))
        response = _openai_request(messages, config)
        return _normalized_response(response.json())

    def generate_stream(self, *, contents: Iterable[Any], config: GenerationConfig) -> Iterator[str]:
        if self.provider == "gemini":
            yield from self._gemini.generate_stream(contents=_gemini_contents(contents), config=_gemini_config(config))
            return
        if self.provider == "anthropic":
            response = self.generate(contents=contents, config=config)
            if response.text:
                yield response.text
            return
        content_items = [Content("user", [Part(text=contents)])] if isinstance(contents, str) else contents
        response = _openai_request(_messages(content_items, config.system_instruction), config, stream=True)
        for line in response.iter_lines(decode_unicode=True):
            if not line or not line.startswith("data:"):
                continue
            data = line[5:].strip()
            if data == "[DONE]":
                break
            try:
                chunk = json.loads(data)
                text = chunk["choices"][0].get("delta", {}).get("content")
            except (ValueError, KeyError, IndexError, TypeError):
                continue
            if text:
                yield str(text)


def create_session(preferred_model: str | None = None) -> LLMSession:
    return LLMSession(preferred_model=preferred_model)


def _google_config(config: GenerationConfig) -> Any:
    tools = None
    declarations = _tool_declarations(config)
    if declarations:
        tools = [_google_types.Tool(function_declarations=declarations)]
    return _google_types.GenerateContentConfig(
        system_instruction=config.system_instruction,
        max_output_tokens=config.max_output_tokens,
        tools=tools,
        response_mime_type=config.response_mime_type,
        response_json_schema=config.response_json_schema,
        automatic_function_calling=_google_types.AutomaticFunctionCallingConfig(
            disable=config.disable_function_calling
        ),
    )


def _google_part(part: Any) -> Any:
    if isinstance(part, _google_types.Part):
        return part
    text = getattr(part, "text", None)
    call = getattr(part, "function_call", None)
    response = getattr(part, "function_response", None)
    if call is not None:
        if isinstance(call, _google_types.FunctionCall):
            converted_call = call
        else:
            converted_call = _google_types.FunctionCall(
                id=getattr(call, "id", None), name=getattr(call, "name", ""),
                args=_as_mapping(getattr(call, "args", {})),
            )
        return _google_types.Part(function_call=converted_call)
    if response is not None:
        converted_response = _google_types.FunctionResponse(
            id=getattr(response, "id", None), name=getattr(response, "name", ""),
            response=_as_mapping(getattr(response, "response", {})),
        )
        return _google_types.Part(function_response=converted_response)
    result = _google_types.Part.from_text(text=str(text or ""))
    if getattr(part, "thought_signature", None) is not None:
        result.thought_signature = part.thought_signature
    return result


def _gemini_contents(contents: Iterable[Any]) -> list[Any]:
    result = []
    for content in contents:
        if isinstance(content, _google_types.Content):
            result.append(content)
        else:
            result.append(_google_types.Content(
                role=getattr(content, "role", "user"),
                parts=[_google_part(part) for part in getattr(content, "parts", ()) or ()],
            ))
    return result


def _gemini_config(config: GenerationConfig) -> Any:
    return _google_config(config)


def generate_content(
    client: Any = None, *, contents: Any, config: GenerationConfig,
    preferred_model: str | None = None,
) -> Any:
    session = LLMSession(preferred_model=preferred_model, client=client)
    return session.generate(contents=contents, config=config)


def error_message(error: Exception) -> str:
    if isinstance(error, gemini_service.GeminiServiceError):
        return str(error)
    if isinstance(error, ProviderError):
        return str(error)
    if provider_name() == "gemini":
        return gemini_service.error_message(error)
    return f"Không thể nhận phản hồi từ provider {provider_name()}. Kiểm tra cấu hình và kết nối."
