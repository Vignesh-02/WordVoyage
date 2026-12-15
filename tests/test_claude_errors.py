from datetime import date
from types import SimpleNamespace
from unittest.mock import Mock

import anthropic
import httpx
import pytest

from wordvoyage.generate.claude_writer import ClaudeAccountError, generate_word_payload

CREDIT_MSG = ("Your credit balance is too low to access the Anthropic API. "
              "Please go to Plans & Billing to upgrade or purchase credits.")


def api_error(cls, status, message):
    request = httpx.Request("POST", "https://api.anthropic.com/v1/messages")
    response = httpx.Response(status, request=request, headers={"request-id": "req_test123"})
    body = {"type": "error", "error": {"type": "invalid_request_error", "message": message}}
    return cls(message, response=response, body=body)


def patch_client(monkeypatch, side_effect):
    create = Mock(side_effect=side_effect)
    monkeypatch.setattr(anthropic, "Anthropic",
                        lambda **kw: SimpleNamespace(messages=SimpleNamespace(create=create)))
    return create


def generate():
    return generate_word_payload(date(2026, 10, 6), "key", "model", allow_fallback=False)


def test_low_credit_balance_stops_after_one_call(monkeypatch):
    create = patch_client(monkeypatch, [api_error(anthropic.BadRequestError, 400, CREDIT_MSG)])
    with pytest.raises(ClaudeAccountError) as info:
        generate()
    assert create.call_count == 1
    message = str(info.value)
    assert "credit balance" in message
    assert "Plans & Billing" in message
    assert "req_test123" in message


@pytest.mark.parametrize("cls,status,hint", [
    (anthropic.AuthenticationError, 401, "CLAUDE_API_KEY"),
    (anthropic.PermissionDeniedError, 403, "Not retrying"),
    (anthropic.NotFoundError, 404, "CLAUDE_MODEL"),
])
def test_other_account_errors_stop_after_one_call(monkeypatch, cls, status, hint):
    create = patch_client(monkeypatch, [api_error(cls, status, "nope")])
    with pytest.raises(ClaudeAccountError, match=hint):
        generate()
    assert create.call_count == 1


def test_account_error_is_still_a_runtime_error(monkeypatch):
    patch_client(monkeypatch, [api_error(anthropic.BadRequestError, 400, CREDIT_MSG)])
    with pytest.raises(RuntimeError):
        generate()


def test_server_errors_are_still_retried(monkeypatch):
    create = patch_client(monkeypatch, [api_error(anthropic.InternalServerError, 500, "boom")] * 3)
    with pytest.raises(RuntimeError, match="Claude generation failed") as info:
        generate()
    assert not isinstance(info.value, ClaudeAccountError)
    assert create.call_count == 3
