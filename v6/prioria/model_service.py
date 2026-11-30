"""Optional, fail-closed loading for the three V6 triage pipelines.

The simulator never substitutes a synthetic class when artifacts are absent or
incompatible. Models are expected in ``models/`` (or PRIORIA_MODELS_DIR) as
``prioria_xgboost.pkl``, ``prioria_lightgbm.pkl`` and
``prioria_catboost.pkl``. Each pipeline declares which intake fields it uses.
Current artifacts declare only ``chief_complaint``; retrained artifacts can
also consume demographic and vital-sign fields already present in the intake.
"""
from __future__ import annotations

import json
import logging
import os
import platform
from importlib.metadata import PackageNotFoundError, version as package_version
from functools import lru_cache
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[1]
MODEL_NAMES = ("XGBoost", "LightGBM", "CatBoost")
MODEL_FILES = {
    "XGBoost": "prioria_xgboost.pkl",
    "LightGBM": "prioria_lightgbm.pkl",
    "CatBoost": "prioria_catboost.pkl",
}
LEGACY_MODEL_FILES = {
    "XGBoost": "prioria_xgboost.joblib",
    "LightGBM": "prioria_lightgbm.joblib",
    "CatBoost": "prioria_catboost.joblib",
}
INPUT_COLUMNS = (
    "sex", "age", "arrival_mode", "temperature_c", "systolic_bp",
    "diastolic_bp", "heart_rate", "respiratory_rate", "spo2_pct",
    "glasgow", "eva", "hgt", "chief_complaint",
)
LOGGER = logging.getLogger(__name__)


def _models_dir() -> Path:
    return Path(os.environ.get("PRIORIA_MODELS_DIR", ROOT / "models"))


def _metadata_path(model_path: Path) -> Path:
    return model_path.with_suffix(".metadata.json")


def _feature_names(model: Any, metadata: dict[str, Any]) -> list[str] | None:
    declared = metadata.get("features")
    if isinstance(declared, list) and all(isinstance(name, str) for name in declared):
        return declared
    names = getattr(model, "feature_names_in_", None)
    if names is None:
        names = getattr(getattr(model, "named_steps", {}).get("preprocess"),
                        "feature_names_in_", None)
    if names is None:
        return None
    return [str(name) for name in names]


def _version_mismatches(metadata: dict[str, Any]) -> list[str]:
    recorded = metadata.get("versions", {})
    distributions = {
        "scikit_learn": "scikit-learn",
        "numpy": "numpy", "pandas": "pandas", "joblib": "joblib",
        "xgboost": "xgboost", "lightgbm": "lightgbm", "catboost": "catboost",
    }
    mismatches = []
    expected_python = recorded.get("python")
    if expected_python:
        expected_minor = ".".join(str(expected_python).split(".")[:2])
        actual_minor = ".".join(platform.python_version().split(".")[:2])
        if expected_minor != actual_minor:
            mismatches.append(f"Python {actual_minor} (requiere {expected_minor})")
    for key, distribution in distributions.items():
        expected = recorded.get(key)
        if not expected and key == "scikit_learn":
            expected = recorded.get("sklearn")
        if not expected:
            continue
        try:
            actual = package_version(distribution)
        except PackageNotFoundError:
            mismatches.append(f"{distribution} ausente")
            continue
        if str(expected) != actual:
            mismatches.append(f"{distribution} {actual} (requiere {expected})")
    return mismatches


@lru_cache(maxsize=1)
def _load_models() -> dict[str, dict[str, Any]]:
    loaded: dict[str, dict[str, Any]] = {}
    folder = _models_dir()
    for name, filename in MODEL_FILES.items():
        path = folder / filename
        if not path.is_file():
            legacy_path = folder / LEGACY_MODEL_FILES[name]
            if legacy_path.is_file():
                path = legacy_path
            else:
                loaded[name] = {"status": "missing", "message": "Artefacto no instalado."}
                continue
        try:
            import joblib

            meta_path = _metadata_path(path)
            metadata = (json.loads(meta_path.read_text(encoding="utf-8"))
                        if meta_path.is_file() else {})
            mismatches = _version_mismatches(metadata)
            if mismatches:
                loaded[name] = {
                    "status": "incompatible",
                    "message": "Versiones distintas a las usadas al serializar el modelo.",
                    "version_mismatches": mismatches,
                }
                continue
            model = joblib.load(path)
            features = _feature_names(model, metadata)
            if not features:
                loaded[name] = {
                    "status": "incompatible",
                    "message": "El artefacto no declara las variables de entrada.",
                }
                continue
            missing = [feature for feature in features if feature not in INPUT_COLUMNS]
            if missing:
                loaded[name] = {
                    "status": "incompatible",
                    "message": "El artefacto requiere variables que la cabina no entrega.",
                    "missing_features": missing[:8],
                }
                continue
            loaded[name] = {
                "status": "ready", "model": model, "features": features,
                "metadata": metadata,
            }
        except Exception as exc:  # A missing optional ML runtime must not break the app.
            LOGGER.exception("No se pudo cargar el artefacto de %s desde %s", name, path)
            loaded[name] = {
                "status": "error",
                "message": f"No se pudo cargar el artefacto ({type(exc).__name__}).",
            }
    return loaded


def model_status() -> dict[str, Any]:
    loaded = _load_models()
    rows = [{"model": name, "status": entry["status"],
             "message": entry.get("message"),
             "features": entry.get("features", []),
             "feature_mode": (
                 "texto + clínico" if len(entry.get("features", [])) > 1
                 else "solo texto" if entry.get("features") == ["chief_complaint"]
                 else None
             )}
            for name, entry in loaded.items()]
    ready = sum(row["status"] == "ready" for row in rows)
    return {
        "models": rows,
        "ready_count": ready,
        "ensemble_ready": ready == len(MODEL_NAMES),
        "required_input_columns": list(INPUT_COLUMNS),
        "artifact_directory": str(_models_dir()),
    }


def predict_all(intake: dict[str, Any]) -> dict[str, Any]:
    """Run all compatible models and return a 2/3 vote only when all are ready."""
    try:
        import pandas as pd
    except ImportError:
        return {"status": "unavailable", "predictions": [], "vote": None,
                "message": "Falta pandas en el entorno de inferencia."}

    loaded = _load_models()
    predictions: list[dict[str, Any]] = []
    for name in MODEL_NAMES:
        entry = loaded[name]
        if entry["status"] != "ready":
            predictions.append({"model": name, "status": entry["status"],
                                "message": entry.get("message"),
                                "features": entry.get("features", [])})
            continue
        stage = "prepare_input"
        try:
            row = {column: intake[column] for column in entry["features"]}
            frame = pd.DataFrame([row], columns=entry["features"])
            model = entry["model"]
            stage = "predict"
            value = model.predict(frame)[0]
            category = _decode_category(value, entry["metadata"].get("class_to_int"))
            confidence = None
            if hasattr(model, "predict_proba"):
                try:
                    stage = "predict_proba"
                    probabilities = model.predict_proba(frame)[0]
                    classes = list(getattr(model, "classes_", range(len(probabilities))))
                    for class_value, probability in zip(classes, probabilities):
                        if _decode_category(class_value, entry["metadata"].get("class_to_int")) == category:
                            confidence = round(float(probability), 4)
                            break
                except Exception:
                    # A probability failure should not discard a valid predicted class.
                    LOGGER.exception("No se pudieron calcular probabilidades para %s", name)
            predictions.append({"model": name, "status": "ready",
                                "category": category, "confidence": confidence,
                                "features": entry["features"]})
        except Exception as exc:
            LOGGER.exception("Falló la inferencia de %s en la etapa %s", name, stage)
            predictions.append({"model": name, "status": "error",
                                "message": f"Error de inferencia ({type(exc).__name__}).",
                                "features": entry.get("features", [])})

    categories = [item["category"] for item in predictions
                  if item.get("status") == "ready"]
    vote = None
    if len(categories) == len(MODEL_NAMES):
        counts = {category: categories.count(category) for category in set(categories)}
        winner, votes = max(counts.items(), key=lambda pair: pair[1])
        if votes >= 2:
            vote = {"category": winner, "votes": votes, "total": len(MODEL_NAMES)}
    return {
        "status": "ready" if len(categories) == len(MODEL_NAMES) else "partial_or_unavailable",
        "predictions": predictions,
        "models": [{"model": name, "status": item.get("status", "error"),
                    "message": item.get("message"),
                    "features": item.get("features", []),
                    "feature_mode": (
                        "texto + clínico" if len(item.get("features", [])) > 1
                        else "solo texto" if item.get("features") == ["chief_complaint"]
                        else None
                    )}
                   for name, item in loaded.items()],
        "vote": vote,
        "message": (
            "Voto preliminar 2/3; requiere validación humana."
            if vote else "No existe una mayoría 2/3; requiere decisión humana."
        ),
    }


def _decode_category(value: Any, class_to_int: Any) -> str:
    # CatBoost's multiclass pipeline may return shape (n, 1), so a single
    # prediction can arrive here as a one-element ndarray rather than a scalar.
    item = getattr(value, "item", None)
    if callable(item):
        try:
            value = item()
        except (TypeError, ValueError):
            pass
    while isinstance(value, (list, tuple)) and len(value) == 1:
        value = value[0]
    if isinstance(value, bytes):
        value = value.decode("utf-8", errors="replace")
    text = str(value).strip().upper()
    if text in {"C1", "C2", "C3", "C4", "C5"}:
        return text
    if isinstance(class_to_int, dict):
        for category, encoded in class_to_int.items():
            try:
                if int(encoded) == int(value):
                    return str(category).upper()
            except (TypeError, ValueError):
                continue
    try:
        index = int(value)
        if 0 <= index <= 4:
            return f"C{index + 1}"
    except (TypeError, ValueError):
        pass
    raise ValueError("La clase del modelo no corresponde a C1–C5.")
