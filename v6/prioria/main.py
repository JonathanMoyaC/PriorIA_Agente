"""PriorIA V6 API: paired simulation, beam agent and interactive cabin."""
from __future__ import annotations

import json
import random
import secrets
import sys
import time
import uuid
from pathlib import Path
from typing import Any, Literal

from fastapi import FastAPI, HTTPException
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field, field_validator, model_validator

ROOT = Path(__file__).resolve().parents[1]
WEB = Path(__file__).resolve().parent / "web"
ASSETS = Path(__file__).resolve().parent / "assets"
sys.path.insert(0, str(ROOT))

from prioria.simulation import BASE_PATIENTS_PER_DAY, dashboard_data, simulate_period  # noqa: E402
from prioria.visualization import build_period_frames  # noqa: E402
from prioria.full_flow import run_full_flow_comparison  # noqa: E402
from prioria.model_service import model_status, predict_all  # noqa: E402

app = FastAPI(title="PriorIA V6 Simulator", version="6.0.1")
app.add_middleware(GZipMiddleware, minimum_size=1000)
BASE_CONFIG: dict[str, Any] = json.loads(
    (ROOT / "v2" / "configs" / "smoke_test.json").read_text(encoding="utf-8"))
LAYOUT: dict[str, Any] = json.loads(
    (ROOT / "v2" / "configs" / "layout_coordinates.json").read_text(encoding="utf-8"))
INTERACTION_LIMIT_SECONDS = 5 * 60
INTERACTIONS: dict[str, dict[str, float]] = {}


class RunRequest(BaseModel):
    seed: int = Field(default=20261124, ge=0, le=2_000_000_000)
    simulation_days: int = Field(default=1, ge=1, le=7)
    warmup_days: int = Field(default=1, ge=0, le=3)
    demand_multiplier: float = Field(default=1.0, ge=0.5, le=2.0)
    prioria_adoption_rate: float = Field(default=0.6, ge=0.0, le=1.0)
    admission_desks: int = Field(default=2, ge=1, le=3)
    prioria_cabins: int = Field(default=5, ge=1, le=5)
    triage_stations: int = Field(default=2, ge=1, le=2)
    triage_nurses: int = Field(default=3, ge=1, le=3)
    attention_nurses: int = Field(default=3, ge=1)
    triage_to_attention_threshold_percent: int = Field(default=65, ge=50, le=90)
    internists: int = Field(default=3, ge=0, le=8)
    traumatologists: int = Field(default=3, ge=0, le=8)
    surgeons: int = Field(default=2, ge=0, le=8)
    general_chairs: int = Field(default=72, ge=0, le=72)
    c2_chairs: int = Field(default=30, ge=0, le=30)
    resuscitation_beds: int = Field(default=2, ge=1, le=2)
    beam_width: int = Field(default=20, ge=1, le=100)
    search_depth: int = Field(default=5, ge=1, le=20)
    duration_variability: float = Field(default=0.25)
    reevaluation_duration_factor: float = Field(default=0.75, ge=0.5, le=1.0)

    @model_validator(mode="after")
    def validate_staffing(self) -> "RunRequest":
        physicians = self.internists + self.traumatologists + self.surgeons
        if not 1 <= physicians <= 8:
            raise ValueError("La suma de médicos debe estar entre 1 y 8.")
        if self.duration_variability not in (0.1, 0.25, 0.5):
            raise ValueError("La variabilidad debe ser 10%, 25% o 50%.")
        return self


class PriorIAIntake(BaseModel):
    sex: Literal["F", "M", "O"]
    age: int = Field(ge=18, le=120)
    arrival_mode: Literal["own_means", "ambulance", "police", "other"]
    temperature_c: float = Field(ge=32, le=43)
    systolic_bp: int = Field(ge=50, le=250)
    diastolic_bp: int = Field(ge=20, le=150)
    heart_rate: int = Field(ge=35, le=220)
    respiratory_rate: int = Field(ge=6, le=60)
    spo2_pct: int = Field(ge=50, le=100)
    glasgow: int = Field(ge=3, le=15)
    eva: int = Field(ge=0, le=10)
    hgt: int | None = Field(default=None, ge=20, le=1000)
    chief_complaint: str = Field(min_length=3, max_length=500)


class PriorIAPredictRequest(PriorIAIntake):
    interaction_id: str = Field(min_length=16, max_length=64)

    @field_validator("chief_complaint")
    @classmethod
    def normalize_complaint(cls, value: str) -> str:
        value = value.strip()
        if len(value) < 3:
            raise ValueError("El motivo de consulta debe tener al menos 3 caracteres útiles.")
        return value


class PriorIAPatientRecord(BaseModel):
    patient_id: str = Field(pattern=r"^V6-[A-F0-9]{10}$")
    arrival_minute: int = Field(ge=0)
    sex: Literal["F", "M", "O"]
    age: int = Field(ge=18, le=120)
    arrival_mode: Literal["own_means", "ambulance", "police", "other"]
    triage_category: Literal["C1", "C2", "C3", "C4", "C5"]
    uses_prioria: bool
    temperature_c: float = Field(ge=32, le=43)
    systolic_bp: int = Field(ge=50, le=250)
    diastolic_bp: int = Field(ge=20, le=150)
    heart_rate: int = Field(ge=35, le=220)
    respiratory_rate: int = Field(ge=6, le=60)
    spo2_pct: int = Field(ge=50, le=100)
    glasgow: int = Field(ge=3, le=15)
    eva: int = Field(ge=0, le=10)
    hgt: int | None = Field(default=None, ge=20, le=1000)


class PriorIAEnrollRequest(BaseModel):
    interaction_id: str = Field(min_length=16, max_length=64)
    run: RunRequest
    simulation_minute: int = Field(ge=0)
    validated_category: Literal["C1", "C2", "C3", "C4", "C5"]
    previous_patients: list[PriorIAPatientRecord] = Field(default_factory=list, max_length=50)
    sex: Literal["F", "M", "O"]
    age: int = Field(ge=18, le=120)
    arrival_mode: Literal["own_means", "ambulance", "police", "other"]
    temperature_c: float = Field(ge=32, le=43)
    systolic_bp: int = Field(ge=50, le=250)
    diastolic_bp: int = Field(ge=20, le=150)
    heart_rate: int = Field(ge=35, le=220)
    respiratory_rate: int = Field(ge=6, le=60)
    spo2_pct: int = Field(ge=50, le=100)
    glasgow: int = Field(ge=3, le=15)
    eva: int = Field(ge=0, le=10)
    hgt: int | None = Field(default=None, ge=20, le=1000)


@app.get("/")
def index() -> FileResponse:
    return FileResponse(WEB / "index.html", headers={"Cache-Control": "no-store"})


@app.get("/assets/floorplan.jpg")
def floorplan() -> FileResponse:
    return FileResponse(ASSETS / "Plano_Unidad_Urgencias.jpg", media_type="image/jpeg")


@app.get("/api/health")
def health() -> dict[str, str]:
    return {"status": "ok", "version": "6.0.1"}


@app.get("/api/prioria/models")
def prioria_models() -> dict[str, Any]:
    """Report whether the three optional, compatible triage models are installed."""
    return model_status()


@app.post("/api/prioria/session")
def start_prioria_interaction() -> dict[str, Any]:
    """Start a server-timed five-minute interaction and synthesize editable vitals."""
    now = time.monotonic()
    expired_ids = [key for key, session in INTERACTIONS.items()
                   if now - session["deadline"] > 300]
    for key in expired_ids:
        INTERACTIONS.pop(key, None)
    interaction_id = secrets.token_urlsafe(24)
    started = now
    deadline = started + INTERACTION_LIMIT_SECONDS
    INTERACTIONS[interaction_id] = {"started": started, "deadline": deadline}
    rng = random.Random(secrets.randbits(64))
    vitals = {
        "temperature_c": round(rng.uniform(36.2, 37.4), 1),
        "systolic_bp": rng.randint(100, 139),
        "diastolic_bp": rng.randint(60, 89),
        "heart_rate": rng.randint(60, 100),
        "respiratory_rate": rng.randint(12, 20),
        "spo2_pct": rng.randint(95, 100),
        "glasgow": rng.choices([15, 14, 13, 12], weights=[92, 4, 2, 2])[0],
        "eva": rng.randint(0, 8),
        "hgt": rng.randint(75, 180) if rng.random() < 0.05 else None,
    }
    return {
        "interaction_id": interaction_id,
        "limit_seconds": INTERACTION_LIMIT_SECONDS,
        "deadline_epoch_ms": int((time.time() + INTERACTION_LIMIT_SECONDS) * 1000),
        "vitals": vitals,
        "models": model_status(),
    }


@app.post("/api/prioria/predict")
def prioria_predict(request: PriorIAPredictRequest) -> dict[str, Any]:
    """Run the compatible ensemble without retaining the free-text complaint."""
    interaction = INTERACTIONS.get(request.interaction_id)
    if interaction is None:
        raise HTTPException(status_code=404, detail="Interacción no disponible o reiniciada.")
    remaining = max(0, int(interaction["deadline"] - time.monotonic()))
    if remaining <= 0:
        return {"status": "expired", "predictions": [], "vote": None,
                "message": "Se agotaron los cinco minutos: corresponde triage humano.",
                "remaining_seconds": 0}
    output = predict_all(request.model_dump(exclude={"interaction_id"}))
    remaining = max(0, int(interaction["deadline"] - time.monotonic()))
    if remaining <= 0:
        return {"status": "expired", "predictions": [], "vote": None,
                "message": "Se agotaron los cinco minutos durante la evaluación; corresponde triage humano.",
                "remaining_seconds": 0}
    output["remaining_seconds"] = remaining
    return output


@app.post("/api/prioria/enroll")
def prioria_enroll(request: PriorIAEnrollRequest) -> dict[str, Any]:
    """Insert the human-validated intake into all paired counterfactual arms."""
    interaction = INTERACTIONS.get(request.interaction_id)
    if interaction is None:
        raise HTTPException(status_code=404, detail="La interacción expiró o no está disponible.")
    expired = time.monotonic() >= interaction["deadline"]
    observation_start = request.run.warmup_days * 1440
    observation_end = (request.run.warmup_days + request.run.simulation_days) * 1440
    if not observation_start <= request.simulation_minute < observation_end:
        raise HTTPException(status_code=422,
                            detail="El reloj debe estar dentro de la ventana observada.")

    patient_id = f"V6-{uuid.uuid4().hex[:10].upper()}"
    intake_profile = {
        "patient_id": patient_id,
        "arrival_minute": request.simulation_minute,
        "age": request.age,
        "sex": request.sex,
        "arrival_mode": request.arrival_mode,
        "triage_category": request.validated_category,
        "required_specialty": "internal_medicine",
        "uses_prioria": not expired,
        "temperature_c": request.temperature_c,
        "systolic_bp": request.systolic_bp,
        "diastolic_bp": request.diastolic_bp,
        "heart_rate": request.heart_rate,
        "respiratory_rate": request.respiratory_rate,
        "spo2_pct": request.spo2_pct,
        "glasgow": request.glasgow,
        "eva": request.eva,
        "hgt": request.hgt,
    }
    config = _configured(request.run)
    physicians = {
        "internal_medicine": request.run.internists,
        "traumatology": request.run.traumatologists,
        "surgery": request.run.surgeons,
    }
    interactive_patients = [record.model_dump() for record in request.previous_patients]
    interactive_patients.append(intake_profile)
    try:
        result = run_full_flow_comparison(
            config, days=request.run.simulation_days, warmup=request.run.warmup_days,
            demand=request.run.demand_multiplier, seed=request.run.seed,
            physicians=physicians, box_nurses=request.run.attention_nurses,
            prioria_adoption_rate=request.run.prioria_adoption_rate,
            beam_width=request.run.beam_width, search_depth=request.run.search_depth,
            duration_variability=request.run.duration_variability,
            reevaluation_factor=request.run.reevaluation_duration_factor,
            layout=LAYOUT,
            triage_to_attention_threshold_percent=(
                request.run.triage_to_attention_threshold_percent
            ),
            interactive_patients=interactive_patients,
        )
    except (ValueError, KeyError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    finally:
        INTERACTIONS.pop(request.interaction_id, None)

    beam_trace = result["animations"]["prioria_beam_flexible"]["trace"]
    patient_rows = {row["patient_id"]: row for row in beam_trace
                    if row.get("event") == "patient_summary"}
    result["interactive_episodes"] = []
    for profile in interactive_patients:
        row = patient_rows.get(profile["patient_id"])
        first_consult = row.get("first_consult_start") if row else None
        wait_minutes = (
            max(0, int(first_consult) - int(profile["arrival_minute"]))
            if first_consult is not None else None
        )
        result["interactive_episodes"].append({
            "patient_id": profile["patient_id"],
            "validated_category": profile["triage_category"],
            "arrival_minute": profile["arrival_minute"],
            "used_prioria": bool(profile["uses_prioria"]),
            "route": (
                "resuscitation_direct" if profile["triage_category"] == "C1" else
                "prioria" if profile["uses_prioria"] else "human_triage_after_timeout"
            ),
            "wait_to_first_consult_minutes": wait_minutes,
            "wait_status": "projected_from_simulation_trace" if wait_minutes is not None else "not_consulted_within_horizon",
        })
    result["interactive_episode"] = next(
        episode for episode in result["interactive_episodes"]
        if episode["patient_id"] == patient_id
    )
    return result


def _configured(request: RunRequest) -> dict[str, Any]:
    config = json.loads(json.dumps(BASE_CONFIG))
    config["seed"] = request.seed
    config["daily_patients"] = BASE_PATIENTS_PER_DAY
    config["arrival"]["demand_multiplier"] = request.demand_multiplier
    config["arrival"]["prioria_adoption_rate"] = request.prioria_adoption_rate
    config["resources"].update({
        "admission_desks": request.admission_desks,
        "prioria_cabins": request.prioria_cabins,
        "triage_stations": request.triage_stations,
        "triage_nurses": request.triage_nurses,
        "box_nurses": request.attention_nurses,
        "consultation_boxes": request.internists + request.traumatologists + request.surgeons,
        "physicians_by_specialty": {
            "internal_medicine": request.internists,
            "traumatology": request.traumatologists,
            "surgery": request.surgeons,
        },
        "general_waiting_chairs": request.general_chairs,
        "c2_waiting_chairs": request.c2_chairs,
        "resuscitation_beds": request.resuscitation_beds,
    })
    return config


@app.post("/api/simulate")
def run_simulation(request: RunRequest) -> dict[str, Any]:
    """Keep the single-run simulator route available for basic use."""
    config = _configured(request)
    try:
        summary, trace = simulate_period(config, request.simulation_days, request.warmup_days)
        frames = build_period_frames(
            LAYOUT, trace, config,
            int(summary["observation_start_minute"]),
            int(summary["observation_end_minute"]),
        )
    except (ValueError, KeyError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return {"summary": summary, "charts": dashboard_data(trace, summary, config),
            "trace": trace, "frames": frames,
            "layout": LAYOUT, "patients_per_day": BASE_PATIENTS_PER_DAY}


@app.post("/api/agent-comparison")
def run_agent_comparison(request: RunRequest) -> dict[str, Any]:
    config = _configured(request)
    physicians = {
        "internal_medicine": request.internists,
        "traumatology": request.traumatologists,
        "surgery": request.surgeons,
    }
    try:
        return run_full_flow_comparison(
            config, days=request.simulation_days, warmup=request.warmup_days,
            demand=request.demand_multiplier, seed=request.seed,
            physicians=physicians, box_nurses=request.attention_nurses,
            prioria_adoption_rate=request.prioria_adoption_rate,
            beam_width=request.beam_width, search_depth=request.search_depth,
            duration_variability=request.duration_variability,
            reevaluation_factor=request.reevaluation_duration_factor,
            layout=LAYOUT,
            triage_to_attention_threshold_percent=(
                request.triage_to_attention_threshold_percent
            ),
        )
    except (ValueError, KeyError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
