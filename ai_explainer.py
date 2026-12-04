"""Shared, resilient Gemini helper for optional AI explanations."""
import logging
import os
import re
import time

import streamlit as st

logger = logging.getLogger(__name__)

# Prefer Google's current stable general-purpose model. Keep stable fallbacks so
# a model retirement or temporary model-specific limit does not disable AI help.
DEFAULT_GEMINI_MODEL = "gemini-4-hydrogen"
GEMINI_FALLBACK_MODELS = (
    "gemini-3.8-flash",
    "gemini-3.5-flash-lite",
)
TRANSIENT_STATUS_CODES = {500, 502, 503, 504}
MODEL_UNAVAILABLE_STATUS_CODES = {404}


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
    """Create the current Google Gen AI client using its recommended API."""
    try:
        from google import genai
    except ImportError as error:
        raise RuntimeError(
            "The Google Gen AI SDK is not installed. Rebuild the app from "
            "requirements.txt so google-genai is installed."
        ) from error
    return genai.Client(api_key=api_key)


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
    match = re.search(r"\b(400|401|403|404|408|409|429|500|502|503|504)\b", str(error))
    return int(match.group(1)) if match else None


def is_quota_error(error):
    """Return True for quota/rate-limit failures (including HTTP 429)."""
    message = str(error).lower()
    return _status_code(error) == 429 or any(
        token in message
        for token in (
            "quota",
            "resource_exhausted",
            "daily limit",
            "billing",
            "too_many_requests",
            "rate_limit",
            "rate limit",
        )
    )


def _is_model_unavailable(error):
    message = str(error).lower()
    return (
        _status_code(error) in MODEL_UNAVAILABLE_STATUS_CODES
        or any(
            token in message
            for token in (
                "model_not_found",
                "model not found",
                "unknown model",
                "unsupported model",
                "model is not available",
                "not supported in this api version",
            )
        )
    )


def _is_transient_error(error):
    message = str(error).lower()
    return (
        _status_code(error) in TRANSIENT_STATUS_CODES
        or any(
            token in message
            for token in (
                "timeout",
                "timed out",
                "connection reset",
                "temporarily unavailable",
                "service unavailable",
                "overloaded",
            )
        )
    )


def _safe_error_message(error, api_key):
    """Return useful diagnostics without ever displaying the API key."""
    message = str(error).replace(api_key, "[redacted]")
    return message[:700] or error.__class__.__name__


def generate_gemini_text(prompt, api_key=None, max_output_tokens=700):
    """
    Generate text using the Gemini Interactions API.

    A configurable stable primary model is tried first, followed by stable
    fallbacks. Transient provider/network failures are retried with backoff.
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
            for attempt in range(3):
                try:
                    interaction = client.interactions.create(
                        model=model_name,
                        input=prompt,
                        generation_config={
                            "temperature": 0.25,
                            "max_output_tokens": max_output_tokens,
                        },
                    )
                    response_text = getattr(interaction, "output_text", None)
                    if response_text and response_text.strip():
                        return response_text.strip(), model_name

                    failures.append(f"{model_name}: Gemini returned an empty response.")
                    break

                except Exception as error:
                    details = _safe_error_message(error, key)
                    failures.append(f"{model_name}: {details}")
                    status = _status_code(error)

                    # Retry temporary service/network failures on the same model.
                    if _is_transient_error(error) and attempt < 2:
                        time.sleep(2 ** attempt)
                        continue

                    # A model-specific 404/429 or unavailable model can be
                    # recovered by trying the next stable model in the list.
                    if _is_model_unavailable(error) or is_quota_error(error):
                        break

                    # Authentication, permission, malformed request and other
                    # non-transient errors will not be fixed by changing models.
                    if status in (400, 401, 403) or not _is_transient_error(error):
                        raise RuntimeError(
                            "Gemini request failed. Check the API key, Gemini API "
                            f"access, and request settings. Details: {details}"
                        ) from error

            # Try the next configured model after a model-specific failure.
            continue
    finally:
        close = getattr(client, "close", None)
        if callable(close):
            close()

    details = " | ".join(failures[-6:])
    raise RuntimeError(
        "Gemini could not complete the request with the configured model or its "
        f"fallbacks. Check model access and quota, then retry. Details: {details}"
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
