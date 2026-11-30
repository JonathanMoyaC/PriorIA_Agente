"""Full-flow, paired experiments for PriorIA resource assignment policies.

This module runs the existing ED model with alternate physician-box allocation
rules so that waiting, abandonment, and length of stay are measured in the same
care pathway. Compatibility profiles in this module are synthetic sensitivities.
"""
from __future__ import annotations

import copy
import hashlib
import random
import statistics
from typing import Any

from v2.generate_patients import generate_patients
from v2.simulate_day import simulate_day

COMPATIBILITY_PROFILES = {
    "strict": {},
    # Explicit synthetic hypothesis, not a clinical compatibility rule.
    "expanded_hypothesis": {
        "abdominal_pain": ("internal_medicine", "surgery"),
        "trauma_fall": ("traumatology", "surgery"),
        "wound_bleeding": ("surgery", "traumatology"),
        "gastrointestinal_urinary": ("internal_medicine", "surgery"),
    },
}


def _triangular_duration(rng: random.Random, mode: float,
                         variability: float) -> int:
    low = max(1.0, mode * (1.0 - variability))
    high = max(low, mode * (1.0 + variability))
    return max(1, round(rng.triangular(low, high, mode)))


def _build_cohort(config: dict[str, Any], days: int, warmup: int,
                  demand: float, seed: int, duration_variability: float,
                  reevaluation_factor: float,
                  compatibility_profile: str,
                  treatment_prediction_sensitivity: float = 0.85,
                  treatment_prediction_specificity: float = 0.85) -> list[dict[str, Any]]:
    if compatibility_profile not in COMPATIBILITY_PROFILES:
        raise ValueError("Perfil de compatibilidad desconocido.")
    cohort = []
    for day in range(days + warmup):
        day_config = copy.deepcopy(config)
        day_config["seed"] = seed + day * 104729
        day_config["arrival"]["demand_multiplier"] = demand
        daily = generate_patients(day_config)
        for patient in daily:
            p = dict(patient)
            original_id = p["patient_id"]
            p["patient_id"] = f"D{day + 1:02d}-{original_id}"
            p["arrival_minute"] += day * 1440
            p["_agent_pair_seed"] = seed
            alternatives = COMPATIBILITY_PROFILES[compatibility_profile].get(
                p["deis_cause_group"], (p["required_specialty"],)
            )
            p["compatible_specialties"] = list(dict.fromkeys(
                (p["required_specialty"], *alternatives)
            ))
            patient_rng = random.Random(f"{seed}:{p['patient_id']}:service")
            category = p["triage_category"]
            treatment_probability = float(
                config["care"]["treatment_probability_by_category"][category]
            )
            treatment_stream = random.Random(int.from_bytes(hashlib.blake2b(
                f"{seed}:{p['patient_id']}:treatment_indication".encode("utf-8"),
                digest_size=8,
            ).digest(), "big"))
            p["_agent_true_treatment_indication"] = (
                treatment_stream.random() < treatment_probability
            )
            prediction_stream = random.Random(int.from_bytes(hashlib.blake2b(
                f"{seed}:{p['patient_id']}:treatment_resource_prediction".encode("utf-8"),
                digest_size=8,
            ).digest(), "big"))
            prediction_probability = (
                treatment_prediction_sensitivity
                if p["_agent_true_treatment_indication"]
                else 1.0 - treatment_prediction_specificity
            )
            p["_agent_predicted_treatment_need"] = (
                category != "C1" and prediction_stream.random() < prediction_probability
            )
            p["_agent_treatment_prediction_sensitivity"] = treatment_prediction_sensitivity
            p["_agent_treatment_prediction_specificity"] = treatment_prediction_specificity
            primary_mode = float(config["care"]["consultation_minutes_by_category"][category]["mean"])
            p["_agent_initial_service_duration"] = _triangular_duration(
                patient_rng, primary_mode, duration_variability
            )
            reeval_mode = (float(config["care"]["reevaluation_duration_minutes"]["mean"])
                           * reevaluation_factor)
            attempts = int(config["care"].get("max_treatment_failures_before_hospitalization", 2))
            p["_agent_reevaluation_durations"] = [
                _triangular_duration(patient_rng, reeval_mode, duration_variability)
                for _ in range(max(1, attempts))
            ]
            cohort.append(p)
    return sorted(cohort, key=lambda p: (p["arrival_minute"], p["patient_id"]))


def _percentile(values: list[float], percentile: float) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    index = min(len(ordered) - 1,
                max(0, int(round((len(ordered) - 1) * percentile))))
    return round(float(ordered[index]), 2)


def _summarize(summary: dict[str, Any], trace: list[dict[str, Any]],
               observed_start: int, observed_end: int) -> dict[str, Any]:
    rows = [row for row in trace if row.get("event") == "patient_summary"
            and observed_start <= int(row.get("arrival_minute", -1)) < observed_end]
    waits = [float(row["total_wait_minutes"]) for row in rows]
    doctor_waits = [float(row["first_consult_start"]) - int(row["arrival_minute"])
                    for row in rows if row.get("first_consult_start") is not None]
    los = [float(row["terminal_minute"]) - int(row["arrival_minute"])
           for row in rows if row.get("terminal_minute") is not None]
    completed_los = [float(row["terminal_minute"]) - int(row["arrival_minute"])
                     for row in rows if row.get("terminal_minute") is not None
                     and row.get("status") in {"discharged", "hospitalized"}]
    n = max(1, len(rows))
    abandoned = sum(row.get("status") == "abandoned" for row in rows)
    unresolved = sum(row.get("status") == "unresolved" for row in rows)
    consulted = sum(row.get("first_consult_start") is not None for row in rows)
    category_waits = {}
    for category in ("C1", "C2", "C3", "C4", "C5"):
        values = [float(row["first_consult_start"]) - int(row["arrival_minute"])
                  for row in rows if row.get("triage_category") == category
                  and row.get("first_consult_start") is not None]
        category_waits[category] = round(statistics.mean(values), 2) if values else None
    c1_rows = [row for row in rows if row.get("triage_category") == "C1"]
    c1_waits = [float(row["first_consult_start"]) - int(row["arrival_minute"])
                for row in c1_rows if row.get("first_consult_start") is not None]
    observed_ids = {str(row["patient_id"]) for row in rows}
    category_by_patient = {
        str(row["patient_id"]): row.get("triage_category") for row in rows
    }
    events_by_patient: dict[str, list[dict[str, Any]]] = {}
    for event in trace:
        patient_id = str(event.get("patient_id", ""))
        if patient_id in observed_ids:
            events_by_patient.setdefault(patient_id, []).append(event)
    consult_events = [event for event in trace
                      if event.get("event") == "care_stage_started"
                      and event.get("task") == "consult"
                      and event.get("resource") in {"box", "resuscitation"}
                      and str(event.get("patient_id")) in observed_ids]
    # C1 uses the dedicated emergency dispatch and may be attended by the
    # first available physician regardless of the patient's primary specialty.
    consult_events = [event for event in consult_events
                      if category_by_patient.get(str(event.get("patient_id"))) != "C1"]
    alternate_assignments = sum(
        event.get("specialty") != event.get("required_specialty")
        for event in consult_events
    )
    by_patient: dict[str, dict[str, set[str]]] = {}
    for event in trace:
        if (event.get("event") != "care_stage_started"
                or event.get("resource") not in {"box", "resuscitation"}
                or event.get("task") not in {"consult", "reevaluation"}
                or str(event.get("patient_id")) not in observed_ids):
            continue
        stages = by_patient.setdefault(str(event["patient_id"]), {})
        stages.setdefault(event["task"], set()).add(str(event.get("physician_id")))
    reevaluation_violations = sum(
        bool(stages.get("consult") and stages.get("reevaluation")
             and stages["consult"] != stages["reevaluation"])
        for stages in by_patient.values()
    )
    specialties = sorted({str(event.get("specialty")) for event in consult_events
                          if event.get("specialty") is not None})
    specialty_counts = {
        specialty: sum(event.get("specialty") == specialty for event in consult_events)
        for specialty in specialties
    }
    abandoned_rows = [row for row in rows if row.get("status") == "abandoned"]
    triage_float_assignments = sum(
        event.get("nurse_source") == "triage_float"
        for event in trace
        if str(event.get("patient_id")) in observed_ids
        and event.get("event") in {
            "care_stage_started", "treatment_nurse_procedure_started"
        }
    )
    attention_float_assignments = sum(
        event.get("nurse_source") == "attention_float"
        for event in trace
        if str(event.get("patient_id")) in observed_ids
        and event.get("event") == "triage_started"
    )
    resuscitation_overflow_assignments = sum(
        event.get("resuscitation_overflow") is True
        for event in trace
        if event.get("event") == "care_stage_started"
        and str(event.get("patient_id")) in observed_ids
    )
    prealert_created = [event for event in trace
                        if event.get("event") == "treatment_resource_prealert_created"
                        and str(event.get("patient_id")) in observed_ids]
    prealert_confirmed = [event for event in trace
                          if event.get("event") == "treatment_prealert_confirmed"
                          and str(event.get("patient_id")) in observed_ids]
    prealert_cancelled = [event for event in trace
                          if event.get("event") == "treatment_prealert_cancelled"
                          and str(event.get("patient_id")) in observed_ids]
    prealert_missed = [event for event in trace
                       if event.get("event") == "treatment_prealert_missed"
                       and str(event.get("patient_id")) in observed_ids]
    first_request_by_patient: dict[str, dict[str, Any]] = {}
    for event in trace:
        patient_id = str(event.get("patient_id", ""))
        if (patient_id in observed_ids and event.get("event") == "returned_to_c2"
                and event.get("reason") == "treatment"):
            first_request_by_patient.setdefault(patient_id, event)
    first_nurse_start_by_patient: dict[str, dict[str, Any]] = {}
    for event in trace:
        patient_id = str(event.get("patient_id", ""))
        if (patient_id in observed_ids
                and event.get("event") == "treatment_nurse_procedure_started"
                and int(event.get("treatment_number", 0)) == 1):
            first_nurse_start_by_patient.setdefault(patient_id, event)
    first_treatment_waits = []
    prealerted_treatment_waits = []
    nonprealerted_treatment_waits = []
    for patient_id, request in first_request_by_patient.items():
        start = first_nurse_start_by_patient.get(patient_id)
        if start is None:
            continue
        queue_wait = int(start["minute"]) - int(request["minute"])
        first_treatment_waits.append(queue_wait)
        if request.get("prealert_confirmed"):
            prealerted_treatment_waits.append(queue_wait)
        else:
            nonprealerted_treatment_waits.append(queue_wait)
    prealert_leads = [float(event["lead_minutes"]) for event in prealert_confirmed
                      if event.get("lead_minutes") is not None]
    prealert_precision = (
        round(100 * len(prealert_confirmed)
              / (len(prealert_confirmed) + len(prealert_cancelled)), 2)
        if prealert_confirmed or prealert_cancelled else None
    )
    prealert_recall = (
        round(100 * len(prealert_confirmed)
              / (len(prealert_confirmed) + len(prealert_missed)), 2)
        if prealert_confirmed or prealert_missed else None
    )
    abandoned_before_triage = sum(
        not any(event.get("event") == "triage_completed"
                for event in events_by_patient.get(str(row["patient_id"]), []))
        for row in abandoned_rows
    )
    abandoned_after_triage_before_consult = sum(
        any(event.get("event") == "triage_completed"
            for event in events_by_patient.get(str(row["patient_id"]), []))
        and row.get("first_consult_start") is None
        for row in abandoned_rows
    )
    abandoned_after_consult = sum(
        row.get("first_consult_start") is not None for row in abandoned_rows
    )
    return {
        "patients": len(rows),
        "prioria_users": int(summary.get("prioria_users", 0)),
        "prioria_user_percent": round(
            100 * int(summary.get("prioria_users", 0)) / max(1, len(rows)), 2
        ),
        "mean_total_wait_minutes": round(statistics.mean(waits), 2) if waits else None,
        "p90_total_wait_minutes": _percentile(waits, 0.90),
        "mean_arrival_to_first_consult_minutes": round(statistics.mean(doctor_waits), 2) if doctor_waits else None,
        "mean_arrival_to_triage_minutes": summary.get("mean_arrival_to_triage_minutes"),
        "consulted_percent": round(100 * consulted / n, 2),
        "mean_door_to_consult_by_category": category_waits,
        "mean_door_to_consult_C1_minutes": (
            round(statistics.mean(c1_waits), 2) if c1_waits else None
        ),
        "p90_door_to_consult_C1_minutes": _percentile(c1_waits, 0.90),
        "c1_consulted_percent": round(100 * len(c1_waits) / max(1, len(c1_rows)), 2),
        "c1_unconsulted": len(c1_rows) - len(c1_waits),
        "consults_using_alternate_specialty": alternate_assignments,
        "alternate_specialty_percent_of_consults": round(
            100 * alternate_assignments / max(1, len(consult_events)), 2
        ),
        "same_physician_reevaluation_violations": reevaluation_violations,
        "consult_assignments_by_specialty": specialty_counts,
        "mean_length_of_stay_minutes": round(statistics.mean(los), 2) if los else None,
        "p90_length_of_stay_minutes": _percentile(los, 0.90),
        "mean_completed_length_of_stay_minutes": round(statistics.mean(completed_los), 2) if completed_los else None,
        "abandonment_percent": round(100 * abandoned / n, 2),
        "unresolved_percent": round(100 * unresolved / n, 2),
        "abandoned": abandoned,
        "abandoned_before_triage": abandoned_before_triage,
        "abandoned_after_triage_before_consult": abandoned_after_triage_before_consult,
        "abandoned_after_consult": abandoned_after_consult,
        "unresolved": unresolved,
        "discharged": sum(row.get("status") == "discharged" for row in rows),
        "hospitalized": sum(row.get("status") == "hospitalized" for row in rows),
        "box_utilization_percent": summary.get("box_utilization_percent"),
        "triage_nurse_float_assignments": triage_float_assignments,
        "attention_nurse_float_assignments": attention_float_assignments,
        "resuscitation_overflow_assignments": resuscitation_overflow_assignments,
        "treatment_resource_prealerts": len(prealert_created),
        "treatment_prealerts_confirmed": len(prealert_confirmed),
        "treatment_prealerts_cancelled": len(prealert_cancelled),
        "treatment_prealerts_missed": len(prealert_missed),
        "treatment_prealerts_unresolved": max(
            0, len(prealert_created) - len(prealert_confirmed) - len(prealert_cancelled)
        ),
        "treatment_prealert_precision_percent": prealert_precision,
        "treatment_prealert_recall_percent": prealert_recall,
        "mean_prealert_lead_minutes": round(statistics.mean(prealert_leads), 2)
            if prealert_leads else None,
        "first_treatment_requests": len(first_request_by_patient),
        "mean_first_treatment_queue_wait_minutes": round(
            statistics.mean(first_treatment_waits), 2
        ) if first_treatment_waits else None,
        "mean_first_treatment_queue_wait_prealerted_minutes": round(
            statistics.mean(prealerted_treatment_waits), 2
        ) if prealerted_treatment_waits else None,
        "mean_first_treatment_queue_wait_unprealerted_minutes": round(
            statistics.mean(nonprealerted_treatment_waits), 2
        ) if nonprealerted_treatment_waits else None,
    }


def run_full_agent_experiment(
    config: dict[str, Any], *, days: int, warmup: int, demand: float, seed: int,
    physicians: dict[str, int], compatibility_profile: str = "strict",
    box_nurses: int = 3, consultation_boxes: int | None = None,
    dynamic_box_assignment: bool = False,
    resuscitation_overflow_mode: str = "disabled",
    duration_variability: float = 0.25, reevaluation_factor: float = 0.75,
    forecast_horizon: int = 120,
    beam_width: int = 20, search_depth: int = 5,
    priority_semantics: str = "strict",
    triage_nurse_float: bool = False,
    triage_float_reserve: int = 0,
    treatment_prediction_sensitivity: float = 0.85,
    treatment_prediction_specificity: float = 0.85,
    policies: tuple[str, ...] = ("reactive", "load_balance", "forecast", "beam", "risk_aware", "beam_risk"),
) -> dict[str, Any]:
    """Compare allocation strategies in the complete ED simulation.

    Every policy receives the same generated cohort, triangular physician-service
    durations, and patient-keyed clinical random draws. The compatibility set
    remains fixed throughout each patient episode; reevaluation returns to the
    physician selected for the initial consultation.
    """
    if not 1 <= days <= 7 or not 0 <= warmup <= 3:
        raise ValueError("Días observados o de calentamiento fuera de rango.")
    if duration_variability not in (0.1, 0.25, 0.5):
        raise ValueError("La variabilidad debe ser 10%, 25% o 50%.")
    if forecast_horizon < 1:
        raise ValueError("El horizonte de pronóstico debe ser positivo.")
    if not 0 <= treatment_prediction_sensitivity <= 1:
        raise ValueError("Sensibilidad predictiva debe estar entre 0 y 1.")
    if not 0 <= treatment_prediction_specificity <= 1:
        raise ValueError("Especificidad predictiva debe estar entre 0 y 1.")
    if box_nurses < 1:
        raise ValueError("La dotación de enfermería de atención debe ser al menos 1.")
    box_count = sum(physicians.values()) if consultation_boxes is None else int(consultation_boxes)
    if box_count < 1:
        raise ValueError("Debe existir al menos un box de consulta.")
    if not dynamic_box_assignment and box_count != sum(physicians.values()):
        raise ValueError(
            "La asignación fija exige un box por médico; habilite la asignación dinámica."
        )
    if resuscitation_overflow_mode not in {
            "disabled", "protected_one_bed", "full_idle_bay"}:
        raise ValueError("Modo de desborde de reanimación no admitido.")
    if resuscitation_overflow_mode != "disabled" and not dynamic_box_assignment:
        raise ValueError(
            "El desborde de reanimación requiere asignación dinámica de boxes."
        )
    triage_nurses = int(config.get("resources", {}).get("triage_nurses", 0))
    if not 0 <= triage_float_reserve < triage_nurses:
        raise ValueError("La reserva debe dejar al menos una enfermera de triage disponible.")
    if triage_float_reserve and not triage_nurse_float:
        raise ValueError("La reserva solo aplica cuando se habilita el apoyo flotante.")
    if priority_semantics not in {"strict", "work_conserving"}:
        raise ValueError("priority_semantics debe ser 'strict' o 'work_conserving'.")
    if not 1 <= beam_width <= 100 or not 1 <= search_depth <= 20:
        raise ValueError("B debe estar entre 1 y 100 y H entre 1 y 20.")
    if not policies or any(p not in {
        "reactive", "load_balance", "forecast", "beam", "risk_aware", "beam_risk",
        "beam_batch",
        "physician_wait", "physician_balanced", "physician_abandonment",
        "resource_ordered", "resource_prealert",
    } for p in policies):
        raise ValueError("Política no admitida.")

    cfg = copy.deepcopy(config)
    cfg["daily_patients"] = int(cfg.get("daily_patients", 100))
    cfg["seed"] = seed
    cfg["arrival"]["demand_multiplier"] = demand
    cfg["resources"]["physicians_by_specialty"] = dict(physicians)
    cfg["resources"]["consultation_boxes"] = box_count
    cfg["resources"]["box_nurses"] = box_nurses
    cfg["_dynamic_physician_room_assignment"] = dynamic_box_assignment
    cfg["_resuscitation_overflow_mode"] = resuscitation_overflow_mode
    cfg["_priority_semantics"] = priority_semantics
    cfg["_allow_triage_nurse_float"] = triage_nurse_float
    cfg["_triage_nurse_float_reserve"] = triage_float_reserve
    observed_start = warmup * 1440
    observed_end = (warmup + days) * 1440
    cfg["max_simulation_minutes"] = observed_end + 7 * 1440
    cohort = _build_cohort(cfg, days, warmup, demand, seed,
                           duration_variability, reevaluation_factor,
                           compatibility_profile,
                           treatment_prediction_sensitivity,
                           treatment_prediction_specificity)

    results = []
    for policy in policies:
        run_cfg = copy.deepcopy(cfg)
        run_cfg["_agent_dispatch_policy"] = policy
        run_cfg["_agent_forecast_horizon"] = forecast_horizon
        run_cfg["_agent_beam_width"] = beam_width
        run_cfg["_agent_search_depth"] = search_depth
        summary, trace = simulate_day(
            run_cfg, patient_profiles=copy.deepcopy(cohort),
            observation_window=(observed_start, observed_end),
        )
        metrics = _summarize(summary, trace, observed_start, observed_end)
        metrics.update({"policy": policy, "compute_seconds": summary.get("simulation_seconds")})
        results.append(metrics)

    return {
        "seed": seed,
        "demand_multiplier": demand,
        "simulation_days": days,
        "warmup_days": warmup,
        "physicians_by_specialty": dict(physicians),
        "physicians_total": sum(physicians.values()),
        "consultation_boxes": box_count,
        "box_nurses": box_nurses,
        "dynamic_box_assignment": dynamic_box_assignment,
        "resuscitation_overflow_mode": resuscitation_overflow_mode,
        "compatibility_profile": compatibility_profile,
        "compatibility_note": (
            "Perfil ampliado hipotético, no validado clínicamente."
            if compatibility_profile == "expanded_hypothesis"
            else "Compatibilidad estricta por especialidad primaria."
        ),
        "reevaluation_rule": "mismo médico del box de consulta inicial",
        "duration_distribution": "triangular por categoría, con modo del escenario",
        "duration_variability": duration_variability,
        "reevaluation_duration_factor": reevaluation_factor,
        "forecast_horizon_minutes": forecast_horizon,
        "beam_width": beam_width,
        "search_depth": search_depth,
        "priority_semantics": priority_semantics,
        "triage_nurse_float": triage_nurse_float,
        "triage_float_reserve": triage_float_reserve,
        "treatment_prediction_sensitivity": treatment_prediction_sensitivity,
        "treatment_prediction_specificity": treatment_prediction_specificity,
        "results": results,
    }
