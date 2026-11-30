#!/usr/bin/env python3
"""Train PriorIA's three text-only Spanish triage classifiers from a CSV."""
from __future__ import annotations
import argparse, json, platform, re
from datetime import datetime, timezone
from pathlib import Path
import catboost, joblib, lightgbm, numpy as np, pandas as pd, sklearn, xgboost
from catboost import CatBoostClassifier
from lightgbm import LGBMClassifier
from sklearn.compose import ColumnTransformer
from sklearn.feature_extraction.text import TfidfVectorizer
from sklearn.metrics import accuracy_score, balanced_accuracy_score, classification_report, confusion_matrix, f1_score, recall_score
from sklearn.model_selection import train_test_split
from sklearn.pipeline import Pipeline
from sklearn.utils.class_weight import compute_sample_weight
from xgboost import XGBClassifier

CLASSES = ["C1", "C2", "C3", "C4", "C5"]
CLASS_TO_INT = {label: index for index, label in enumerate(CLASSES)}
SEED = 20261019

def normalize_class(value):
    if pd.isna(value): return None
    text = re.sub(r"\s+", "", str(value).strip().upper()).replace("ESI", "")
    if text.endswith(".0") and text[:-2].isdigit(): text = text[:-2]
    if text.startswith("C"): text = text[1:]
    return f"C{text}" if text in {"1", "2", "3", "4", "5"} else None

def build_pipeline(estimator):
    prep = ColumnTransformer(
        [("text", TfidfVectorizer(lowercase=True, strip_accents="unicode",
          ngram_range=(1, 2), min_df=2, max_features=30000, dtype=np.float32),
          "chief_complaint")], remainder="drop", sparse_threshold=1.0,
        verbose_feature_names_out=False)
    return Pipeline([("preprocess", prep), ("model", estimator)])

def score(y_true, pred):
    recalls = recall_score(y_true, pred, labels=np.arange(5), average=None, zero_division=0)
    return {"accuracy": float(accuracy_score(y_true, pred)),
            "balanced_accuracy": float(balanced_accuracy_score(y_true, pred)),
            "macro_f1": float(f1_score(y_true, pred, labels=np.arange(5), average="macro", zero_division=0)),
            **{f"recall_{CLASSES[i]}": float(recalls[i]) for i in range(5)}}

def main():
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--data", required=True, type=Path)
    ap.add_argument("--target-column", default="niv_cod")
    ap.add_argument("--text-column", default="expanded")
    ap.add_argument("--output", type=Path, default=Path("models"))
    ap.add_argument("--unbalanced", action="store_true", help="Disable balanced sample weights")
    args = ap.parse_args()
    headers = pd.read_csv(args.data, nrows=0).columns.tolist()
    missing = sorted({args.target_column, args.text_column} - set(headers))
    if missing: raise ValueError(f"Faltan columnas {missing}. Disponibles: {headers}")
    source = pd.read_csv(args.data, usecols=[args.target_column, args.text_column],
                         dtype={args.text_column: "string"}, low_memory=False)
    df = pd.DataFrame({"chief_complaint": source[args.text_column].str.replace(r"\s+", " ", regex=True).str.strip(),
                        "category": source[args.target_column].map(normalize_class)})
    df = df.dropna().loc[lambda x: x.chief_complaint.str.len() > 0].copy()
    counts = df.category.value_counts().reindex(CLASSES, fill_value=0)
    if len(df) < 25 or (counts < 5).any():
        raise ValueError(f"Se requieren al menos 5 registros por clase. Distribución: {counts.to_dict()}")
    X = df[["chief_complaint"]]
    y = df.category.map(CLASS_TO_INT).astype("int64")
    X_train, X_test, y_train, y_test = train_test_split(X, y, test_size=.2, random_state=SEED, stratify=y)
    estimators = {
      "xgboost": XGBClassifier(objective="multi:softprob", num_class=5, n_estimators=400, max_depth=6,
          learning_rate=.05, subsample=.9, colsample_bytree=.9, eval_metric="mlogloss", tree_method="hist", random_state=SEED, n_jobs=-1),
      "lightgbm": LGBMClassifier(objective="multiclass", num_class=5, n_estimators=400, num_leaves=31,
          learning_rate=.05, subsample=.9, subsample_freq=1, colsample_bytree=.9, random_state=SEED, n_jobs=-1, verbosity=-1),
      "catboost": CatBoostClassifier(loss_function="MultiClass", iterations=400, depth=6, learning_rate=.05,
          random_seed=SEED, verbose=0, allow_writing_files=False, thread_count=-1),
    }
    weights = None if args.unbalanced else compute_sample_weight("balanced", y_train)
    versions = {"python": platform.python_version(), "scikit_learn": sklearn.__version__, "numpy": np.__version__,
                "pandas": pd.__version__, "joblib": joblib.__version__, "xgboost": xgboost.__version__,
                "lightgbm": lightgbm.__version__, "catboost": catboost.__version__}
    args.output.mkdir(parents=True, exist_ok=True)
    predictions, metrics, pipelines = {}, {}, {}
    for key, estimator in estimators.items():
        pipe = build_pipeline(estimator)
        fit_kwargs = {"model__sample_weight": weights} if weights is not None else {}
        pipe.fit(X_train, y_train, **fit_kwargs)
        pred = np.asarray(pipe.predict(X_test)).reshape(-1).astype(int)
        predictions[key] = pred
        metrics[key] = score(y_test, pred)
        metrics[key]["classification_report"] = classification_report(y_test, pred, labels=np.arange(5), target_names=CLASSES, zero_division=0, output_dict=True)
        metrics[key]["confusion_matrix"] = confusion_matrix(y_test, pred, labels=np.arange(5)).tolist()
        pipelines[key] = pipe
    vote = []
    for row in zip(*(predictions[key] for key in estimators)):
        label, n = max(((int(v), row.count(v)) for v in set(row)), key=lambda pair: pair[1])
        vote.append(label if n >= 2 else None)
    covered = [(p, int(t)) for p, t in zip(vote, y_test.tolist()) if p is not None]
    vote_metrics = {"rows_test": len(vote), "rows_with_majority": len(covered),
      "agreement_coverage": len(covered)/len(vote),
      "accuracy_on_covered": float(np.mean([p == t for p,t in covered])) if covered else None,
      "accuracy_including_abstentions": sum(p is not None and p == int(t) for p,t in zip(vote,y_test.tolist()))/len(vote)}
    (args.output / "requirements-models.lock").write_text("\n".join([
       f"scikit-learn=={versions['scikit_learn']}", f"numpy=={versions['numpy']}", f"pandas=={versions['pandas']}",
       f"joblib=={versions['joblib']}", f"xgboost=={versions['xgboost']}", f"lightgbm=={versions['lightgbm']}",
       f"catboost=={versions['catboost']}"]) + "\n", encoding="utf-8")
    for key, pipe in pipelines.items():
        path = args.output / f"prioria_{key}.pkl"
        joblib.dump(pipe, path, compress=3)
        meta = {"model": key, "model_version": "prioria_v6_texto_es_1.0", "target": "triage_category",
          "classes": CLASSES, "class_to_int": CLASS_TO_INT, "features": ["chief_complaint"],
          "text_representation": "Spanish TF-IDF unigrams and bigrams; vectorizer included in pipeline",
          "source_columns": {"target": args.target_column, "chief_complaint": args.text_column},
          "train_rows": len(X_train), "test_rows": len(X_test), "test_metrics": {k:v for k,v in metrics[key].items() if k not in {"classification_report","confusion_matrix"}},
          "versions": versions, "created_utc": datetime.now(timezone.utc).isoformat()}
        path.with_suffix(".metadata.json").write_text(json.dumps(meta, ensure_ascii=False, indent=2), encoding="utf-8")
    report = {"model_version":"prioria_v6_texto_es_1.0", "classes":CLASSES,
      "train_rows":len(X_train), "test_rows":len(X_test), "class_distribution":counts.to_dict(),
      "metrics":metrics, "majority_vote":vote_metrics, "versions":versions,
      "created_utc":datetime.now(timezone.utc).isoformat()}
    (args.output / "ensemble_test_metrics.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({"output":str(args.output), "test_metrics":{k:v for k,v in metrics.items()},
                      "majority_vote":vote_metrics}, ensure_ascii=False, indent=2))
if __name__ == "__main__": main()
