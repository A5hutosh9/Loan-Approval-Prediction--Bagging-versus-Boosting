from types import SimpleNamespace

import pytest

import ai_explainer


class FakeModels:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = []

    def generate_content(self, **kwargs):
        self.calls.append(kwargs)
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return SimpleNamespace(text=outcome)


class FakeClient:
    def __init__(self, outcomes):
        self.models = FakeModels(outcomes)
        self.closed = False

    def close(self):
        self.closed = True


def _patch_client(monkeypatch, client):
    monkeypatch.setattr(ai_explainer, "get_gemini_api_key", lambda: "test-key")
    monkeypatch.setattr(ai_explainer, "_create_gemini_client", lambda api_key: client)


def test_generate_uses_fast_stable_primary_model(monkeypatch):
    client = FakeClient(["A grounded explanation."])
    _patch_client(monkeypatch, client)
    monkeypatch.setattr(
        ai_explainer, "_model_candidates", lambda: ("gemini-3.5-flash-lite",)
    )

    text, model = ai_explainer.generate_gemini_text("Explain these metrics.")

    assert text == "A grounded explanation."
    assert model == "gemini-3.5-flash-lite"
    assert client.models.calls[0]["model"] == "gemini-3.5-flash-lite"
    assert client.models.calls[0]["config"]["max_output_tokens"] == 700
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
        lambda: ("retired-model", "gemini-3.8-flash"),
    )

    text, model = ai_explainer.generate_gemini_text("Explain this.")

    assert text == "Fallback explanation."
    assert model == "gemini-3.8-flash"
    assert [call["model"] for call in client.models.calls] == [
        "retired-model",
        "gemini-3.8-flash",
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
        lambda: ("gemini-3.5-flash-lite", "gemini-3.8-flash"),
    )

    text, model = ai_explainer.generate_gemini_text("Explain this.")

    assert text == "Recovered explanation."
    assert model == "gemini-3.8-flash"
    assert len(client.models.calls) == 2
    assert client.closed is True


def test_generate_falls_back_after_quota_error(monkeypatch):
    client = FakeClient([
        RuntimeError("429 RESOURCE_EXHAUSTED: quota exceeded"),
        "Fallback explanation.",
    ])
    _patch_client(monkeypatch, client)
    monkeypatch.setattr(
        ai_explainer,
        "_model_candidates",
        lambda: ("limited-model", "gemini-3.8-flash"),
    )

    text, model = ai_explainer.generate_gemini_text("Explain this.")

    assert text == "Fallback explanation."
    assert model == "gemini-3.8-flash"
    assert len(client.models.calls) == 2
    assert client.closed is True


def test_authentication_failure_stops_without_trying_other_models(monkeypatch):
    client = FakeClient([RuntimeError("401 API_KEY_INVALID")])
    _patch_client(monkeypatch, client)
    monkeypatch.setattr(
        ai_explainer,
        "_model_candidates",
        lambda: ("gemini-3.5-flash-lite", "gemini-3.8-flash"),
    )

    with pytest.raises(RuntimeError, match="Check the API key"):
        ai_explainer.generate_gemini_text("Explain this.")

    assert len(client.models.calls) == 1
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

    assert candidates == ("custom-model", "gemini-3.8-flash")


def test_quota_error_detector_recognises_http_429():
    assert ai_explainer.is_quota_error(RuntimeError("429 RESOURCE_EXHAUSTED"))
