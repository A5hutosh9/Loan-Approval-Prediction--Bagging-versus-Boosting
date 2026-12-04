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
    match = re.search(r"\b(400|401|403|404|408|409|429|500|502|503|504)\b", str(error))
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



def gemini_user_message(error):
    """Return a short, user-facing status without exposing provider diagnostics."""
    if is_quota_error(error):
        return (
            "Gemini has reached the available API usage limit. The local explanation "
            "below is still available. Try again after the quota resets or check your "
            "usage and billing in Google AI Studio."
        )
    if _is_transient_error(error):
        return (
            "Gemini is temporarily busy or unavailable. The local explanation below "
            "is still available. Please try the AI enhancement again later."
        )
    return (
        "Gemini couldn't generate the enhanced explanation. The local explanation "
        "below is still available. You can review the technical diagnostic for details."
    )


def build_local_experiment_explanation(
    results_df, dataset_rows, dataset_columns, target_column
):
    """Build a deterministic explanation from cross-validation metrics."""
    metric_specs = (
        ("accuracy", "Validation Accuracy", "Train Accuracy"),
        ("F1-score", "Validation F1", "Train F1"),
        ("ROC-AUC", "Validation ROC-AUC", "Train ROC-AUC"),
    )
    required = ["Model"]
    for _, validation_column, train_column in metric_specs:
        required.extend((validation_column, train_column))
    gap_columns = ("Accuracy Gap", "F1 Gap", "ROC-AUC Gap")
    required.extend(gap_columns)
    missing = [column for column in required if column not in results_df.columns]
    if missing:
        raise ValueError(
            "The experiment results are missing metric columns: " + ", ".join(missing)
        )
    if results_df.empty:
        raise ValueError("There are no experiment results to explain.")

    lines = [
        "### Results overview",
        (
            f"The experiment compared {len(results_df)} models using cross-validation "
            f"on {dataset_rows:,} rows and {dataset_columns} columns. "
            f"The selected target was **{target_column}**."
        ),
        "",
        "### Strongest validation results",
    ]
    for label, validation_column, _ in metric_specs:
        values = results_df[validation_column].astype(float)
        best_value = float(values.max())
        winners = results_df.loc[
            (values - best_value).abs() <= 1e-12, "Model"
        ].astype(str).tolist()
        winner_text = ", ".join(winners)
        lines.append(
            f"- **{label}:** {winner_text} recorded the highest validation score "
            f"({best_value:.4f}, or {best_value:.2%})."
        )

    lines.extend(
        [
            "",
            "### Training and validation",
            "The gaps below are training scores minus validation scores:",
        ]
    )
    gap_specs = (
        ("Accuracy", "Accuracy Gap"),
        ("F1", "F1 Gap"),
        ("ROC-AUC", "ROC-AUC Gap"),
    )
    for _, row in results_df.iterrows():
        comparisons = []
        for metric_name, gap_column in gap_specs:
            gap = float(row[gap_column])
            direction = (
                "train higher"
                if gap > 1e-12
                else "validation higher"
                if gap < -1e-12
                else "equal"
            )
            comparisons.append(
                f"{metric_name} {gap * 100:+.2f} pp ({direction})"
            )
        lines.append(f"- **{row['Model']}:** " + "; ".join(comparisons) + ".")

    gaps = results_df["Accuracy Gap"].astype(float)
    largest_gap_index = gaps.abs().idxmax()
    largest_gap_row = results_df.loc[largest_gap_index]
    largest_gap = float(largest_gap_row["Accuracy Gap"])
    lines.extend(
        [
            "",
            "### What the metrics mean",
            (
                "Accuracy is the share of correct predictions. F1 balances precision "
                "and recall for the encoded positive class (class 1). ROC-AUC measures "
                "how well the model ranks positive cases above negative cases across "
                "classification thresholds."
            ),
            "",
            "### Interpretation and limitations",
            (
                f"The largest absolute accuracy gap was for **{largest_gap_row['Model']}** "
                f"({largest_gap * 100:+.2f} percentage points). A positive gap means "
                "training accuracy was higher than validation accuracy; this can be a "
                "reason to inspect generalisation, but the gap alone does not prove "
                "overfitting."
            ),
            (
                "These scores come from cross-validation on the uploaded dataset. They "
                "are not independent external validation and do not establish how the "
                "model will perform for other populations or in a real lending process."
            ),
        ]
    )
    return "\n".join(lines)


def generate_gemini_text(prompt, api_key=None, max_output_tokens=900):
    """
    Generate text with the recommended Gemini Interactions API.

    Each model is tried once with a 25-second request timeout. A single fallback
    is attempted for unavailable models or temporary service errors, but not for
    account quota exhaustion.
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

                if is_quota_error(error):
                    # Daily/account quotas apply across model choices; another call
                    # is unlikely to help and would waste a request.
                    logger.warning(
                        "Gemini quota exhausted for model %s; skipping fallback: %s",
                        model_name,
                        details,
                    )
                    break

                if _is_model_unavailable(error) or _is_transient_error(error):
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
    """Render a local explanation first, with Gemini as an optional enhancement."""
    st.subheader("Experiment explanation")
    st.caption(
        "The interpretation is calculated from the experiment metrics. Gemini can "
        "optionally improve the wording, but is not required."
    )

    api_key = get_gemini_api_key()
    explanation_key = "experiment_ai_explanation"
    model_key = "experiment_ai_model"
    source_key = "experiment_ai_source"
    error_key = "experiment_ai_error"

    if st.button("Generate explanation", key="generate_experiment_ai", type="primary"):
        st.session_state.pop(explanation_key, None)
        st.session_state.pop(model_key, None)
        st.session_state.pop(error_key, None)
        try:
            local_explanation = build_local_experiment_explanation(
                results_df, dataset_rows, dataset_columns, target_column
            )
            st.session_state[explanation_key] = local_explanation
            st.session_state[source_key] = "LOCAL RESULTS"

            if api_key:
                metrics_csv = results_df.to_csv(index=False)
                prompt = f"""
You are a careful machine-learning guide explaining a student project experiment.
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
                    with st.spinner("Preparing the enhanced explanation..."):
                        explanation, model_used = generate_gemini_text(
                            prompt, api_key=api_key, max_output_tokens=700
                        )
                    st.session_state[explanation_key] = explanation
                    st.session_state[model_key] = model_used
                    st.session_state[source_key] = f"GEMINI · {model_used}"
                except Exception as error:
                    st.session_state[error_key] = _safe_error_message(error, api_key)
                    logger.exception("Gemini experiment explanation failed")
            else:
                st.session_state[error_key] = (
                    "Gemini API key is not configured. Add GEMINI_API_KEY in "
                    "Streamlit App Settings → Secrets to enable the optional enhancement."
                )
        except Exception as error:
            st.session_state.pop(explanation_key, None)
            st.session_state[error_key] = str(error)
            logger.exception("Local experiment explanation failed")

    explanation = st.session_state.get(explanation_key)
    error = st.session_state.get(error_key)

    if explanation and error:
        if api_key:
            st.info(gemini_user_message(error))
        else:
            st.info(
                "Gemini is not configured. This explanation was generated locally "
                "from the experiment results; add GEMINI_API_KEY in Streamlit App "
                "Settings → Secrets to enable the optional AI enhancement."
            )
    elif error and not explanation:
        st.warning(
            "The local experiment explanation could not be generated. "
            "Please check that the experiment results contain the required metrics."
        )
    elif not api_key and not explanation:
        st.info(
            "Gemini is not configured. You can still generate a complete local "
            "interpretation of the experiment results."
        )

    if error:
        with st.expander("Technical details (optional)", expanded=False):
            st.code(error)

    if explanation:
        with st.container(border=True):
            st.markdown("**EXPERIMENT REVIEW**")
            st.markdown(explanation)
            st.caption(
                f"Explanation source: {st.session_state.get(source_key, 'LOCAL RESULTS')}."
            )
