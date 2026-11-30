"""Paired full-flow comparison and V6 interactive patient insertion."""
from __future__ import annotations

import copy
import random
import time
from typing import Any

from v2.simulate_day import simulate_day
from prioria.full_agent_experiment import (
    _build_cohort, _summarize, _triangular_duration,
)
from prioria.simulation import dashboard_data
from prioria.visualization import build_period_frames

MINUTES_PER_DAY = 1440


def run_full_flow_comparison(
    config: dict[str, Any], *, days: int, warmup: int, demand: float, seed: int,
    physicians: dict[str, int], box_nurses: int, prioria_adoption_rate: float,
    beam_width: int, search_depth: int, duration_variability: float,
    reevaluation_factor: float, layout: dict[str, Any],
    triage_to_attention_threshold_percent: int = 65,
    interactive_patients: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Compare fixed staffing with agent-directed nurse sharing on one cohort.

    The traditional arm forces every patient through human admission/triage.
    The PriorIA arms share the same patient-level route choices. The fourth arm
    adds temporary triage-to-attention nurse sharing to the beam agent.
    """
    if not 1 <= days <= 7 or not 0 <= warmup <= 3:
        raise ValueError("Días observados o de calentamiento fuera de rango.")
    if not 1 <= beam_width <= 100 or not 1 <= search_depth <= 20:
        raise ValueError("B debe estar entre 1 y 100 y H entre 1 y 20.")
    if duration_variability not in (0.1, 0.25, 0.5):
        raise ValueError("La variabilidad debe ser 10%, 25% o 50%.")
    if not 0 <= prioria_adoption_rate <= 1:
        raise ValueError("La adopción PriorIA debe estar entre 0 y 1.")
    if sum(physicians.values()) < 1 or sum(physicians.values()) > 8:
        raise ValueError("La suma de médicos debe estar entre 1 y 8.")
    if sum(physicians.values()) != int(config["resources"]["consultation_boxes"]):
        raise ValueError("La asignación fija requiere un box por médico.")
    if not 50 <= int(triage_to_attention_threshold_percent) <= 90:
        raise ValueError("El umbral de reasignación debe estar entre 50% y 90%.")

    cfg = copy.deepcopy(config)
    cfg["daily_patients"] = 100
    cfg["seed"] = seed
    cfg["arrival"]["demand_multiplier"] = demand
    cfg["arrival"]["prioria_adoption_rate"] = prioria_adoption_rate
    cfg["resources"]["physicians_by_specialty"] = dict(physicians)
    cfg["resources"]["consultation_boxes"] = sum(physicians.values())
    cfg["resources"]["box_nurses"] = box_nurses
    cfg["_dynamic_physician_room_assignment"] = False
    cfg["_priority_semantics"] = "strict"
    cfg["_triage_to_attention_threshold_percent"] = int(
        triage_to_attention_threshold_percent
    )
    observed_start = warmup * MINUTES_PER_DAY
    observed_end = (warmup + days) * MINUTES_PER_DAY
    cfg["max_simulation_minutes"] = observed_end + 7 * MINUTES_PER_DAY

    cohort = _build_cohort(
        cfg, days, warmup, demand, seed, duration_variability,
        reevaluation_factor, "strict",
    )
    interactive_patients = interactive_patients or []
    for interactive_patient in interactive_patients:
        patient = copy.deepcopy(interactive_patient)
        arrival_minute = int(patient["arrival_minute"])
        if not observed_start <= arrival_minute < observed_end:
            raise ValueError("El paciente interactivo debe llegar dentro del período observado.")
        if patient.get("triage_category") not in {"C1", "C2", "C3", "C4", "C5"}:
            raise ValueError("La categoría validada debe estar entre C1 y C5.")
        specialty = str(patient.get("required_specialty", "internal_medicine"))
        if specialty not in physicians or physicians[specialty] < 1:
            specialty = next((name for name, count in physicians.items() if count > 0), None)
        if specialty is None:
            raise ValueError("No hay médicos disponibles para la especialidad del episodio.")
        category = str(patient["triage_category"])
        category_rng = random.Random(f"{seed}:{patient['patient_id']}:interactive")
        patient.update({
            "age_group": (
                "adult_young" if int(patient["age"]) < 40 else
                "adult_middle" if int(patient["age"]) < 65 else "adult_older"
            ),
            "arrival_hour": (arrival_minute % MINUTES_PER_DAY) // 60,
            "deis_cause_group": "interactive_unspecified",
            "probable_diagnosis_group": "interactive_unspecified",
            "required_specialty": specialty,
            "compatible_specialties": [specialty],
            # The free-text reason is used only for transient inference. It is
            # intentionally excluded from the simulator trace and downloads.
            "chief_complaint": "Motivo ingresado en PriorIA (texto privado)",
            "prioria_adoption_probability": 1.0 if patient.get("uses_prioria") else 0.0,
            "abandonment_threshold": category_rng.uniform(
                *map(float, cfg["abandonment"]["threshold_range"])
            ),
            "_agent_pair_seed": seed,
            "_agent_true_treatment_indication": (
                category_rng.random()
                < float(cfg["care"]["treatment_probability_by_category"][category])
            ),
            "_agent_predicted_treatment_need": False,
            "_agent_initial_service_duration": _triangular_duration(
                category_rng,
                float(cfg["care"]["consultation_minutes_by_category"][category]["mean"]),
                duration_variability,
            ),
            "_agent_reevaluation_durations": [
                _triangular_duration(
                    category_rng,
                    float(cfg["care"]["reevaluation_duration_minutes"]["mean"])
                    * reevaluation_factor,
                    duration_variability,
                )
                for _ in range(max(1, int(cfg["care"].get(
                    "max_treatment_failures_before_hospitalization", 2
                ))))
            ],
        })
        cohort.append(patient)
        cohort.sort(key=lambda p: (int(p["arrival_minute"]), str(p["patient_id"])))
    traditional_cohort = copy.deepcopy(cohort)
    for patient in traditional_cohort:
        patient["uses_prioria"] = False
        patient["prioria_adoption_probability"] = 0.0

    arms = [
        ("traditional", "Sin PriorIA · flujo tradicional", "reactive", traditional_cohort, False, False),
        ("prioria_reactive", "Con PriorIA · despacho reactivo", "reactive", cohort, False, False),
        ("prioria_beam", "Con PriorIA · búsqueda en haz", "beam_batch", cohort, True, False),
        ("prioria_beam_flexible", "PriorIA · haz + enfermería flexible", "beam_batch", cohort, True, True),
    ]
    result_rows: list[dict[str, Any]] = []
    animations: dict[str, dict[str, Any]] = {}

    for arm_id, label, policy, arm_cohort, capture_tree, flexible_nursing in arms:
        run_cfg = copy.deepcopy(cfg)
        run_cfg["_agent_dispatch_policy"] = policy
        run_cfg["_allow_triage_nurse_float"] = flexible_nursing
        run_cfg["_triage_nurse_float_reserve"] = (
            min(1, int(run_cfg["resources"]["triage_nurses"]))
            if flexible_nursing else 0
        )
        run_cfg["_agent_beam_width"] = beam_width
        run_cfg["_agent_search_depth"] = search_depth
        run_cfg["_capture_agent_search_tree"] = capture_tree
        # dispatch_care runs at most once per simulated minute. Capture at least
        # every feasible search in the measured window so late decisions remain visible.
        run_cfg["_agent_search_tree_limit"] = days * MINUTES_PER_DAY
        started = time.perf_counter()
        summary, trace = simulate_day(
            run_cfg,
            patient_profiles=copy.deepcopy(arm_cohort),
            observation_window=(observed_start, observed_end),
        )
        compute_seconds = round(time.perf_counter() - started, 4)
        summary.update({
            "simulation_days": days,
            "warmup_days": warmup,
            "observation_start_minute": observed_start,
            "observation_end_minute": observed_end,
            "warmup_patients": sum(p["arrival_minute"] < observed_start for p in arm_cohort),
            "patients_per_day_reference": 100,
            "simulation_seconds": compute_seconds,
        })
        metrics = _summarize(summary, trace, observed_start, observed_end)
        metrics.update({"policy": arm_id, "label": label, "compute_seconds": compute_seconds})
        result_rows.append(metrics)

        if arm_id in {"traditional", "prioria_beam", "prioria_beam_flexible"}:
            frames = build_period_frames(
                layout, trace, run_cfg, observed_start, observed_end,
            )
            charts = dashboard_data(trace, summary, run_cfg)
            animations[arm_id] = {
                "frames": frames,
                "summary": summary,
                "charts": charts,
                "trace": trace,
                "duration_seconds": days * MINUTES_PER_DAY * 60,
            }
    return {
        "seed": seed,
        "demand_multiplier": demand,
        "simulation_days": days,
        "warmup_days": warmup,
        "prioria_adoption_rate": prioria_adoption_rate,
        "physicians_by_specialty": dict(physicians),
        "box_nurses": box_nurses,
        "triage_nurses": int(config["resources"]["triage_nurses"]),
        "triage_to_attention_threshold_percent": int(
            triage_to_attention_threshold_percent
        ),
        "triage_to_attention_window_minutes": 15,
        "triage_to_attention_release_hysteresis_percent": 15,
        "protected_triage_nurses": 1,
        "compatibility_profile": "strict",
        "priority_order": ["C1", "C2", "C3", "reevaluación", "C4", "C5"],
        "beam_width": beam_width,
        "search_depth": search_depth,
        "reevaluation_rule": "La reevaluación conserva médico y box de la consulta inicial.",
        "comparison_design": "Misma cohorte, llegadas, perfiles y sorteos paciente-específicos.",
        "interactive_patient_ids": [p["patient_id"] for p in interactive_patients],
        "results": result_rows,
        "animations": animations,
    }
