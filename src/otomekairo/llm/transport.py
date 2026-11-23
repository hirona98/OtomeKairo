from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable
from urllib import error as urllib_error
from urllib import request as urllib_request

from otomekairo.llm.contracts import LLMError, LLMGenerationError
from otomekairo.llm.parsing import extract_embedding_vectors, extract_http_error_detail, extract_response_text
from otomekairo.service.common import debug_log


# 定数
OPENROUTER_DEFAULT_API_BASE = "https://openrouter.ai/api/v1"
OPENROUTER_DEFAULT_TIMEOUT_SECONDS = 600
DEFAULT_COMPLETION_TIMEOUT_SECONDS = 90.0
_LITELLM_PROVIDER_SUPPRESSION_LOCK = threading.Lock()


# LiteLLM provider 未解決時の Provider List 表示だけ抑止する。
class _LiteLLMProviderLogicProxy:
    def __init__(self, module: Any) -> None:
        self._module = module

    @property
    def suppress_debug_info(self) -> bool:
        return True

    def __getattr__(self, name: str) -> Any:
        return getattr(self._module, name)


# text completion を model 差分込みで実行する。
def complete_text(
    *,
    model_config: dict,
    messages: list[dict[str, Any]],
    response_format: dict[str, Any] | None = None,
) -> str:
    completion = _load_litellm_completion()
    request_kwargs: dict[str, Any] = {
        "model": _resolve_litellm_model(model_config),
        "messages": messages,
        "timeout": _resolve_timeout_seconds(model_config, default=DEFAULT_COMPLETION_TIMEOUT_SECONDS),
    }
    api_base = _resolve_api_base(model_config)
    if isinstance(api_base, str) and api_base.strip():
        request_kwargs["api_base"] = api_base.strip()
    api_key = _resolve_api_key(model_config)
    if api_key is not None:
        request_kwargs["api_key"] = api_key
    extra_body: dict[str, Any] = {}
    reasoning_effort = _resolve_reasoning_effort(model_config)
    if reasoning_effort is not None:
        if _model_provider_name(model_config) == "openrouter":
            extra_body["reasoning"] = {
                "effort": reasoning_effort,
            }
        else:
            request_kwargs["reasoning_effort"] = reasoning_effort
            if _model_provider_name(model_config) in {"openai", "azure"}:
                # 新モデルや Azure deployment 名の対応可否は API が判断する。
                # LiteLLM のモデル名カタログで明示設定を拒否・破棄しない。
                request_kwargs["allowed_openai_params"] = ["reasoning_effort"]
                request_kwargs["drop_params"] = False
    if response_format is not None:
        request_kwargs["response_format"] = response_format
        if _model_provider_name(model_config) == "openrouter":
            extra_body["provider"] = {
                "require_parameters": True,
            }
    if extra_body:
        request_kwargs["extra_body"] = extra_body
    max_output_tokens = _resolve_max_output_tokens(model_config)
    if max_output_tokens is not None:
        # 出力予算には推論も含まれる。本文文字数や入力 context window の上限とは別。
        # モデルの対応上限と使用量を確認して設定し、transport では自動補正しない。
        token_limit_parameter = (
            "max_completion_tokens" if _model_provider_name(model_config) in {"openai", "azure"} else "max_tokens"
        )
        request_kwargs[token_limit_parameter] = max_output_tokens
    web_search_options = _resolve_web_search_options(model_config)
    if web_search_options is not None:
        request_kwargs["web_search_options"] = web_search_options

    for attempt in range(2):
        started_at = time.perf_counter()
        try:
            response = completion(**request_kwargs)
        except Exception as exc:  # noqa: BLE001
            raise LLMError(f"LiteLLM の呼び出しに失敗しました: {exc}") from exc
        _log_completion_metrics(
            response,
            response_format=response_format,
            max_output_tokens=max_output_tokens,
            attempt=attempt + 1,
            elapsed_ms=round((time.perf_counter() - started_at) * 1000),
        )
        try:
            return extract_response_text(response)
        except LLMGenerationError:
            if attempt == 1:
                raise
            debug_log("LLM", "provider generation_failed attempt=1 retry=same_request", level="WARNING")
    raise AssertionError("Completion attempts exhausted without a result.")


def _response_field(value: Any, key: str) -> Any:
    return value.get(key) if isinstance(value, dict) else getattr(value, key, None)


def _log_completion_metrics(
    response: Any,
    *,
    response_format: dict[str, Any] | None,
    max_output_tokens: int | None,
    attempt: int,
    elapsed_ms: int,
) -> None:
    # provider が返す数値だけを記録する。欠損は null とし、本文から推計しない。
    # prompt、本文、接続設定、provider 固有の payload はログへ渡さない。
    usage = _response_field(response, "usage")
    details = _response_field(usage, "completion_tokens_details")
    prompt_details = _response_field(usage, "prompt_tokens_details")
    schema = response_format.get("json_schema") if response_format is not None else None
    choices = _response_field(response, "choices")
    choice = choices[0] if isinstance(choices, list) and choices else None
    provider_fields = _response_field(choice, "provider_specific_fields")
    finish_reason = _response_field(choice, "finish_reason")
    native_finish_reason = _response_field(provider_fields, "native_finish_reason")
    metrics = {
        "schema_name": _response_field(schema, "name"),
        "attempt": attempt,
        "max_output_tokens": max_output_tokens,
        "elapsed_ms": elapsed_ms,
        "finish_reason": finish_reason,
        "native_finish_reason": native_finish_reason,
    }
    for key in ("prompt_tokens", "completion_tokens", "total_tokens"):
        value = _response_field(usage, key)
        metrics[key] = value if type(value) is int and value >= 0 else None
    reasoning_tokens = _response_field(details, "reasoning_tokens")
    metrics["reasoning_tokens"] = reasoning_tokens if type(reasoning_tokens) is int and reasoning_tokens >= 0 else None
    cached_tokens = _response_field(prompt_details, "cached_tokens")
    metrics["cached_tokens"] = cached_tokens if type(cached_tokens) is int and cached_tokens >= 0 else None
    failed = finish_reason in {"length", "content_filter", "error"} or native_finish_reason == "error"
    debug_log(
        "LLM",
        "completion_metrics " + json.dumps(metrics, ensure_ascii=False, separators=(",", ":")),
        level="WARNING" if failed else "INFO",
    )


# embedding を model 差分込みで実行する。
def generate_embeddings(
    *,
    model_config: dict,
    texts: list[str],
    expected_dimension: int,
) -> list[list[float]]:
    if _is_openrouter_embedding_model_config(model_config):
        response = _request_openrouter_embeddings(model_config=model_config, texts=texts)
        return extract_embedding_vectors(
            response,
            expected_count=len(texts),
            expected_dimension=expected_dimension,
            source_label="OpenRouter",
        )

    embedding = _load_litellm_embedding()
    request_kwargs: dict[str, Any] = {
        "model": _resolve_litellm_model(model_config),
        "input": texts,
        "timeout": _resolve_timeout_seconds(model_config, default=DEFAULT_COMPLETION_TIMEOUT_SECONDS),
    }
    api_base = _resolve_api_base(model_config)
    if isinstance(api_base, str) and api_base.strip():
        request_kwargs["api_base"] = api_base.strip()
    api_key = _resolve_api_key(model_config)
    if api_key is not None:
        request_kwargs["api_key"] = api_key

    try:
        response = embedding(**request_kwargs)
    except Exception as exc:  # noqa: BLE001
        raise LLMError(f"LiteLLM の embedding 呼び出しに失敗しました: {exc}") from exc
    return extract_embedding_vectors(
        response,
        expected_count=len(texts),
        expected_dimension=expected_dimension,
        source_label="LiteLLM",
    )


def _load_litellm_completion() -> Callable[..., Any]:
    try:
        from litellm import completion
    except ImportError as exc:
        raise LLMError("LiteLLM がインストールされていません。依存関係を入れるには ./scripts/setup_venv.sh を実行してください。") from exc
    _configure_litellm_provider_list_suppression()
    return completion


def _load_litellm_embedding() -> Callable[..., Any]:
    try:
        from litellm import embedding
    except ImportError as exc:
        raise LLMError("LiteLLM がインストールされていません。依存関係を入れるには ./scripts/setup_venv.sh を実行してください。") from exc
    _configure_litellm_provider_list_suppression()
    return embedding


def _configure_litellm_provider_list_suppression() -> None:
    # 並列 LLM 呼び出し時も、LiteLLM のグローバル設定差し替えを一度だけ行う。
    with _LITELLM_PROVIDER_SUPPRESSION_LOCK:
        try:
            import litellm
            from litellm.litellm_core_utils import get_llm_provider_logic
        except ImportError as exc:
            raise LLMError("LiteLLM がインストールされていません。依存関係を入れるには ./scripts/setup_venv.sh を実行してください。") from exc

        if getattr(get_llm_provider_logic, "_otomekairo_provider_list_suppressed", False):
            return

        get_llm_provider_logic.litellm = _LiteLLMProviderLogicProxy(litellm)
        get_llm_provider_logic._otomekairo_provider_list_suppressed = True


def _is_openrouter_embedding_model_config(model_config: dict) -> bool:
    return _model_provider_name(model_config) == "openrouter"


def _resolve_litellm_model(model_config: dict) -> str:
    model = model_config.get("model")
    if not isinstance(model, str) or not model.strip():
        raise LLMError("model_config.model が設定されていません。")
    return model.strip()


def _resolve_openrouter_embedding_model(model_config: dict) -> str:
    model = _resolve_litellm_model(model_config)
    if model.startswith("openrouter/"):
        return model.removeprefix("openrouter/")
    return model


def _resolve_openrouter_api_base(model_config: dict) -> str:
    configured_api_base = _resolve_api_base(model_config)
    if configured_api_base is not None:
        return configured_api_base
    return OPENROUTER_DEFAULT_API_BASE


def _request_openrouter_embeddings(
    *,
    model_config: dict,
    texts: list[str],
) -> dict[str, Any]:
    api_key = _resolve_api_key(model_config)
    if api_key is None:
        raise LLMError("OpenRouter の embedding には認証トークンが必要です。")

    api_base = _resolve_openrouter_api_base(model_config)
    payload = {
        "model": _resolve_openrouter_embedding_model(model_config),
        "input": texts,
        "encoding_format": "float",
    }
    request = urllib_request.Request(
        url=f"{api_base}/embeddings",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )

    try:
        with urllib_request.urlopen(request, timeout=OPENROUTER_DEFAULT_TIMEOUT_SECONDS) as response:
            body = response.read().decode("utf-8")
    except urllib_error.HTTPError as exc:
        error_body = exc.read().decode("utf-8", errors="replace")
        detail = extract_http_error_detail(error_body)
        raise LLMError(f"OpenRouter の embedding 呼び出しに失敗しました: {exc.code} {detail}") from exc
    except urllib_error.URLError as exc:
        raise LLMError(f"OpenRouter の embedding 呼び出しに失敗しました: {exc.reason}") from exc

    try:
        payload = json.loads(body)
    except json.JSONDecodeError as exc:
        raise LLMError(f"OpenRouter の embedding 応答が正しい JSON ではありませんでした: {exc}") from exc
    if not isinstance(payload, dict):
        raise LLMError("OpenRouter の embedding 応答がオブジェクトを返しませんでした。")
    return payload


def _resolve_api_base(model_config: dict) -> str | None:
    configured_api_base = model_config.get("api_base")
    if isinstance(configured_api_base, str) and configured_api_base.strip():
        return configured_api_base.strip()
    if _model_provider_name(model_config) == "openrouter":
        return OPENROUTER_DEFAULT_API_BASE
    return None


def _model_provider_name(model_config: dict) -> str:
    model = model_config.get("model")
    if not isinstance(model, str):
        return ""
    normalized_model = model.strip()
    if not normalized_model:
        return ""
    return normalized_model.split("/", 1)[0]


def _resolve_api_key(model_config: dict) -> str | None:
    value = model_config.get("api_key")
    if isinstance(value, str) and value.strip():
        return value.strip()
    return None


def _resolve_max_output_tokens(model_config: dict) -> int | None:
    if "max_output_tokens" not in model_config:
        return None
    value = model_config["max_output_tokens"]
    if type(value) is not int or value < 1:
        raise LLMError("max_output_tokens は正の整数である必要があります。")
    return value


def _resolve_timeout_seconds(model_config: dict, *, default: float) -> float:
    value = model_config.get("timeout_seconds")
    if isinstance(value, bool):
        return default
    if isinstance(value, (int, float)) and value > 0:
        return float(value)
    return default


def _resolve_reasoning_effort(model_config: dict) -> str | None:
    value = model_config.get("reasoning_effort")
    if not isinstance(value, str):
        return None
    trimmed_value = value.strip()
    if not trimmed_value:
        return None
    return trimmed_value


def _resolve_web_search_options(model_config: dict) -> dict[str, Any] | None:
    value = model_config.get("web_search_enabled")
    if value is True:
        return {}
    return None
