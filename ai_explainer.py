"""Bounded-latency Gemini helper for grounded project explanations."""
import logging
import os
import re

import streamlit as st

logger = logging.getLogger(__name__)

# Prefer the stronger Flash model for explanation quality; keep Flash-Lite as fallback.
DEFAULT_GEMINI_MODEL = "gemini-3.8-flash"
GEMINI_FALLBACK_MODELS = ("gemini-3.5-flash-lite",)
TRANSIENT_STATUS_CODES = {408, 500, 502, 503, 504}
MODEL_UNAVAILABLE_STATUS_CODES = {404}
GEMINI_REQUEST_TIMEOUT_MS = 25000


def _read_setting(name, default=""):
    """Read one setting from Streamlit Secrets, then environment variables."""
    try:
        value = st.secrets.get(name, default)
    except Exception:
        value = default
    return (value or os.environ.get(name, default) or default).strip()


def get_gemini_api_key():
    """Read the API key from Streamlit Secrets, then environment variables."""
    return _read_setting("GEMINI_API_KEY")


def _model_candidates():
    """Build a de-duplicated model fallback list with an optional user override."""
    preferred = _read_setting("GEMINI_MODEL", DEFAULT_GEMINI_MODEL)
    return tuple(dict.fromkeys((preferred, *GEMINI_FALLBACK_MODELS)))


def _create_gemini_client(api_key):
    """Create the recommended Google Gen AI client with bounded request time."""
    try:
        from google import genai
        from google.genai import types
    except ImportError as error:
        raise RuntimeError(
            "The Google Gen AI SDK is not installed. Rebuild the app from "
            "requirements.txt so google-genai is installed."
        ) from error

    http_options = types.HttpOptions(
        timeout=GEMINI_REQUEST_TIMEOUT_MS,
        retry_options=types.HttpRetryOptions(
            attempts=1,
            initial_delay=0.5,
            max_delay=1.0,
            exp_base=2.0,
            jitter=0.0,
            http_status_codes=[],
        ),
    )
    return genai.Client(api_key=api_key, http_options=http_options)


def _status_code(error):
    """Extract an HTTP status from common Google SDK exception shapes."""
    for value in (
        getattr(error, "code", None),
        getattr(error, "status_code", None),
        getattr(getattr(error, "response", None), "status_code", None),
    ):
        try:
            if value is not None:
                return int(value)
        except (TypeError, ValueError):
            pass
    match = re.search(r"\\b(400|401|403|404|408|409|429|500|502|503|504)\\b", str(error))
    return int(match.group(1)) if match else None


def is_quota_error(error):
    """Return True for quota/rate-limit failures (including HTTP 429)."""
    message = str(error).lower()
    return _status_code(error) == 429 or any(
        token in message
        for token in (
            "quota", "resource_exhausted", "daily limit", "billing",
            "too_many_requests", "rate_limit", "rate limit",
        )
    )


def _is_model_unavailable(error):
    message = str(error).lower()
    return (
        _status_code(error) in MODEL_UNAVAILABLE_STATUS_CODES
        or any(token in message for token in (
            "model_not_found", "model not found", "unknown model",
            "unsupported model", "model is not available",
            "not supported in this api version",
        ))
    )


def _is_transient_error(error):
    message = str(error).lower()
    return (
        _status_code(error) in TRANSIENT_STATUS_CODES
        or any(token in message for token in (
            "timeout", "timed out", "connection reset",
            "temporarily unavailable", "service unavailable", "overloaded",
        ))
    )


def _safe_error_message(error, api_key):
    """Return useful diagnostics without ever displaying the API key."""
    message = str(error).replace(api_key, "[redacted]")
    return message[:700] or error.__class__.__name__


def generate_gemini_text(prompt, api_key=None, max_output_tokens=900):
    """
    Generate text with the recommended Gemini Interactions API.

    Each model is tried once with a 25-second request timeout. A single fallback
    is attempted only for model access, quota, or temporary service errors.
    """
    key = (api_key or get_gemini_api_key()).strip()
    if not key:
        raise RuntimeError(
            "Gemini API key is missing. Add GEMINI_API_KEY in Streamlit "
            "App Settings → Secrets."
        )

    client = _create_gemini_client(key)
    failures = []
    try:
        for model_name in _model_candidates():
            try:
                interaction = client.interactions.create(
                    model=model_name,
                    input=prompt,
                    store=False,
                    generation_config={
                        "temperature": 0.1,
                        "max_output_tokens": max_output_tokens,
                        "thinking_level": "low",
                    },
                )
                response_text = getattr(interaction, "output_text", None)
                if response_text and response_text.strip():
                    return response_text.strip(), model_name

                status = getattr(interaction, "status", "unknown")
                errors = getattr(interaction, "errors", None)
                failures.append(
                    f"{model_name}: no text returned (interaction status: {status}; errors: {errors})."
                )
                continue

            except Exception as error:
                details = _safe_error_message(error, key)
                failures.append(f"{model_name}: {details}")
                status = _status_code(error)

                if _is_model_unavailable(error) or is_quota_error(error) or _is_transient_error(error):
                    logger.warning(
                        "Gemini model %s failed; trying the single fallback: %s",
                        model_name,
                        details,
                    )
                    continue

                if status in (400, 401, 403):
                    raise RuntimeError(
                        "Gemini request was rejected. Check the API key, Gemini API "
                        f"access, and request settings. Details: {details}"
                    ) from error

                raise RuntimeError("Gemini request failed. Details: " + details) from error
    finally:
        close = getattr(client, "close", None)
        if callable(close):
            close()

    details = " | ".join(failures[-3:])
    raise RuntimeError(
        "Gemini could not complete the explanation within the bounded retry policy. "
        "Check model access, API status, and quota. Details: " + details
    )


def render_live_experiment_explanation(results_df, dataset_rows, dataset_columns, target_column):
    """Render an on-demand, session-cached explanation of experiment metrics."""
    st.subheader("AI Explanation")
    st.caption("An optional Gemini-generated interpretation of the current experiment.")

    api_key = get_gemini_api_key()
    if not api_key:
        st.info(
            "AI explanations are optional. Add GEMINI_API_KEY in Streamlit App "
            "Settings → Secrets to enable this feature."
        )
        return

    explanation_key = "experiment_ai_explanation"
    model_key = "experiment_ai_model"

    if st.button("✨ Generate AI Explanation", key="generate_experiment_ai", type="primary"):
        st.session_state.pop(explanation_key, None)
        st.session_state.pop(model_key, None)
        metrics_csv = results_df.to_csv(index=False)
        prompt = f"""
You are a careful machine-learning guide explaining a portfolio project experiment.
Dataset: {dataset_rows} rows × {dataset_columns} columns.
Target: {target_column}.
Use only these supplied results:
{metrics_csv}

Write a specific, evidence-based interpretation of the supplied experiment results.
Use these short sections:
1. Overall comparison: identify the highest validation accuracy, F1 and ROC-AUC
   from the supplied table, naming the model and exact values for each. A model may
   lead on one metric but not another.
2. What the metrics mean: explain accuracy, F1 and ROC-AUC in plain English, including
   that F1 and ROC-AUC treat encoded class 1 as the positive class.
3. Generalisation: compare train and validation scores and the supplied gaps. Point
   out unusually large gaps only when visible in the data; do not assume a small gap
   proves the model generalises to new populations.
4. Limitations: this is cross-validation on the uploaded dataset, not independent
   external validation. Mention class imbalance or metric limitations only if the
   supplied information supports it.
Rules: use only the supplied rows, dataset dimensions and target name; quote exact
numbers accurately; do not invent feature importance, causes, or a winner across all
criteria; do not give lending advice or claim real-world suitability. Explain any
trade-off rather than simply declaring one model "best". Keep it under 250 words.
"""
        try:
            with st.spinner("Gemini is preparing the explanation..."):
                explanation, model_used = generate_gemini_text(
                    prompt, api_key=api_key, max_output_tokens=700
                )
            st.session_state[explanation_key] = explanation
            st.session_state[model_key] = model_used
        except Exception as error:
            logger.exception("Gemini experiment explanation failed")
            if is_quota_error(error):
                st.error(
                    "Gemini is currently rate-limited for the available models. "
                    "The experiment results are still available; wait for quota to reset "
                    "or check the Google AI Studio usage and billing page."
                )
            else:
                st.error(f"Gemini explanation failed: {_safe_error_message(error, api_key)}")

    explanation = st.session_state.get(explanation_key)
    if explanation:
        with st.container(border=True):
            st.markdown("**GEMINI AI · EXPERIMENT REVIEW**")
            st.markdown(explanation)
            st.caption(f"Generated with {st.session_state.get(model_key, 'Gemini')}.")
