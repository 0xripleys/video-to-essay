"""Tests for the LLM wrapper module."""

import json
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from video_to_essay import llm


def test_strip_image_bytes_replaces_data_url() -> None:
    messages = [
        {
            "role": "user",
            "content": [
                {"type": "text", "text": "look"},
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/jpeg;base64,/9j/4AAQAAAA"},
                },
            ],
        }
    ]
    out = llm._strip_image_bytes(messages)
    url = out[0]["content"][1]["image_url"]["url"]
    assert url.startswith("<base64 image, sha256:")
    assert "kb>" in url
    assert "9j/4AAQ" not in url


def test_strip_image_bytes_preserves_https_url() -> None:
    messages = [
        {
            "role": "user",
            "content": [
                {
                    "type": "image_url",
                    "image_url": {"url": "https://s3.example.com/frame_0042.jpg"},
                },
            ],
        }
    ]
    out = llm._strip_image_bytes(messages)
    assert out[0]["content"][0]["image_url"]["url"] == (
        "https://s3.example.com/frame_0042.jpg"
    )


def test_strip_image_bytes_handles_text_only_messages() -> None:
    messages = [{"role": "user", "content": "hello"}]
    out = llm._strip_image_bytes(messages)
    assert out == messages


def test_strip_image_bytes_does_not_mutate_input() -> None:
    messages = [
        {
            "role": "user",
            "content": [
                {
                    "type": "image_url",
                    "image_url": {"url": "data:image/jpeg;base64,abc"},
                },
            ],
        }
    ]
    original = json.dumps(messages)
    llm._strip_image_bytes(messages)
    assert json.dumps(messages) == original


def _make_mock_response() -> MagicMock:
    response = MagicMock()
    response.usage.prompt_tokens = 100
    response.usage.completion_tokens = 50
    response.model_dump.return_value = {"id": "msg_123", "choices": []}
    response._hidden_params = {
        "additional_headers": {"llm_provider-request-id": "req_abc123"},
    }
    return response


def test_persist_writes_json_when_context_set(tmp_path: Path) -> None:
    response = _make_mock_response()
    with llm.run_context(tmp_path):
        llm._persist(
            task="summarize",
            resolved_model="anthropic/claude-haiku",
            messages=[{"role": "user", "content": "hi"}],
            kwargs={"max_tokens": 100},
            response=response,
            wall_ms=1234,
        )

    files = list((tmp_path / "llm_calls").glob("summarize_*.json"))
    assert len(files) == 1

    payload = json.loads(files[0].read_text())
    assert payload["task"] == "summarize"
    assert payload["model"] == "anthropic/claude-haiku"
    assert payload["request_id"] == "req_abc123"
    assert payload["input_tokens"] == 100
    assert payload["output_tokens"] == 50
    assert payload["wall_ms"] == 1234
    assert "cost_usd" in payload  # may be None if litellm can't price the mock
    assert payload["kwargs"] == {"max_tokens": 100}


def test_safe_completion_cost_returns_none_on_error() -> None:
    response = _make_mock_response()
    with patch.object(llm.litellm, "completion_cost", side_effect=RuntimeError("nope")):
        assert llm._safe_completion_cost(response) is None


def test_complete_records_wall_ms(tmp_path: Path) -> None:
    with patch.object(llm.litellm, "completion") as mock_completion, \
         patch.object(llm.litellm, "completion_cost", return_value=0.0042):
        mock_completion.return_value = _make_mock_response()
        with llm.run_context(tmp_path):
            llm.complete(task="summarize", messages=[{"role": "user", "content": "hi"}])

    files = list((tmp_path / "llm_calls").glob("summarize_*.json"))
    payload = json.loads(files[0].read_text())
    assert isinstance(payload["wall_ms"], int)
    assert payload["wall_ms"] >= 0
    assert payload["cost_usd"] == 0.0042


def test_persist_noop_when_context_unset(tmp_path: Path) -> None:
    response = _make_mock_response()
    llm._persist(
        task="summarize",
        resolved_model="anthropic/claude-haiku",
        messages=[],
        kwargs={},
        response=response,
    )
    assert not (tmp_path / "llm_calls").exists()


def test_run_context_resets_after_exit(tmp_path: Path) -> None:
    assert llm._step_dir.get() is None
    with llm.run_context(tmp_path):
        assert llm._step_dir.get() == tmp_path
    assert llm._step_dir.get() is None


def test_complete_resolves_model_from_models_dict() -> None:
    with patch.object(llm.litellm, "completion") as mock_completion:
        mock_completion.return_value = _make_mock_response()
        llm.complete(task="summarize", messages=[{"role": "user", "content": "hi"}])

    assert mock_completion.call_args.kwargs["model"] == llm.MODELS["summarize"]


def test_complete_uses_explicit_override() -> None:
    with patch.object(llm.litellm, "completion") as mock_completion:
        mock_completion.return_value = _make_mock_response()
        llm.complete(
            task="summarize",
            messages=[{"role": "user", "content": "hi"}],
            model="openai/gpt-5",
        )

    assert mock_completion.call_args.kwargs["model"] == "openai/gpt-5"


def test_complete_unknown_task_raises_keyerror() -> None:
    with pytest.raises(KeyError):
        llm.complete(task="not_a_real_task", messages=[])


def test_serialize_kwargs_handles_non_serializable() -> None:
    class NotSerializable:
        def __repr__(self) -> str:
            return "<NotSerializable>"

    out = llm._serialize_kwargs({"good": 1, "bad": NotSerializable()})
    assert out["good"] == 1
    assert out["bad"] == "<NotSerializable>"


# -- account / billing error detection -----------------------------------------

def test_is_account_error_by_status_code():
    import litellm

    from video_to_essay.llm import is_account_error

    for status in (401, 402, 429):
        err = litellm.APIError(status_code=status, message="x", llm_provider="openrouter", model="m")
        assert is_account_error(err), status
    err = litellm.APIError(status_code=500, message="x", llm_provider="openrouter", model="m")
    assert not is_account_error(err)


def test_is_account_error_by_message_and_chain():
    from video_to_essay.llm import is_account_error

    try:
        try:
            raise RuntimeError('{"error":{"message":"User not found.","code":401}}')
        except RuntimeError as inner:
            raise ValueError("wrapper") from inner
    except ValueError as outer:
        assert is_account_error(outer)
    assert not is_account_error(ValueError("bad JSON from model"))


def test_deepgram_billing_error_is_account_error():
    from video_to_essay.diarize import DeepgramAPIError
    from video_to_essay.llm import is_account_error

    assert is_account_error(DeepgramAPIError(402, "Insufficient funds"))
    assert not is_account_error(DeepgramAPIError(400, "bad audio"))


def test_custom_prices_registered_for_new_models():
    import litellm

    from video_to_essay.llm import CUSTOM_PRICES

    for model, (input_cost, output_cost) in CUSTOM_PRICES.items():
        cost = litellm.cost_per_token(model=model, prompt_tokens=1_000_000, completion_tokens=1_000_000)
        assert abs(sum(cost) - (input_cost + output_cost) * 1_000_000) < 1e-9
