from types import SimpleNamespace

import pytest

import ai_explainer


class FakeInteractions:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def create(self, **kwargs):
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return SimpleNamespace(output_text=outcome, status="completed", errors=None)


class FakeClient:
    def __init__(self, outcomes):
        self.interactions = FakeInteractions(outcomes)
        self.closed = False

    def close(self):
        self.closed = True


def _patch_client(monkeypatch, client):
    monkeypatch.setattr(ai_explainer, "get_gemini_api_key", lambda: "test-key")
    monkeypatch.setattr(ai_explainer, "_create_gemini_client", lambda api_key: client)


def test_generate_uses_quality_first_interactions_model(monkeypatch):
    client = FakeClient(["A grounded explanation."])
    _patch_client(monkeypatch, client)
    monkeypatch.setattr(
        ai_explainer, "_model_candidates", lambda: ("gemini-3.8-flash",)
    )

    text, model = ai_explainer.generate_gemini_text("Explain these metrics.")

    assert text == "A grounded explanation."
    assert model == "gemini-3.8-flash"
    call = client.interactions.calls[0]
    assert call["model"] == "gemini-3.8-flash"
    assert call["generation_config"]["max_output_tokens"] == 900
    assert call["generation_config"]["thinking_level"] == "low"
    assert call["store"] is False
    assert client.closed is True


def test_generate_falls_back_when_primary_model_is_unavailable(monkeypatch):
    client = FakeClient([
        RuntimeError("404 NOT_FOUND: model not found"),
        "Fallback explanation.",
    ])
    _patch_client(monkeypatch, client)
    monkeypatch.setattr(
        ai_explainer,
        "_model_candidates",
        lambda: ("retired-model", "gemini-3.5-flash-lite"),
    )

    text, model = ai_explainer.generate_gemini_text("Explain this.")

    assert text == "Fallback explanation."
    assert model == "gemini-3.5-flash-lite"
    assert [call["model"] for call in client.interactions.calls] == [
        "retired-model",
        "gemini-3.5-flash-lite",
    ]
    assert client.closed is True


def test_generate_uses_one_bounded_fallback_after_temporary_failure(monkeypatch):
    client = FakeClient([
        RuntimeError("503 UNAVAILABLE: service temporarily unavailable"),
        "Recovered explanation.",
    ])
    _patch_client(monkeypatch, client)
    monkeypatch.setattr(
        ai_explainer,
        "_model_candidates",
        lambda: ("gemini-3.8-flash", "gemini-3.5-flash-lite"),
    )

    text, model = ai_explainer.generate_gemini_text("Explain this.")

    assert text == "Recovered explanation."
    assert model == "gemini-3.5-flash-lite"
    assert len(client.interactions.calls) == 2
    assert client.closed is True


def test_generate_stops_after_quota_error_without_trying_fallback(monkeypatch):
    client = FakeClient([RuntimeError("429 RESOURCE_EXHAUSTED: quota exceeded")])
    _patch_client(monkeypatch, client)
    monkeypatch.setattr(
        ai_explainer,
        "_model_candidates",
        lambda: ("limited-model", "gemini-3.5-flash-lite"),
    )

    with pytest.raises(RuntimeError, match="quota exceeded"):
        ai_explainer.generate_gemini_text("Explain this.")

    assert len(client.interactions.calls) == 1
    assert client.closed is True


def test_quota_user_message_is_friendly_and_does_not_show_provider_codes():
    message = ai_explainer.gemini_user_message(
        RuntimeError("429 RESOURCE_EXHAUSTED: daily limit")
    )

    assert "usage limit" in message
    assert "local explanation" in message
    assert "429" not in message


def test_transient_user_message_keeps_local_explanation_available():
    message = ai_explainer.gemini_user_message(
        RuntimeError("503 UNAVAILABLE: service temporarily unavailable")
    )

    assert "temporarily busy or unavailable" in message
    assert "local explanation" in message

def test_authentication_failure_stops_without_trying_other_models(monkeypatch):
    client = FakeClient([RuntimeError("401 API_KEY_INVALID")])
    _patch_client(monkeypatch, client)
    monkeypatch.setattr(
        ai_explainer,
        "_model_candidates",
        lambda: ("gemini-3.8-flash", "gemini-3.5-flash-lite"),
    )

    with pytest.raises(RuntimeError, match="Check the API key"):
        ai_explainer.generate_gemini_text("Explain this.")

    assert len(client.interactions.calls) == 1
    assert client.closed is True


def test_missing_api_key_has_clear_configuration_message(monkeypatch):
    monkeypatch.setattr(ai_explainer, "get_gemini_api_key", lambda: "")

    with pytest.raises(RuntimeError, match="GEMINI_API_KEY"):
        ai_explainer.generate_gemini_text("Explain this.")


def test_model_override_is_first_and_fallback_remains_available(monkeypatch):
    monkeypatch.setattr(
        ai_explainer,
        "_read_setting",
        lambda name, default="": "custom-model" if name == "GEMINI_MODEL" else default,
    )

    candidates = ai_explainer._model_candidates()

    assert candidates == ("custom-model", "gemini-3.5-flash-lite")


def test_quota_error_detector_recognises_http_429():
    assert ai_explainer.is_quota_error(RuntimeError("429 RESOURCE_EXHAUSTED"))
