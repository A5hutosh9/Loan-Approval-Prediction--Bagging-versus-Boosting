import numpy as np
import pandas as pd
from sklearn.compose import ColumnTransformer
from sklearn.ensemble import RandomForestClassifier
from sklearn.impute import SimpleImputer
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder

from model_explainer import (
    CATEGORICAL_FEATURES,
    FEATURE_COLUMNS,
    NUMERIC_FEATURES,
    build_local_explanation_summary,
    compute_local_shap_explanation,
)


def _fit_test_model():
    rng = np.random.default_rng(17)
    rows = 100
    frame = pd.DataFrame(
        {
            "no_of_dependents": rng.integers(0, 5, rows),
            "education": rng.choice(["Graduate", "Not Graduate"], rows),
            "self_employed": rng.choice(["Yes", "No"], rows),
            "income_annum": rng.integers(500_000, 10_000_000, rows),
            "loan_amount": rng.integers(100_000, 30_000_000, rows),
            "loan_term": rng.integers(5, 30, rows),
            "cibil_score": rng.integers(300, 900, rows),
            "residential_assets_value": rng.integers(0, 10_000_000, rows),
            "commercial_assets_value": rng.integers(0, 10_000_000, rows),
            "luxury_assets_value": rng.integers(0, 10_000_000, rows),
            "bank_asset_value": rng.integers(0, 10_000_000, rows),
        }
    )
    target = (
        (frame["cibil_score"] > 600) & (frame["income_annum"] > 3_000_000)
    ).astype(int)
    preprocess = ColumnTransformer(
        [
            ("numeric", SimpleImputer(strategy="median"), NUMERIC_FEATURES),
            (
                "categorical",
                Pipeline(
                    [
                        ("imputer", SimpleImputer(strategy="most_frequent")),
                        ("onehot", OneHotEncoder(handle_unknown="ignore")),
                    ]
                ),
                CATEGORICAL_FEATURES,
            ),
        ]
    )
    model = Pipeline(
        [
            ("preprocess", preprocess),
            ("classifier", RandomForestClassifier(n_estimators=25, random_state=17)),
        ]
    )
    model.fit(frame[FEATURE_COLUMNS], target)
    return model, frame


def test_shap_explanation_reconciles_with_saved_pipeline_probability():
    model, reference = _fit_test_model()
    applicant = pd.DataFrame(
        [
            {
                "no_of_dependents": 2,
                "education": "Graduate",
                "self_employed": "No",
                "income_annum": 1_000_000,
                "loan_amount": 5_000_000,
                "loan_term": 12,
                "cibil_score": 500,
                "residential_assets_value": 200_000,
                "commercial_assets_value": 0,
                "luxury_assets_value": 0,
                "bank_asset_value": 100_000,
            }
        ]
    )

    details = compute_local_shap_explanation(
        model, applicant, reference, background_size=20, permutations=2
    )

    assert len(details["features"]) == len(FEATURE_COLUMNS)
    assert details["additivity_error"] < 0.02
    assert np.isclose(
        details["base_probability"] + sum(item["impact"] for item in details["features"]),
        details["model_probability"],
        atol=0.02,
    )
    summary = build_local_explanation_summary(details)
    assert "SHAP contributions" in summary
    assert "not causes" in summary
    assert "reference baseline" in summary


def test_shap_explanation_accepts_padded_csv_categories():
    model, reference = _fit_test_model()
    reference["education"] = reference["education"].map(lambda value: f" {value} ")
    reference["self_employed"] = reference["self_employed"].map(lambda value: f" {value} ")
    applicant = reference[FEATURE_COLUMNS].iloc[[0]].copy()
    applicant["education"] = applicant["education"].str.strip()
    applicant["self_employed"] = applicant["self_employed"].str.strip()

    details = compute_local_shap_explanation(
        model, applicant, reference, background_size=20, permutations=1
    )
    assert len(details["features"]) == len(FEATURE_COLUMNS)
    assert details["additivity_error"] < 0.02



def test_gemini_explanation_validator_accepts_prediction_facts():
    from model_explainer import validate_gemini_prediction_explanation

    text = (
        "### Prediction\nThe model predicts APPROVED. Approval probability: 82.0%. "
        "Rejection probability: 18.0%. The remaining sections explain the SHAP evidence."
    )
    assert validate_gemini_prediction_explanation(
        text,
        predicted_label="APPROVED",
        approval_probability=0.82,
        rejection_probability=0.18,
    ) == text


def test_gemini_explanation_validator_rejects_missing_probability():
    import pytest
    from model_explainer import validate_gemini_prediction_explanation

    with pytest.raises(ValueError, match="omitted the predicted result"):
        validate_gemini_prediction_explanation(
            "The model predicts APPROVED. The supplied feature contributions are discussed here.",
            predicted_label="APPROVED",
            approval_probability=0.82,
            rejection_probability=0.18,
        )



def test_local_experiment_explanation_compares_metrics_and_reports_limits():
    import pandas as pd

    from ai_explainer import build_local_experiment_explanation

    results = pd.DataFrame(
        [
            {
                "Model": "Bagging",
                "Train Accuracy": 0.99,
                "Validation Accuracy": 0.97,
                "Train F1": 0.98,
                "Validation F1": 0.96,
                "Train ROC-AUC": 0.995,
                "Validation ROC-AUC": 0.99,
                "Accuracy Gap": 0.02,
                "F1 Gap": 0.02,
                "ROC-AUC Gap": 0.005,
            },
            {
                "Model": "Gradient Boosting",
                "Train Accuracy": 0.985,
                "Validation Accuracy": 0.975,
                "Train F1": 0.985,
                "Validation F1": 0.97,
                "Train ROC-AUC": 0.99,
                "Validation ROC-AUC": 0.992,
                "Accuracy Gap": 0.01,
                "F1 Gap": 0.015,
                "ROC-AUC Gap": -0.002,
            },
        ]
    )

    explanation = build_local_experiment_explanation(
        results, 200, 8, "loan_status"
    )

    assert "Bagging" in explanation
    assert "Gradient Boosting" in explanation
    assert "Accuracy" in explanation
    assert "F1-score" in explanation
    assert "ROC-AUC" in explanation
    assert "F1 +2.00 pp" in explanation
    assert "ROC-AUC +0.50 pp" in explanation
    assert "cross-validation" in explanation
    assert "not independent external validation" in explanation
    assert "positive class (class 1)" in explanation
