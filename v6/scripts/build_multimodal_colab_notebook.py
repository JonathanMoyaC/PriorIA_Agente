"""Create the Colab notebook that trains PriorIA's multimodal triage models."""
from pathlib import Path
import json

ROOT = Path(__file__).resolve().parents[1]
OUTPUT = ROOT / "notebooks" / "PriorIA_3_modelos_multimodal_Datos2018.ipynb"
def markdown(source):
    return {"cell_type": "markdown", "metadata": {}, "source": source.splitlines(keepends=True)}

def code(source):
    return {"cell_type": "code", "execution_count": None, "metadata": {}, "outputs": [], "source": source.splitlines(keepends=True)}

cells = [
    markdown("""# PriorIA: reentrenamiento multimodal de tres clasificadores

Este notebook entrena XGBoost, LightGBM y CatBoost usando la pestaña `Datos2018_Urgencia` de una Google Sheet accesible desde la cuenta que ejecuta Colab. Usa `CAT` como categoría objetivo y combina el motivo en español con variables demográficas y clínicas disponibles.

**Privacidad:** los datos se leen por columnas y permanecen en memoria de la sesión de Colab. `ID_PACIENTE` se usa solo para separar pacientes entre entrenamiento y prueba; no es predictor ni se exporta. No se descargan ni comparten filas, textos, IDs ni la base. El ZIP final contiene únicamente modelos, metadatos, versiones y métricas agregadas.

El modelo es un prototipo académico, no está validado para atención clínica. El holdout agrupado por paciente evita que visitas de la misma persona queden en ambos conjuntos, pero no equivale a validación temporal ni externa."""),
    code("""# Versiones alineadas con el runtime de inferencia V6.
%pip -q install numpy==2.4.6 pandas==2.2.3 scikit-learn==1.6.1 joblib==1.6.0 xgboost==3.4.1 lightgbm==4.6.0 catboost==1.2.10 gspread google-auth

import platform
print("Python de Colab:", platform.python_version())
print("Al desplegar, PRIORIA_PYTHON_VERSION debe usar este mismo major.minor.")"""),
    code("""# Autenticación privada: la cuenta de Colab debe tener acceso de lectura a la hoja.
from google.colab import auth
auth.authenticate_user()

import google.auth, gspread
credentials, _ = google.auth.default()
gc = gspread.authorize(credentials)

SPREADSHEET_ID = input("Pega el ID de la hoja de cálculo autorizada: ").strip()
WORKSHEET_NAME = "Datos2018_Urgencia"
worksheet = gc.open_by_key(SPREADSHEET_ID).worksheet(WORKSHEET_NAME)
headers = worksheet.row_values(1)
print(f"Pestaña conectada; filas declaradas: {worksheet.row_count - 1:,}")
print("Se solicitarán solo las columnas requeridas; no se imprimen filas.")"""),
    code("""# Lectura por lotes de las variables necesarias, sin pedir columnas ajenas al objetivo.
import pandas as pd
from gspread.utils import rowcol_to_a1

SOURCE_COLUMNS = [
    "ID_PACIENTE", "PAC_EDAD", "SEXO", "MEDIO", "MOTIVO_CONSULTA", "CAT",
    "PRESION", "TEMPERATURA", "SATO2", "FR", "GLASGOW", "EVA", "HGT",
]
missing = [name for name in SOURCE_COLUMNS if name not in headers]
if missing:
    raise ValueError(f"Faltan columnas requeridas en la hoja: {missing}")
column_number = {name: headers.index(name) + 1 for name in SOURCE_COLUMNS}

CHUNK_ROWS = 4000
parts = []
for start in range(2, worksheet.row_count + 1, CHUNK_ROWS):
    end = min(start + CHUNK_ROWS - 1, worksheet.row_count)
    ranges = [
        f"{rowcol_to_a1(start, column_number[name])}:{rowcol_to_a1(end, column_number[name])}"
        for name in SOURCE_COLUMNS
    ]
    columns = worksheet.batch_get(ranges, value_render_option="UNFORMATTED_VALUE")
    chunk_len = end - start + 1
    data = {}
    for name, values in zip(SOURCE_COLUMNS, columns):
        flat = [row[0] if row else None for row in values]
        data[name] = (flat + [None] * chunk_len)[:chunk_len]
    parts.append(pd.DataFrame(data))
raw = pd.concat(parts, ignore_index=True)
del parts
print(f"Datos seleccionados en memoria: {len(raw):,} filas, {len(SOURCE_COLUMNS)} columnas.")
print("No se mostrarán ejemplos de texto ni identificadores.")"""),
    code("""# Limpieza, normalización y diagnóstico agregado de cobertura.
import re, numpy as np

CLASSES = ["C1", "C2", "C3", "C4", "C5"]
CLASS_TO_INT = {label: index for index, label in enumerate(CLASSES)}
SEED = 20261129
MIN_FEATURE_COVERAGE = 0.20  # umbral previo para evitar columnas casi siempre ausentes

def normalize_class(value):
    if pd.isna(value): return None
    text = re.sub(r"[\\s_-]+", "", str(value).strip().upper()).replace("ESI", "")
    match = re.fullmatch(r"C?([1-5])(?:\\.0)?", text)
    return f"C{match.group(1)}" if match else None

def normalize_sex(value):
    text = str(value or "").strip().upper()
    if text in {"M", "MASCULINO", "HOMBRE", "H"}: return "M"
    if text in {"F", "FEMENINO", "MUJER"}: return "F"
    return "O"

def normalize_arrival(value):
    text = str(value or "").strip().upper()
    if "PROPIO" in text or "PARTICULAR" in text: return "own_means"
    if "AMBULANCIA" in text or "SAMU" in text: return "ambulance"
    if any(token in text for token in ("POLICIAL", "CARABINER", "POLICIA", "PDI", "GENDARM")):
        return "police"
    return "other"

def numeric(series):
    text = series.astype("string").str.replace(",", ".", regex=False)
    extracted = text.str.extract(r"(-?\\d+(?:\\.\\d+)?)", expand=False)
    return pd.to_numeric(extracted, errors="coerce")

def split_pressure(value):
    if pd.isna(value): return (np.nan, np.nan)
    match = re.search(r"(\\d{2,3}(?:[.,]\\d+)?)\\s*/\\s*(\\d{2,3}(?:[.,]\\d+)?)", str(value))
    if not match: return (np.nan, np.nan)
    return tuple(float(part.replace(",", ".")) for part in match.groups())

pressure = raw["PRESION"].map(split_pressure)
features = pd.DataFrame({
    "chief_complaint": raw["MOTIVO_CONSULTA"].astype("string").fillna("").str.replace(r"\\s+", " ", regex=True).str.strip(),
    "sex": raw["SEXO"].map(normalize_sex),
    "age": numeric(raw["PAC_EDAD"]),
    "arrival_mode": raw["MEDIO"].map(normalize_arrival),
    "temperature_c": numeric(raw["TEMPERATURA"]),
    "systolic_bp": pressure.map(lambda value: value[0]),
    "diastolic_bp": pressure.map(lambda value: value[1]),
    "spo2_pct": numeric(raw["SATO2"]),
    "respiratory_rate": numeric(raw["FR"]),
    "glasgow": numeric(raw["GLASGOW"]),
    "eva": numeric(raw["EVA"]),
    "hgt": numeric(raw["HGT"]),
})
features["category"] = raw["CAT"].map(normalize_class)
groups = raw["ID_PACIENTE"].astype("string").str.strip()
groups = groups.mask(groups.eq(""), pd.NA)

# Valores fuera de los rangos capturables en la cabina se tratan como ausentes.
valid_ranges = {
    "age": (18, 120), "temperature_c": (32, 43), "systolic_bp": (50, 250),
    "diastolic_bp": (20, 150), "spo2_pct": (50, 100),
    "respiratory_rate": (6, 60), "glasgow": (3, 15), "eva": (0, 10), "hgt": (20, 1000),
}
for column, (low, high) in valid_ranges.items():
    features.loc[~features[column].between(low, high), column] = np.nan

eligible = features["category"].isin(CLASSES) & features["age"].notna() & groups.notna()
features = features.loc[eligible].reset_index(drop=True)
groups = groups.loc[eligible].reset_index(drop=True)
coverage = features.drop(columns="category").notna().mean().sort_values(ascending=False)
numeric_candidates = ["age", "temperature_c", "systolic_bp", "diastolic_bp", "spo2_pct", "respiratory_rate", "glasgow", "eva", "hgt"]
NUMERIC_FEATURES = [name for name in numeric_candidates if coverage.get(name, 0) >= MIN_FEATURE_COVERAGE]
CATEGORICAL_FEATURES = ["sex", "arrival_mode"]
TEXT_FEATURES = ["chief_complaint"]
FEATURES = TEXT_FEATURES + CATEGORICAL_FEATURES + NUMERIC_FEATURES
X = features[FEATURES].copy()
y = features["category"].map(CLASS_TO_INT).astype("int64")

print(f"Episodios adultos válidos: {len(features):,}; pacientes para agrupación: {groups.nunique():,}")
print("Distribución agregada de clases:")
display(features["category"].value_counts().reindex(CLASSES, fill_value=0).rename("episodios").to_frame())
print("Cobertura de variables clínicas (sin mostrar registros):")
display((coverage.mul(100).round(1).rename("cobertura_pct").to_frame()))
print("Variables clínicas seleccionadas:", NUMERIC_FEATURES)
print("El ID de paciente se usará solo como grupo y nunca como predictor/exportación.")
if not set(CLASSES).issubset(set(features["category"])):
    raise ValueError("La hoja debe contener episodios suficientes en cada categoría C1–C5.")"""),
    code("""# Holdout 80/20 agrupado por persona: no se filtra información entre visitas del mismo ID.
from sklearn.model_selection import StratifiedGroupKFold

splitter = StratifiedGroupKFold(n_splits=5, shuffle=True, random_state=SEED)
splits = list(splitter.split(X, y, groups=groups))
train_idx, test_idx = splits[0]
X_train, X_test = X.iloc[train_idx].copy(), X.iloc[test_idx].copy()
y_train, y_test = y.iloc[train_idx].copy(), y.iloc[test_idx].copy()
train_groups, test_groups = set(groups.iloc[train_idx]), set(groups.iloc[test_idx])
if train_groups.intersection(test_groups):
    raise RuntimeError("Error: un paciente quedó en entrenamiento y prueba.")
if set(y_train.unique()) != set(range(5)) or set(y_test.unique()) != set(range(5)):
    raise ValueError("El fold no contiene todas las clases en train y test; inspecciona los conteos antes de entrenar.")
print(f"Train: {len(train_idx):,} episodios · {len(train_groups):,} pacientes")
print(f"Prueba: {len(test_idx):,} episodios · {len(test_groups):,} pacientes · sin IDs compartidos")"""),
    code("""# Pipelines multimodales: TF-IDF en español, imputación numérica y codificación categórica.
import catboost, joblib, lightgbm, sklearn, xgboost
from catboost import CatBoostClassifier
from lightgbm import LGBMClassifier
from xgboost import XGBClassifier
from sklearn.compose import ColumnTransformer
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.impute import SimpleImputer
from sklearn.pipeline import Pipeline
from sklearn.preprocessing import OneHotEncoder
from sklearn.utils.class_weight import compute_sample_weight

preprocess = ColumnTransformer([
    ("text", TfidfVectorizer(lowercase=True, strip_accents="unicode", ngram_range=(1, 2), min_df=3, max_features=15000, dtype=np.float32), "chief_complaint"),
    ("categorical", Pipeline([("imputer", SimpleImputer(strategy="constant", fill_value="desconocido")), ("onehot", OneHotEncoder(handle_unknown="ignore"))]), CATEGORICAL_FEATURES),
    ("numeric", SimpleImputer(strategy="median", add_indicator=True), NUMERIC_FEATURES),
], sparse_threshold=1.0, verbose_feature_names_out=False)

estimators = {
    "xgboost": XGBClassifier(objective="multi:softprob", num_class=5, n_estimators=300, max_depth=6, learning_rate=0.05, subsample=0.9, colsample_bytree=0.8, eval_metric="mlogloss", tree_method="hist", random_state=SEED, n_jobs=-1),
    "lightgbm": LGBMClassifier(objective="multiclass", num_class=5, n_estimators=350, num_leaves=31, learning_rate=0.05, subsample=0.9, subsample_freq=1, colsample_bytree=0.8, min_child_samples=30, random_state=SEED, n_jobs=-1, verbosity=-1),
    "catboost": CatBoostClassifier(loss_function="MultiClass", iterations=350, depth=6, learning_rate=0.05, random_seed=SEED, verbose=0, allow_writing_files=False, thread_count=-1),
}
sample_weight = compute_sample_weight("balanced", y_train)
print("Modelos y matriz de variables preparados. El entrenamiento puede tardar varios minutos en CPU.")"""),
    code("""# Ajuste y evaluación de los tres modelos con las mismas particiones.
from sklearn.metrics import accuracy_score, balanced_accuracy_score, classification_report, confusion_matrix, f1_score, recall_score
from pathlib import Path
import json, platform, zipfile
from datetime import datetime, timezone

MODEL_DIR = Path("/content/prioria_multimodal_models")
MODEL_DIR.mkdir(parents=True, exist_ok=True)
pipelines, predictions, metrics = {}, {}, {}

def summarize(y_true, predicted):
    recalls = recall_score(y_true, predicted, labels=np.arange(5), average=None, zero_division=0)
    return {
        "accuracy": float(accuracy_score(y_true, predicted)),
        "balanced_accuracy": float(balanced_accuracy_score(y_true, predicted)),
        "macro_f1": float(f1_score(y_true, predicted, labels=np.arange(5), average="macro", zero_division=0)),
        **{f"recall_{CLASSES[index]}": float(recalls[index]) for index in range(5)},
    }

for name, estimator in estimators.items():
    print(f"Entrenando {name}...")
    pipeline = Pipeline([("preprocess", preprocess), ("model", estimator)])
    pipeline.fit(X_train, y_train, model__sample_weight=sample_weight)
    predicted = np.asarray(pipeline.predict(X_test)).reshape(-1).astype(int)
    pipelines[name] = pipeline
    predictions[name] = predicted
    metrics[name] = summarize(y_test, predicted)
    metrics[name]["classification_report"] = classification_report(y_test, predicted, labels=np.arange(5), target_names=CLASSES, zero_division=0, output_dict=True)
    metrics[name]["confusion_matrix"] = confusion_matrix(y_test, predicted, labels=np.arange(5)).tolist()
    print(f"{name}: accuracy={metrics[name]['accuracy']:.3f}, Macro-F1={metrics[name]['macro_f1']:.3f}, recall C1={metrics[name]['recall_C1']:.3f}, C2={metrics[name]['recall_C2']:.3f}")

vote, disagreements = [], 0
for row in zip(*(predictions[name] for name in estimators)):
    best, count = max(((int(label), row.count(label)) for label in set(row)), key=lambda item: item[1])
    vote.append(best if count >= 2 else None)
    disagreements += count < 2
covered = [(prediction, int(target)) for prediction, target in zip(vote, y_test.tolist()) if prediction is not None]
vote_metrics = {
    "test_rows": len(vote), "majority_rows": len(covered), "coverage": len(covered) / len(vote),
    "accuracy_on_covered": float(np.mean([prediction == target for prediction, target in covered])) if covered else None,
    "accuracy_including_no_majority_as_unresolved": sum(prediction is not None and prediction == int(target) for prediction, target in zip(vote, y_test.tolist())) / len(vote),
    "no_majority_rows": int(disagreements),
}
print("Voto 2/3:", json.dumps(vote_metrics, ensure_ascii=False))
print("Revisa especialmente recall C1/C2 y falsos negativos antes de interpretar el voto.")"""),
    code("""# Exportar solo los clasificadores y métricas agregadas. No se guardan datos, IDs ni textos.
import importlib.metadata as metadata

versions = {
    "python": platform.python_version(), "scikit_learn": sklearn.__version__, "numpy": np.__version__,
    "pandas": pd.__version__, "joblib": joblib.__version__, "xgboost": xgboost.__version__,
    "lightgbm": lightgbm.__version__, "catboost": catboost.__version__,
}
for name, pipeline in pipelines.items():
    model_path = MODEL_DIR / f"prioria_{name}.pkl"
    joblib.dump(pipeline, model_path, compress=3)
    model_metrics = {key: value for key, value in metrics[name].items() if key not in {"classification_report", "confusion_matrix"}}
    model_metadata = {
        "model": name, "model_version": "prioria_v6_multimodal_1.0", "target": "triage_category",
        "classes": CLASSES, "class_to_int": CLASS_TO_INT, "features": FEATURES,
        "numeric_features": NUMERIC_FEATURES, "categorical_features": CATEGORICAL_FEATURES,
        "text_representation": "TF-IDF español, unigramas y bigramas; vectorizador incluido en pipeline",
        "source_columns": {"target": "CAT", "chief_complaint": "MOTIVO_CONSULTA", "group_only": "ID_PACIENTE"},
        "group_split": "StratifiedGroupKFold, 5 folds, fold 0; grouped by patient ID",
        "patient_id_used_as_feature": False, "patient_rows_train": len(train_idx), "patient_rows_test": len(test_idx),
        "coverage_threshold": MIN_FEATURE_COVERAGE, "coverage": {key: float(coverage[key]) for key in FEATURES if key in coverage.index},
        "test_metrics": model_metrics, "versions": versions, "created_utc": datetime.now(timezone.utc).isoformat(),
    }
    model_path.with_suffix(".metadata.json").write_text(json.dumps(model_metadata, ensure_ascii=False, indent=2), encoding="utf-8")

report = {
    "model_version": "prioria_v6_multimodal_1.0", "classes": CLASSES,
    "train_rows": len(train_idx), "test_rows": len(test_idx),
    "train_patients": len(train_groups), "test_patients": len(test_groups),
    "features": FEATURES, "numeric_features": NUMERIC_FEATURES,
    "class_distribution": features["category"].value_counts().reindex(CLASSES, fill_value=0).to_dict(),
    "metrics": metrics, "majority_vote": vote_metrics, "versions": versions,
    "created_utc": datetime.now(timezone.utc).isoformat(),
}
(MODEL_DIR / "ensemble_test_metrics.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
(MODEL_DIR / "requirements-models.lock").write_text("\\n".join([
    f"scikit-learn=={versions['scikit_learn']}", f"numpy=={versions['numpy']}", f"pandas=={versions['pandas']}",
    f"joblib=={versions['joblib']}", f"xgboost=={versions['xgboost']}", f"lightgbm=={versions['lightgbm']}",
    f"catboost=={versions['catboost']}"]) + "\\n", encoding="utf-8")

ZIP_PATH = Path("/content/PriorIA_modelos_multimodales.zip")
with zipfile.ZipFile(ZIP_PATH, "w", compression=zipfile.ZIP_DEFLATED) as archive:
    for path in sorted(MODEL_DIR.iterdir()):
        archive.write(path, arcname=path.name)
print("ZIP de modelos listo:", ZIP_PATH)
print("Python para Docker:", ".".join(versions["python"].split(".")[:2]))
print("Contenido exportado: 3 PKL, 3 metadatos, lock de dependencias y métricas agregadas.")
print("No contiene filas de pacientes, textos clínicos ni identificadores.")

from google.colab import files
files.download(str(ZIP_PATH))"""),
]
nb = {
    "cells": cells,
    "metadata": {
        "colab": {"name": OUTPUT.name, "provenance": [], "include_colab_link": True},
        "kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
        "language_info": {"name": "python", "version": "3.13"},
    },
    "nbformat": 4,
    "nbformat_minor": 5,
}
OUTPUT.write_text(json.dumps(nb, ensure_ascii=False, indent=1), encoding="utf-8")
print(OUTPUT)
