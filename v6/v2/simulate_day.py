#!/usr/bin/env python3
"""Minute-step synthetic patient-flow simulation for PriorIA V2."""
from __future__ import annotations

import argparse
import csv
import hashlib
import json
import random
from pathlib import Path
from typing import Any

try:
    from .generate_patients import abandonment_risk, gaussian_hour_weights, generate_patients
    from .spatial_movement import SpatialMovementModel, route_trial_cases
    from .waiting_room import WaitingAreas, WaitingPatient
except ImportError:  # Running as: python v2/simulate_day.py
    from generate_patients import abandonment_risk, gaussian_hour_weights, generate_patients
    from spatial_movement import SpatialMovementModel, route_trial_cases
    from waiting_room import WaitingAreas, WaitingPatient


TERMINAL = {"discharged", "hospitalized", "abandoned", "unresolved"}
PHYSICIAN_FIRST_WAIT_WEIGHTS = {
    # Fraction of the within-priority score assigned to accumulated waiting;
    # the remainder is the modeled abandonment probability.
    "physician_wait": 0.75,
    "physician_balanced": 0.50,
    "physician_abandonment": 0.25,
}


def care_priority_key(category: str, task: str, entered: int,
                      sequence: int, patient_id: str) -> tuple[int, int, int, str]:
    """Rank care as C1, C2, C3, reevaluation, C4, then C5."""
    acuity = int(category[1])
    if task == "reevaluation":
        priority = 4
    elif acuity <= 3:
        priority = acuity
    else:
        priority = acuity + 1
    return priority, int(entered), int(sequence), patient_id


def _duration(rng: random.Random, spec: dict[str, float], minimum: int = 1) -> int:
    return max(minimum, round(rng.gauss(float(spec["mean"]), float(spec["sd"]))))


def simulate_day(config: dict[str, Any], *, patient_profiles: list[dict[str, Any]] | None = None,
                 observation_window: tuple[int, int] | None = None
                 ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Simulate one synthetic patient cohort through admission to disposition."""
    profiles = patient_profiles if patient_profiles is not None else generate_patients(config)
    observed_start, observed_end = observation_window or (0, 10**12)
    observed_profiles = [p for p in profiles
                         if observed_start <= int(p["arrival_minute"]) < observed_end]
    observed_ids = {p["patient_id"] for p in observed_profiles}
    rng = random.Random(int(config["seed"]) + 1)
    resources = config["resources"]
    care = config["care"]
    triage = config["triage"]
    admission = config["admission"]
    max_time = int(config.get("max_simulation_minutes", 10080))
    layout_path = Path(__file__).parent / "configs" / "layout_coordinates.json"
    movement_model = SpatialMovementModel.from_file(layout_path)
    route_estimates = [
        {"route": case["route"], **movement_model.estimate(case["coordinates"])}
        for case in route_trial_cases()
    ]

    areas = WaitingAreas(
        general_chairs=int(resources["general_waiting_chairs"]),
        c2_chairs=int(resources["c2_waiting_chairs"]),
        rng=random.Random(int(config["seed"]) + 991),
    )
    physicians: list[dict[str, Any]] = []
    physician_id_by_box: dict[str, dict[str, Any]] = {}
    dynamic_box_assignment = bool(
        config.get("_dynamic_physician_room_assignment", False)
    )
    for specialty, count in resources["physicians_by_specialty"].items():
        for _ in range(int(count)):
            box_number = len(physicians) + 1
            physician = {
                "physician_id": f"MED-{box_number:02d}",
                "specialty": specialty,
                "box_id": None if dynamic_box_assignment else f"BOX-{box_number:02d}",
                "available": True,
            }
            physicians.append(physician)
            physician_id_by_box[physician["physician_id"]] = physician
    configured_boxes = int(resources["consultation_boxes"])
    if not dynamic_box_assignment and len(physicians) != configured_boxes:
        raise ValueError(
            "Cada médico activo debe tener un box exclusivo: la suma de "
            "physicians_by_specialty debe coincidir con consultation_boxes."
        )
    admission_free = int(resources["admission_desks"])
    consultation_box_ids = [f"BOX-{index:02d}"
                            for index in range(1, configured_boxes + 1)]
    consultation_boxes_available = set(consultation_box_ids)
    boxes_free = len(consultation_boxes_available)
    box_nurses_free = int(resources.get("box_nurses", boxes_free))
    resuscitation_bed_ids = [
        f"REAN-{index:02d}"
        for index in range(1, int(resources["resuscitation_beds"]) + 1)
    ]
    resuscitation_beds_available = set(resuscitation_bed_ids)
    resuscitation_free = len(resuscitation_beds_available)
    resuscitation_overflow_mode = str(
        config.get("_resuscitation_overflow_mode", "disabled")
    )
    if resuscitation_overflow_mode not in {
            "disabled", "protected_one_bed", "full_idle_bay"}:
        raise ValueError("Modo de desborde de reanimación no admitido.")
    if resuscitation_overflow_mode != "disabled" and not dynamic_box_assignment:
        raise ValueError(
            "El uso de reanimación como desborde requiere asignación dinámica de boxes."
        )

    patients = {p["patient_id"]: {
        **p, "status": "not_arrived", "total_wait_minutes": 0,
        "admission_completed_at": None, "triage_completed_at": None,
        "first_consult_start": None, "terminal_minute": None,
        "stages_completed": 0, "last_room": None,
        "treatment_failures": 0, "treatments_received": 0,
    } for p in profiles}

    def patient_rng(patient_id: str, stream: str) -> random.Random:
        """Stable per-patient random stream for paired policy experiments."""
        pair_seed = patients[patient_id].get("_agent_pair_seed")
        if pair_seed is None:
            return rng
        material = f"{pair_seed}:{patient_id}:{stream}".encode("utf-8")
        seed_value = int.from_bytes(hashlib.blake2b(material, digest_size=8).digest(), "big")
        return random.Random(seed_value)
    arrivals: dict[int, list[str]] = {}
    for p in profiles:
        arrivals.setdefault(int(p["arrival_minute"]), []).append(p["patient_id"])

    admission_queue: list[str] = []
    admission_active: list[dict[str, Any]] = []
    triage_queues: dict[str, list[str]] = {"prioria": [], "human": []}
    pretriage_waiting: dict[str, dict[str, Any]] = {}
    triage_active: list[dict[str, Any]] = []
    waiting: dict[str, dict[str, Any]] = {}
    c1_resuscitation_queue: dict[str, dict[str, Any]] = {}
    care_active: list[dict[str, Any]] = []
    hospitalization_active: list[dict[str, Any]] = []
    trace: list[dict[str, Any]] = []
    capture_agent_search_tree = bool(config.get("_capture_agent_search_tree", False))
    agent_search_tree_limit = max(0, int(config.get("_agent_search_tree_limit", 100)))
    agent_search_sequence = 0
    agent_search_captured_count = 0
    triage_busy_nurses = prioria_busy = human_triage_busy = 0
    triage_attention_float_busy = 0
    triage_float_enabled = False
    attention_nurse_busy_history: list[int] = []
    attention_nurse_utilization_percent = 0.0
    prioria_cabins_in_use: dict[str, str] = {}
    prioria_next_cabin = 0
    max_general_chairs = max_c2_chairs = 0
    max_general_population = max_c2_population = 0
    max_standing_general = max_standing_c2 = 0
    standing_patient_minutes = 0
    chair_occupied_minutes_general = 0
    chair_occupied_minutes_c2 = 0
    occupancy_snapshots: dict[int, tuple[int, int, int, int]] = {}

    def log(minute: int, event: str, patient_id: str | None = None,
            **fields: Any) -> None:
        row = {"minute": minute, "event": event}
        if patient_id is not None:
            row["patient_id"] = patient_id
        row.update(fields)
        trace.append(row)

    def reserve_resuscitation_bed() -> str | None:
        nonlocal resuscitation_free
        if not resuscitation_beds_available:
            return None
        bed_id = min(resuscitation_beds_available)
        resuscitation_beds_available.remove(bed_id)
        resuscitation_free = len(resuscitation_beds_available)
        return bed_id

    def release_resuscitation_bed(bed_id: str | None) -> None:
        nonlocal resuscitation_free
        if bed_id is not None:
            resuscitation_beds_available.add(bed_id)
            resuscitation_free = len(resuscitation_beds_available)

    def release_consultation_box(box_id: str | None) -> None:
        nonlocal boxes_free
        if box_id is not None and box_id not in consultation_boxes_available:
            consultation_boxes_available.add(box_id)
            boxes_free = len(consultation_boxes_available)

    def record_occupancy(minute: int) -> None:
        if not observed_start <= minute < observed_end:
            return
        nonlocal max_general_chairs, max_c2_chairs
        nonlocal max_general_population, max_c2_population
        nonlocal max_standing_general, max_standing_c2
        general_standing = len(areas.general.standing_patient_ids)
        c2_standing = len(areas.c2.standing_patient_ids)
        occupancy_snapshots[minute] = (
            general_standing, c2_standing,
            areas.general.occupied_chairs, areas.c2.occupied_chairs)
        max_general_chairs = max(max_general_chairs, areas.general.occupied_chairs)
        max_c2_chairs = max(max_c2_chairs, areas.c2.occupied_chairs)
        max_general_population = max(max_general_population, areas.general.active_count)
        max_c2_population = max(max_c2_population, areas.c2.active_count)
        max_standing_general = max(max_standing_general, general_standing)
        max_standing_c2 = max(max_standing_c2, c2_standing)

    def make_waiting_patient(patient_id: str, minute: int,
                             stage: str) -> WaitingPatient:
        p = patients[patient_id]
        return WaitingPatient(
            patient_id=patient_id,
            queue_entered_minute=minute,
            triage_category=p["triage_category"],
            age_group=p["age_group"],
            abandonment_threshold=float(p["abandonment_threshold"]),
            waiting_stage=stage,
            prior_wait_minutes=int(p["total_wait_minutes"]),
        )

    def enter_pretriage_wait(patient_id: str, minute: int, mode: str) -> None:
        p = patients[patient_id]
        if p["triage_category"] == "C1":
            enter_resuscitation_queue(patient_id, minute, "c1_priority")
            return
        area, seated = areas.arrive(
            make_waiting_patient(patient_id, minute, f"waiting_{mode}"),
            area_override="general",
        )
        pretriage_waiting[patient_id] = {
            "mode": mode, "entered": minute, "area": area,
            "sequence": len(trace),
        }
        triage_queues[mode].append(patient_id)
        p["last_room"] = area
        p["status"] = f"waiting_{mode}"
        log(minute, "entered_pretriage_wait", patient_id, area=area,
            next_step=mode, seated=seated,
            chair_index=areas.chair_index(patient_id))
        record_occupancy(minute)

    def enter_resuscitation_queue(patient_id: str, minute: int,
                                  reason: str) -> None:
        """Keep C1 patients in the resuscitation area queue, never in waiting rooms."""
        p = patients[patient_id]
        p["last_room"] = "resuscitation"
        p["current_queue_entered"] = minute
        p["status"] = "awaiting_resuscitation"
        c1_resuscitation_queue[patient_id] = {
            "entered": minute, "sequence": len(trace),
        }
        log(minute, "entered_resuscitation_queue", patient_id,
            area="resuscitation", reason=reason,
            waiting_for="resuscitation_bed_and_team")

    def enter_clinical_wait(patient_id: str, minute: int, task: str,
                            stage: str = "initial") -> None:
        p = patients[patient_id]
        if p["triage_category"] == "C1":
            enter_resuscitation_queue(patient_id, minute, "c1_priority")
            return
        area, seated = areas.arrive(make_waiting_patient(patient_id, minute, stage))
        p["last_room"] = area
        p["current_queue_entered"] = minute
        p["status"] = f"waiting_{task}"
        waiting[patient_id] = {
            "task": task, "stage": stage, "entered": minute, "area": area,
            "sequence": len(trace),
        }
        log(minute, "entered_waiting_area", patient_id, area=area,
            task=task, stage=stage, seated=seated,
            chair_index=areas.chair_index(patient_id))
        record_occupancy(minute)
    def assign_c1_nurses(minute: int) -> None:
        """Reserve a nurse for C1 only when a resuscitation bed is available."""
        nonlocal box_nurses_free, triage_busy_nurses
        c1_queue = sorted(
            (pid for pid, item in c1_resuscitation_queue.items()
             if "nurse_source" not in item),
            key=lambda pid: (c1_resuscitation_queue[pid]["entered"],
                            c1_resuscitation_queue[pid]["sequence"], pid),
        )
        reserved_slots = sum(
            1 for item in c1_resuscitation_queue.values()
            if "nurse_source" in item or "physician_id" in item)
        for patient_id in c1_queue:
            item = c1_resuscitation_queue[patient_id]
            if (reserved_slots >= resuscitation_free
                    and "physician_id" not in item):
                break
            had_reserved_slot = ("nurse_source" in item or "physician_id" in item)
            if box_nurses_free > 0:
                box_nurses_free -= 1
                source = "attention"
            elif (triage_busy_nurses - triage_attention_float_busy
                  < int(resources["triage_nurses"])):
                triage_busy_nurses += 1
                source = "triage_fallback"
            else:
                break
            item["nurse_source"] = source
            if not had_reserved_slot:
                reserved_slots += 1
            patients[patient_id]["status"] = "c1_nurse_assigned_resuscitation"
            log(minute, "nurse_attended_c1", patient_id,
                nurse_source=source, waiting_for="physician_or_resuscitation_bed")

    def assign_c1_doctors(minute: int) -> None:
        """Reserve the first free physician to respond to a C1 emergency."""
        nonlocal boxes_free
        c1_queue = sorted(
            (pid for pid, item in c1_resuscitation_queue.items()
             if "physician_id" not in item),
            key=lambda pid: (c1_resuscitation_queue[pid]["entered"],
                            c1_resuscitation_queue[pid]["sequence"], pid),
        )
        reserved_slots = sum(
            1 for item in c1_resuscitation_queue.values()
            if "nurse_source" in item or "physician_id" in item)
        for patient_id in c1_queue:
            item = c1_resuscitation_queue[patient_id]
            if (reserved_slots >= resuscitation_free
                    and "nurse_source" not in item):
                break
            had_reserved_slot = ("nurse_source" in item or "physician_id" in item)
            physician = next((item for item in physicians if item["available"]), None)
            if physician is None:
                break
            home_box_reserved = not dynamic_box_assignment
            if home_box_reserved and physician["box_id"] not in consultation_boxes_available:
                break
            physician["available"] = False
            if home_box_reserved:
                consultation_boxes_available.remove(physician["box_id"])
                boxes_free = len(consultation_boxes_available)
            c1_resuscitation_queue[patient_id]["physician_id"] = physician["physician_id"]
            c1_resuscitation_queue[patient_id]["home_box_reserved"] = home_box_reserved
            if not had_reserved_slot:
                reserved_slots += 1
            patients[patient_id]["status"] = "c1_physician_assigned_resuscitation"
            log(minute, "physician_attended_c1", patient_id,
                physician_id=physician["physician_id"],
                physician_specialty=physician["specialty"],
                home_box=physician["box_id"],
                home_box_reserved=home_box_reserved,
                waiting_for="resuscitation_bed")

    def leave_pretriage(patient_id: str, minute: int,
                        remove_from_triage_queue: bool) -> str:
        entry = pretriage_waiting.pop(patient_id)
        if remove_from_triage_queue:
            queue = triage_queues[entry["mode"]]
            if patient_id in queue:
                queue.remove(patient_id)
        p = patients[patient_id]
        p["total_wait_minutes"] += max(0, minute - int(entry["entered"]))
        area, seat_status = areas.status(patient_id)
        chair_index = areas.chair_index(patient_id)
        _, promoted = areas.leave(patient_id, minute)
        if seat_status == "seated":
            log(minute, "seat_released", patient_id, area=area,
                chair_index=chair_index, was_seated=True)
        if promoted:
            log(minute, "seat_assigned", promoted, area=area,
                chair_index=areas.chair_index(promoted), from_standing=True)
        p["current_queue_entered"] = None
        event = "left_pretriage_after_abandonment" if remove_from_triage_queue else "called_to_triage"
        log(minute, event, patient_id, mode=entry["mode"],
            previous_area=area, seat_released=seat_status == "seated",
            chair_index=chair_index)
        return seat_status

    def leave_waiting(patient_id: str, minute: int) -> str:
        entry = waiting.pop(patient_id)
        p = patients[patient_id]
        p["total_wait_minutes"] += max(0, minute - int(entry["entered"]))
        if entry["area"] == "resuscitation":
            seat_status = "no_waiting_chair"
        else:
            area, seat_status = areas.status(patient_id)
            chair_index = areas.chair_index(patient_id)
            _, promoted = areas.leave(patient_id, minute)
            log(minute, "seat_released", patient_id, area=area,
                was_seated=seat_status == "seated", chair_index=chair_index)
            if promoted:
                log(minute, "seat_assigned", promoted, area=area,
                    chair_index=areas.chair_index(promoted), from_standing=True)
        p["current_queue_entered"] = None
        return seat_status

    def return_to_c2_wait(patient_id: str, minute: int, task: str) -> None:
        p = patients[patient_id]
        area, seated = areas.return_to_c2(
            make_waiting_patient(patient_id, minute, task), minute,
            waiting_stage="treatment",
        )
        p["last_room"] = area
        p["current_queue_entered"] = minute
        p["status"] = "waiting_treatment"
        waiting[patient_id] = {
            "task": task, "stage": "treatment", "entered": minute,
            "area": area, "sequence": len(trace),
            "prealert_confirmed": bool(
                task == "treatment"
                and p.get("_agent_treatment_prealert_confirmed", False)
            ),
            "prealert_minute": p.get("_agent_treatment_prealert_minute"),
        }
        log(minute, "returned_to_c2", patient_id, reason="treatment",
            seated=seated, chair_capacity=areas.c2.chair_capacity,
            chair_index=areas.chair_index(patient_id),
            prealert_confirmed=bool(p.get("_agent_treatment_prealert_confirmed", False)),
            prealert_minute=p.get("_agent_treatment_prealert_minute"))
        record_occupancy(minute)

    def finish_patient(patient_id: str, minute: int, disposition: str,
                       reason: str) -> None:
        p = patients[patient_id]
        if disposition == "hospitalized":
            log(minute, "hospitalization_decision", patient_id, reason=reason)
            bed_wait = care.get("hospital_bed_wait_minutes", {})
            low = int(bed_wait.get("minimum", 120))
            high = int(bed_wait.get("maximum", 240))
            if low < 120 or high > 240 or low > high:
                raise ValueError("La espera por cama de hospitalización debe quedar entre 120 y 240 minutos.")
            wait_minutes = patient_rng(patient_id, "hospital_bed_wait").randint(low, high)
            p["status"] = "awaiting_hospital_bed"
            hospitalization_active.append({
                "finish": minute + wait_minutes,
                "patient_id": patient_id,
                "reason": reason,
            })
            log(minute, "waiting_for_hospital_bed", patient_id,
                wait_minutes=wait_minutes,
                minimum_wait_minutes=low,
                maximum_wait_minutes=high)
            return
        p["status"] = disposition
        p["terminal_minute"] = minute
        exit_route = "main_door" if disposition in {"discharged", "abandoned"} else "hospital_transfer"
        log(minute, disposition, patient_id, reason=reason, exit_route=exit_route,
            treatment_failures=p["treatment_failures"])

    def treatment_probability(patient_id: str) -> float:
        category = patients[patient_id]["triage_category"]
        return float(care["treatment_probability_by_category"][category])

    def complete_care(event: dict[str, Any], minute: int) -> None:
        nonlocal boxes_free, box_nurses_free, resuscitation_free
        nonlocal triage_busy_nurses
        patient_id = event["patient_id"]
        task = event["task"]
        resource = event["resource"]
        physician_id = event.get("physician_id")
        if physician_id is not None:
            physician = physician_id_by_box[physician_id]
            physician["available"] = True
            if resource == "box":
                release_consultation_box(event.get("consultation_box_id"))
            elif event.get("home_box_reserved"):
                release_consultation_box(event.get("home_box"))
            if resource == "resuscitation":
                log(minute, "physician_returned_to_box", patient_id,
                    physician_id=physician_id, home_box=physician["box_id"])
        if resource == "box":
            if event.get("box_nurse"):
                box_nurses_free += 1
        elif resource == "resuscitation":
            release_resuscitation_bed(event.get("resuscitation_bed_id"))
            if event.get("nurse_source") == "attention":
                box_nurses_free += 1
        elif resource == "attention_nurse":
            if event.get("nurse_source") == "attention":
                box_nurses_free += 1
        if event.get("nurse_source") == "triage_fallback":
            triage_busy_nurses -= 1
        elif event.get("nurse_source") == "triage_float":
            triage_busy_nurses -= 1
        patients[patient_id]["stages_completed"] += 1
        log(minute, "care_stage_completed", patient_id, task=task,
            resource=resource,
            consultation_box_id=event.get("consultation_box_id"),
            resuscitation_bed_id=event.get("resuscitation_bed_id"),
            resuscitation_overflow=event.get("resuscitation_overflow", False),
            favorable=event.get("favorable"))

        p = patients[patient_id]
        if task == "consult" and p["triage_category"] == "C1":
            finish_patient(patient_id, minute, "hospitalized",
                           "C1_atendido_en_reanimacion")
        elif task == "consult":
            if "_agent_true_treatment_indication" in p:
                indicated = bool(p["_agent_true_treatment_indication"])
            else:
                indicated = (
                    patient_rng(patient_id, "treatment_indication").random()
                    < treatment_probability(patient_id)
                )
            predicted = bool(p.get("_agent_predicted_treatment_need", False))
            if agent_dispatch_policy == "resource_prealert":
                if indicated and predicted:
                    p["_agent_treatment_prealert_confirmed"] = True
                    prealert_minute = p.get("_agent_treatment_prealert_minute")
                    log(minute, "treatment_prealert_confirmed", patient_id,
                        resource="nurse_treatment", confirmed_by="physician",
                        lead_minutes=(minute - int(prealert_minute)
                                      if prealert_minute is not None else None))
                elif indicated:
                    log(minute, "treatment_prealert_missed", patient_id,
                        resource="nurse_treatment", confirmed_by="physician")
                elif predicted:
                    log(minute, "treatment_prealert_cancelled", patient_id,
                        resource="nurse_treatment", cancelled_by="physician")
            if indicated:
                return_to_c2_wait(patient_id, minute, "treatment")
            else:
                category = p["triage_category"]
                if category in {"C4", "C5"}:
                    finish_patient(patient_id, minute, "discharged",
                                   "sin_tratamiento_C4_C5")
                else:
                    probability = float(care[
                        "hospitalization_probability_without_treatment_by_category"][category])
                    disposition = ("hospitalized" if patient_rng(
                        patient_id, "hospitalization_outcome").random() < probability
                        else "discharged")
                    finish_patient(patient_id, minute, disposition,
                                   "sin_tratamiento_indicado")
        elif task == "treatment_nursing":
            duration_spec = care["treatment_duration_minutes"]
            low = int(duration_spec["minimum"])
            high = int(duration_spec["maximum"])
            if low < 30 or high > 120 or low > high:
                raise ValueError("La duración de tratamiento debe quedar entre 30 y 120 minutos.")
            treatment_rng = patient_rng(
                patient_id, f"treatment_observation:{p['treatments_received'] + 1}"
            )
            mode = duration_spec.get("mode")
            if mode is None:
                duration = treatment_rng.randint(low, high)
            else:
                mode = float(mode)
                if not low <= mode <= high:
                    raise ValueError("El modo del tratamiento debe quedar entre mínimo y máximo.")
                duration = max(1, round(treatment_rng.triangular(low, high, mode)))
            p["status"] = "in_treatment_observation"
            care_active.append({
                "finish": minute + duration, "patient_id": patient_id,
                "task": "treatment", "resource": "observation",
                "specialty": None, "box_nurse": False,
            })
            log(minute, "treatment_observation_started", patient_id,
                duration_minutes=duration,
                treatment_number=p["treatments_received"] + 1,
                room="c2")
        elif task == "treatment":
            p["treatments_received"] += 1
            areas.resume_after_treatment(patient_id, minute)
            p["current_queue_entered"] = minute
            p["status"] = "waiting_reevaluation"
            waiting[patient_id] = {
                "task": "reevaluation", "stage": "reevaluation",
                "entered": minute, "area": "c2", "sequence": len(trace),
            }
            area, chair_state = areas.status(patient_id)
            log(minute, "treatment_completed_waiting_reevaluation", patient_id,
                room=area, chair_state=chair_state,
                chair_index=areas.chair_index(patient_id),
                treatment_number=p["treatments_received"])
            record_occupancy(minute)
        elif task == "reevaluation":
            if patient_rng(patient_id, f"reevaluation_outcome:{p['treatments_received']}").random() < float(care["reevaluation_discharge_probability"]):
                finish_patient(patient_id, minute, "discharged",
                               "reevaluacion_favorable")
            else:
                p["treatment_failures"] += 1
                log(minute, "treatment_failed", patient_id,
                    failure_count=p["treatment_failures"])
                max_failures = int(care["max_treatment_failures_before_hospitalization"])
                if p["treatment_failures"] >= max_failures:
                    finish_patient(patient_id, minute, "hospitalized",
                                   "dos_tratamientos_fallidos")
                else:
                    return_to_c2_wait(patient_id, minute, "treatment")

    def dispatch_admission(minute: int) -> None:
        nonlocal admission_free
        while admission_free > 0 and admission_queue:
            patient_id = admission_queue.pop(0)
            duration = min(2, _duration(patient_rng(patient_id, "admission"), admission["duration_minutes"]))
            admission_free -= 1
            patients[patient_id]["status"] = "admission_in_progress"
            admission_active.append({"finish": minute + duration,
                                     "patient_id": patient_id})
            log(minute, "admission_started", patient_id,
                duration_minutes=duration)

    def dispatch_triage(minute: int) -> None:
        nonlocal triage_busy_nurses, prioria_busy, human_triage_busy
        nonlocal prioria_next_cabin, triage_attention_float_busy, box_nurses_free
        prioria_capacity = int(resources["prioria_cabins"])
        human_capacity = min(int(resources["triage_stations"]),
                             int(resources["triage_nurses"]))
        triage_nurse_count = int(resources["triage_nurses"])
        allow_attention_float = bool(config.get("_allow_attention_nurse_float", False))
        attention_float_reserve = max(
            0, int(config.get("_attention_nurse_float_reserve", 0))
        )
        while True:
            mode = None
            if triage_queues["prioria"] and prioria_busy < prioria_capacity:
                mode = "prioria"
            elif triage_queues["human"] and human_triage_busy < human_capacity:
                mode = "human"
            if mode is None:
                break
            regular_triage_busy = triage_busy_nurses - triage_attention_float_busy
            if regular_triage_busy < triage_nurse_count:
                nurse_source = "triage"
            elif (allow_attention_float and not waiting
                  and not c1_resuscitation_queue
                  and box_nurses_free > attention_float_reserve):
                box_nurses_free -= 1
                triage_attention_float_busy += 1
                nurse_source = "attention_float"
            else:
                break
            patient_id = triage_queues[mode].pop(0)
            leave_pretriage(patient_id, minute, remove_from_triage_queue=False)
            cabin_id = None
            if mode == "prioria":
                cabin_ids = [f"cabin_{index + 1}" for index in range(prioria_capacity)]
                cabin_id = next(
                    (cabin_ids[(prioria_next_cabin + offset) % prioria_capacity]
                     for offset in range(prioria_capacity)
                     if cabin_ids[(prioria_next_cabin + offset) % prioria_capacity]
                     not in prioria_cabins_in_use),
                    None,
                )
                if cabin_id is None:
                    # Keep the queue intact if every configured cabin is busy.
                    triage_queues[mode].insert(0, patient_id)
                    break
                prioria_cabins_in_use[cabin_id] = patient_id
                prioria_next_cabin = (int(cabin_id.split("_")[-1])) % prioria_capacity
                prioria_busy += 1
                duration = patient_rng(patient_id, "prioria_validation").randint(
                    int(triage["prioria_validation_minutes"]["minimum"]),
                    int(triage["prioria_validation_minutes"]["maximum"]),
                )
            else:
                human_triage_busy += 1
                duration = patient_rng(patient_id, "human_triage").randint(
                    int(triage["human_categorization_minutes"]["minimum"]),
                    int(triage["human_categorization_minutes"]["maximum"]),
                )
            triage_busy_nurses += 1
            patients[patient_id]["status"] = "triage_in_progress"
            triage_active.append({"finish": minute + duration,
                                  "patient_id": patient_id, "mode": mode,
                                  "cabin_id": cabin_id,
                                  "nurse_source": nurse_source})
            log(minute, "triage_started", patient_id, mode=mode,
                duration_minutes=duration, cabin_id=cabin_id,
                nurse_source=nurse_source)

    agent_dispatch_policy = str(config.get("_agent_dispatch_policy", "reactive"))
    if agent_dispatch_policy not in {
        "reactive", "load_balance", "forecast", "beam", "risk_aware", "beam_risk",
        "beam_batch", *PHYSICIAN_FIRST_WAIT_WEIGHTS,
        "resource_ordered", "resource_prealert",
    }:
        raise ValueError("Política de asignación del agente desconocida.")
    forecast_horizon = max(1, int(config.get("_agent_forecast_horizon", 120)))
    priority_semantics = str(config.get("_priority_semantics", "strict"))
    if priority_semantics not in {"strict", "work_conserving"}:
        raise ValueError("Semántica de prioridad desconocida.")
    allow_triage_nurse_float = bool(config.get("_allow_triage_nurse_float", False))
    triage_float_reserve = max(0, int(config.get("_triage_nurse_float_reserve", 0)))
    if triage_float_reserve > int(resources["triage_nurses"]):
        raise ValueError("La reserva para triage no puede superar su dotación.")
    triage_float_threshold_percent = float(
        config.get("_triage_to_attention_threshold_percent", 65)
    )
    triage_float_window_minutes = max(
        1, int(config.get("_triage_to_attention_window_minutes", 15))
    )
    triage_float_hysteresis_percent = max(
        0.0, float(config.get("_triage_to_attention_hysteresis_percent", 15))
    )
    if not 0 <= triage_float_threshold_percent <= 100:
        raise ValueError("El umbral de utilización debe estar entre 0 y 100%.")
    beam_width = max(1, int(config.get("_agent_beam_width", 20)))
    search_depth = max(1, int(config.get("_agent_search_depth", 5)))
    physician_count_by_specialty = {
        specialty: sum(doctor["specialty"] == specialty for doctor in physicians)
        for specialty in {doctor["specialty"] for doctor in physicians}
    }
    arrival_cfg = config["arrival"]
    hour_weights = gaussian_hour_weights(
        int(arrival_cfg.get("peak_hour", 16)),
        float(arrival_cfg.get("sigma_hours", 4.0)),
        float(arrival_cfg.get("baseline", 0.15)),
    )
    future_work_rate: dict[int, dict[str, float]] = {}
    category_work = {}
    for category, probability in config["triage_category_probabilities"].items():
        primary = float(care["consultation_minutes_by_category"][category]["mean"])
        reevaluation = float(care["reevaluation_duration_minutes"]["mean"])
        indicated = float(care["treatment_probability_by_category"][category])
        category_work[category] = (float(probability)
                                   * (primary + indicated * reevaluation))
    daily_demand = (float(config["daily_patients"])
                    * float(arrival_cfg.get("demand_multiplier", 1.0)))
    for hour in range(24):
        by_specialty = {specialty: 0.0 for specialty in physician_count_by_specialty}
        for age, age_probability in config["age_group_probabilities"].items():
            for cause, cause_probability in config["deis_cause_probabilities_by_age"][age].items():
                specialty = config["specialty_by_cause"][cause]
                if specialty in by_specialty:
                    by_specialty[specialty] += (
                        daily_demand * hour_weights[hour] / 60.0
                        * float(age_probability) * float(cause_probability)
                        * sum(category_work.values())
                    )
        future_work_rate[hour] = by_specialty
    forecast_cache: dict[int, dict[str, float]] = {}
    forecast_limit = max((int(profile["arrival_minute"]) for profile in profiles), default=0) + 1

    def care_queue_sort_key(patient_id: str, minute: int):
        """Keep the acuity order; optionally break ties by observable exit risk."""
        entry = waiting[patient_id]
        p = patients[patient_id]
        rank = care_priority_key(
            p["triage_category"], entry["task"], entry["entered"],
            entry["sequence"], patient_id,
        )
        if agent_dispatch_policy not in {"risk_aware", "beam_risk"}:
            return rank
        _, seat_status = areas.status(patient_id)
        elapsed = max(0, minute - int(entry["entered"]))
        accumulated_wait = int(p.get("total_wait_minutes", 0)) + elapsed
        risk = abandonment_risk(
            p, accumulated_wait, seat_status == "standing", config["abandonment"]
        )
        return rank[0], -risk, rank[1], rank[2], rank[3]

    def expected_job_load(patient_id: str, task: str) -> float:
        p = patients[patient_id]
        if task == "reevaluation":
            return float(care["reevaluation_duration_minutes"]["mean"])
        category = p["triage_category"]
        consultation = float(care["consultation_minutes_by_category"][category]["mean"])
        reeval = float(care["reevaluation_duration_minutes"]["mean"])
        return consultation + treatment_probability(patient_id) * reeval

    def projected_specialty_loads(minute: int, exclude_patient: str) -> dict[str, float]:
        loads = {specialty: 0.0 for specialty in physician_count_by_specialty}
        for active in care_active:
            physician_id = active.get("physician_id")
            specialty = active.get("specialty")
            if physician_id is None or specialty not in loads:
                continue
            loads[specialty] += max(0, int(active["finish"]) - minute)
            if active.get("task") == "consult":
                loads[specialty] += (
                    treatment_probability(active["patient_id"])
                    * float(care["reevaluation_duration_minutes"]["mean"])
                )
        for pending_id, entry in waiting.items():
            if pending_id == exclude_patient or entry["task"] not in {"consult", "reevaluation"}:
                continue
            pending = patients[pending_id]
            assigned = pending.get("_agent_assigned_physician_id")
            if entry["task"] == "reevaluation" and assigned in physician_id_by_box:
                specialty = physician_id_by_box[assigned]["specialty"]
            else:
                specialty = pending["required_specialty"]
            if specialty in loads:
                loads[specialty] += expected_job_load(pending_id, entry["task"])
        if agent_dispatch_policy in {"forecast", "beam", "beam_risk"}:
            cache_key = minute
            if cache_key not in forecast_cache:
                end_forecast = min(forecast_limit, minute + forecast_horizon)
                expected = {specialty: 0.0 for specialty in loads}
                for future_minute in range(minute, end_forecast):
                    forecast_hour = (future_minute % 1440) // 60
                    for specialty, work in future_work_rate[forecast_hour].items():
                        expected[specialty] += work
                forecast_cache[cache_key] = expected
            for specialty, work in forecast_cache[cache_key].items():
                loads[specialty] += work
        return loads

    def beam_choose_physician(patient_id: str, minute: int,
                              root_candidates: list[dict[str, Any]]):
        """Bounded lookahead over box assignments, with hard queue priority."""
        queued_ids = [pid for pid, entry in waiting.items()
                      if entry["task"] in {"consult", "reevaluation"}]
        queued_ids.sort(key=lambda pid: care_queue_sort_key(pid, minute))
        # Keep the search tractable while retaining the queue head and nearby
        # decisions; all omitted jobs remain represented in the workload score.
        limit = max(20, search_depth * 4)
        jobs = queued_ids[:limit]
        if patient_id not in jobs:
            jobs.insert(0, patient_id)
        else:
            jobs = [patient_id] + [pid for pid in jobs if pid != patient_id]

        doctor_by_id = {doctor["physician_id"]: doctor for doctor in physicians}
        availability = {}
        for doctor in physicians:
            did = doctor["physician_id"]
            if doctor["available"]:
                availability[did] = float(minute)
                continue
            finishes = [float(event["finish"]) for event in care_active
                        if event.get("physician_id") == did]
            if finishes:
                availability[did] = max(finishes)
            else:
                # A doctor may be reserved for a C1 patient waiting for a bed.
                availability[did] = float(minute) + float(
                    care["consultation_minutes_by_category"]["C1"]["mean"])

        def allowed_doctors(pid: str) -> list[str]:
            entry = waiting[pid]
            p = patients[pid]
            assigned = p.get("_agent_assigned_physician_id")
            if entry["task"] == "reevaluation" and assigned is not None:
                return [assigned] if assigned in doctor_by_id else []
            compatible = p.get("compatible_specialties", [p["required_specialty"]])
            return [doctor["physician_id"] for doctor in physicians
                    if doctor["specialty"] in compatible]

        def expected_duration(pid: str) -> float:
            entry = waiting[pid]
            p = patients[pid]
            if entry["task"] == "reevaluation":
                return float(care["reevaluation_duration_minutes"]["mean"])
            return float(care["consultation_minutes_by_category"][p["triage_category"]]["mean"])

        def previous_specialty(pid: str) -> str:
            entry = waiting[pid]
            p = patients[pid]
            assigned = p.get("_agent_assigned_physician_id")
            if entry["task"] == "reevaluation" and assigned in physician_id_by_box:
                return physician_id_by_box[assigned]["specialty"]
            return p["required_specialty"]

        def job_order(pid: str):
            return care_priority_key(
                patients[pid]["triage_category"], waiting[pid]["task"],
                waiting[pid]["entered"], waiting[pid]["sequence"], pid)

        def next_job(remaining: tuple[str, ...], available: dict[str, float], clock: float):
            if not remaining:
                return None
            rank = min(job_order(pid)[0] for pid in remaining)
            pairs = []
            for pid in remaining:
                if job_order(pid)[0] != rank:
                    continue
                for did in allowed_doctors(pid):
                    start_at = max(clock, available[did],
                                   float(waiting[pid]["entered"]))
                    pairs.append((start_at, job_order(pid), pid, did))
            if not pairs:
                return None
            earliest = min(item[0] for item in pairs)
            selected_pid = min((item[2] for item in pairs if item[0] == earliest),
                               key=job_order)
            options = sorted(item[3] for item in pairs
                             if item[0] == earliest and item[2] == selected_pid)
            return selected_pid, earliest, options

        initial_load = projected_specialty_loads(minute, patient_id)

        def adjust_load(loads: dict[str, float], pid: str, did: str,
                        is_root: bool) -> dict[str, float]:
            result = dict(loads)
            task = waiting[pid]["task"]
            amount = expected_job_load(pid, task)
            old = previous_specialty(pid)
            if not is_root and old in result:
                result[old] = max(0.0, result[old] - amount)
            new = doctor_by_id[did]["specialty"]
            result[new] = result.get(new, 0.0) + amount
            return result

        def max_projected_load(loads: dict[str, float]) -> float:
            return max((loads[s] / max(1, physician_count_by_specialty.get(s, 1))
                        for s in loads), default=0.0)

        def path_key(plan):
            return tuple((pid, did) for pid, did, _ in plan)

        beam = [{"cost": 0.0, "remaining": tuple(jobs),
                 "availability": dict(availability), "loads": dict(initial_load),
                 "plan": (), "clock": float(minute)}]
        target_depth = min(search_depth, len(jobs))
        for step in range(target_depth):
            expanded = []
            for state in beam:
                if step == 0:
                    pid, start_at, options = patient_id, float(minute), [
                        doctor["physician_id"] for doctor in root_candidates]
                else:
                    action = next_job(state["remaining"], state["availability"],
                                      state["clock"])
                    if action is None:
                        expanded.append(state)
                        continue
                    pid, start_at, options = action
                for did in options:
                    next_availability = dict(state["availability"])
                    next_availability[did] = start_at + expected_duration(pid)
                    next_remaining = tuple(item for item in state["remaining"] if item != pid)
                    next_load = adjust_load(state["loads"], pid, did,
                                            is_root=(pid == patient_id))
                    next_plan = state["plan"] + ((pid, did, start_at),)
                    expanded.append({
                        "cost": state["cost"] + max(0.0, start_at - float(waiting[pid]["entered"])),
                        "remaining": next_remaining,
                        "availability": next_availability,
                        "loads": next_load,
                        "plan": next_plan,
                        "clock": start_at,
                    })
            if not expanded:
                break
            expanded.sort(key=lambda state: (
                state["cost"], max_projected_load(state["loads"]),
                path_key(state["plan"])))
            beam = expanded[:beam_width]

        completed = []
        for state in beam:
            current = {**state,
                       "availability": dict(state["availability"]),
                       "loads": dict(state["loads"])}
            while current["remaining"]:
                action = next_job(current["remaining"], current["availability"],
                                  current["clock"])
                if action is None:
                    break
                pid, start_at, options = action
                did = min(options, key=lambda candidate: (
                    max_projected_load(adjust_load(current["loads"], pid,
                                                   candidate, is_root=False)), candidate))
                current["cost"] += max(0.0, start_at - float(waiting[pid]["entered"]))
                current["availability"][did] = start_at + expected_duration(pid)
                current["loads"] = adjust_load(current["loads"], pid, did,
                                                is_root=(pid == patient_id))
                current["remaining"] = tuple(item for item in current["remaining"] if item != pid)
                current["plan"] += ((pid, did, start_at),)
                current["clock"] = start_at
            if current["plan"]:
                completed.append(current)
        if not completed:
            return root_candidates[0], None
        best = min(completed, key=lambda state: (
            state["cost"], max_projected_load(state["loads"]),
            path_key(state["plan"])))
        first_doctor_id = best["plan"][0][1]
        return doctor_by_id[first_doctor_id], round(best["cost"], 2)

    def choose_physician(patient_id: str, task: str, minute: int):
        p = patients[patient_id]
        assigned = p.get("_agent_assigned_physician_id")
        if task == "reevaluation" and assigned is not None:
            candidates = [doctor for doctor in physicians
                          if doctor["available"] and doctor["physician_id"] == assigned]
        else:
            compatible = p.get("compatible_specialties", [p["required_specialty"]])
            candidates = [doctor for doctor in physicians
                          if doctor["available"] and doctor["specialty"] in compatible]
        if not candidates:
            return None, None
        if agent_dispatch_policy in {"beam", "beam_risk"}:
            return beam_choose_physician(patient_id, minute, candidates)
        if agent_dispatch_policy == "reactive" or len(candidates) == 1:
            preferred = p.get("compatible_specialties", [p["required_specialty"]])
            for specialty in preferred:
                preferred_doctor = next((doctor for doctor in candidates
                                         if doctor["specialty"] == specialty), None)
                if preferred_doctor is not None:
                    return preferred_doctor, None
            return candidates[0], None
        loads = projected_specialty_loads(minute, patient_id)
        job_load = expected_job_load(patient_id, task)
        ranked = []
        for doctor in candidates:
            specialty = doctor["specialty"]
            capacity = max(1, physician_count_by_specialty.get(specialty, 1))
            score = (loads.get(specialty, 0.0) + job_load) / capacity
            ranked.append((score, doctor["physician_id"], doctor))
        score, _, doctor = min(ranked)
        return doctor, round(score, 2)

    def available_physicians_for(patient_id: str, task: str) -> list[dict[str, Any]]:
        patient = patients[patient_id]
        assigned = patient.get("_agent_assigned_physician_id")
        if task == "reevaluation" and assigned is not None:
            return [doctor for doctor in physicians
                    if doctor["available"] and doctor["physician_id"] == assigned]
        compatible = patient.get("compatible_specialties", [patient["required_specialty"]])
        return [doctor for doctor in physicians
                if doctor["available"] and doctor["specialty"] in compatible]

    def available_care_nurse_slots() -> int:
        """Attention nurses plus idle triage nurses, when PriorIA permits pooling.

        A triage nurse is only offered to downstream care when no patient is
        waiting for either human triage or PriorIA validation, no C1 case is
        waiting, and the attention-utilization trigger is active. Nurses already
        occupied in triage are never counted as available.
        """
        float_slots = 0
        if allow_triage_nurse_float and triage_float_enabled and not (
                triage_queues["prioria"] or triage_queues["human"]
                or c1_resuscitation_queue):
            float_slots = max(
                0, int(resources["triage_nurses"])
                - (triage_busy_nurses - triage_attention_float_busy)
                - triage_float_reserve
            )
        return box_nurses_free + float_slots

    def update_triage_float_controller(minute: int) -> None:
        """Enable nurse sharing after sustained attention utilization crosses its trigger.

        Utilization is a rolling capacity-time ratio over complete one-minute
        snapshots. A 15-point hysteresis prevents rapid toggling around the
        configured threshold. Triage demand or a waiting C1 case immediately
        suspends new loans; a nurse already serving a patient returns at task end.
        """
        nonlocal triage_float_enabled, attention_nurse_utilization_percent
        if not allow_triage_nurse_float:
            return
        attention_capacity = int(resources.get("box_nurses", 0))
        window = attention_nurse_busy_history[-triage_float_window_minutes:]
        if attention_capacity > 0 and window:
            attention_nurse_utilization_percent = (
                100.0 * sum(window) /
                (attention_capacity * len(window))
            )
        else:
            attention_nurse_utilization_percent = 0.0
        full_window_ready = len(window) >= triage_float_window_minutes
        triage_demand = bool(
            triage_queues["prioria"] or triage_queues["human"]
            or c1_resuscitation_queue
        )
        has_excess_triage_capacity = (
            int(resources["triage_nurses"]) > triage_float_reserve
        )
        was_enabled = triage_float_enabled
        release_threshold = max(
            0.0,
            triage_float_threshold_percent - triage_float_hysteresis_percent,
        )
        if not has_excess_triage_capacity:
            triage_float_enabled = False
            reason = "sin_capacidad_sobre_reserva_de_triage"
        elif triage_demand:
            triage_float_enabled = False
            reason = "demanda_de_triage_o_C1"
        elif not full_window_ready:
            triage_float_enabled = False
            reason = "ventana_de_utilizacion_incompleta"
        elif not triage_float_enabled and (
                attention_nurse_utilization_percent >= triage_float_threshold_percent):
            triage_float_enabled = True
            reason = "utilizacion_de_atencion_supera_umbral"
        elif triage_float_enabled and (
                attention_nurse_utilization_percent < release_threshold):
            triage_float_enabled = False
            reason = "utilizacion_bajo_umbral_de_salida"
        else:
            reason = "histeresis"
        if triage_float_enabled != was_enabled:
            log(
                minute,
                "nurse_float_policy_activated" if triage_float_enabled
                else "nurse_float_policy_suspended",
                source="triage", destination="attention",
                attention_utilization_percent=round(
                    attention_nurse_utilization_percent, 2
                ),
                activation_threshold_percent=triage_float_threshold_percent,
                release_threshold_percent=round(release_threshold, 2),
                window_minutes=triage_float_window_minutes,
                protected_triage_nurses=triage_float_reserve,
                reason=reason,
            )

    def reserve_care_nurse(patient_id: str, minute: int) -> str | None:
        """Reserve an attention nurse, falling back to an idle triage nurse."""
        nonlocal box_nurses_free, triage_busy_nurses
        if box_nurses_free > 0:
            box_nurses_free -= 1
            return "attention"
        regular_triage_busy = triage_busy_nurses - triage_attention_float_busy
        if (allow_triage_nurse_float and triage_float_enabled
                and not (triage_queues["prioria"] or triage_queues["human"]
                         or c1_resuscitation_queue)
                and regular_triage_busy < int(resources["triage_nurses"])
                - triage_float_reserve):
            triage_busy_nurses += 1
            log(
                minute, "nurse_reallocated_to_attention", patient_id,
                source="triage", destination="attention",
                attention_utilization_percent=round(
                    attention_nurse_utilization_percent, 2
                ),
                activation_threshold_percent=triage_float_threshold_percent,
                window_minutes=triage_float_window_minutes,
                protected_triage_nurses=triage_float_reserve,
                triage_prioria_queue_length=len(triage_queues["prioria"]),
                triage_human_queue_length=len(triage_queues["human"]),
                c1_waiting_count=len(c1_resuscitation_queue),
                triage_nurses_busy=regular_triage_busy,
                triage_nurse_count=int(resources["triage_nurses"]),
                return_rule="al_terminar_esta_tarea",
            )
            return "triage_float"
        return None

    def active_c1_in_resuscitation() -> bool:
        return any(
            event.get("resource") == "resuscitation"
            and patients[event["patient_id"]]["triage_category"] == "C1"
            for event in care_active
        )

    def available_resuscitation_overflow_slots() -> int:
        """Return unused resuscitation beds available to routine consultations.

        A C1 case already in the bay or waiting for it disables overflow use.
        The protected mode also keeps one physical bed empty for a new C1 case.
        """
        if (resuscitation_overflow_mode == "disabled"
                or c1_resuscitation_queue
                or active_c1_in_resuscitation()):
            return 0
        reserve = 1 if resuscitation_overflow_mode == "protected_one_bed" else 0
        return max(0, len(resuscitation_beds_available) - reserve)

    def available_care_room_slots() -> int:
        return boxes_free + available_resuscitation_overflow_slots()

    def reserve_care_room(physician: dict[str, Any]) -> tuple[str, str] | None:
        """Reserve a consultation box, or an eligible idle resuscitation stretcher."""
        nonlocal boxes_free
        if dynamic_box_assignment:
            if consultation_boxes_available:
                box_id = min(consultation_boxes_available)
                consultation_boxes_available.remove(box_id)
                boxes_free = len(consultation_boxes_available)
                return "box", box_id
        else:
            box_id = physician.get("box_id")
            if box_id in consultation_boxes_available:
                consultation_boxes_available.remove(box_id)
                boxes_free = len(consultation_boxes_available)
                return "box", box_id
        if available_resuscitation_overflow_slots() > 0:
            bed_id = reserve_resuscitation_bed()
            if bed_id is not None:
                return "resuscitation", bed_id
        return None

    def release_care_room(resource: str, room_id: str | None) -> None:
        if resource == "box":
            release_consultation_box(room_id)
        elif resource == "resuscitation":
            release_resuscitation_bed(room_id)

    def highest_feasible_care_priority() -> int | None:
        """Highest clinical tier with a currently usable doctor, box, and nurse."""
        if available_care_room_slots() <= 0 or available_care_nurse_slots() <= 0:
            return None
        feasible_ranks = []
        for patient_id, entry in waiting.items():
            if entry["task"] not in {"consult", "reevaluation"}:
                continue
            patient = patients[patient_id]
            if entry["task"] == "consult" and patient["triage_category"] == "C1":
                continue  # C1 is handled by the resuscitation dispatcher.
            if available_physicians_for(patient_id, entry["task"]):
                feasible_ranks.append(care_priority_key(
                    patient["triage_category"], entry["task"],
                    entry["entered"], entry["sequence"], patient_id,
                )[0])
        return min(feasible_ranks) if feasible_ranks else None

    def physician_first_assignments(minute: int,
                                   care_waiting: list[str]) -> list[tuple[str, str, float]]:
        """Let each free physician compete for the best compatible patient.

        Clinical tier remains a hard constraint. Within the highest tier that
        can be staffed, candidates are scored by accumulated wait and the
        simulator's observable abandonment-risk estimate. Assignments are
        selected greedily as distinct patient/physician pairs, respecting the
        pooled nurse capacity.
        """
        wait_weight = PHYSICIAN_FIRST_WAIT_WEIGHTS[agent_dispatch_policy]
        available_doctors = {
            doctor["physician_id"] for doctor in physicians if doctor["available"]
        }
        remaining = set(care_waiting)
        nurse_slots = available_care_nurse_slots()
        room_slots = available_care_room_slots()
        assignments: list[tuple[str, str, float]] = []

        while (nurse_slots > 0 and available_doctors and remaining
               and len(assignments) < room_slots):
            rank_by_patient = {
                pid: care_priority_key(
                    patients[pid]["triage_category"], waiting[pid]["task"],
                    waiting[pid]["entered"], waiting[pid]["sequence"], pid,
                )[0]
                for pid in remaining if pid in waiting
            }
            if not rank_by_patient:
                break
            top_rank = min(rank_by_patient.values())
            if top_rank == 1:
                # C1 is dispatched by the separate resuscitation workflow.
                break
            tier_patients = [pid for pid, rank in rank_by_patient.items()
                             if rank == top_rank]
            pairs = []
            for patient_id in tier_patients:
                entry = waiting[patient_id]
                patient = patients[patient_id]
                if patient["triage_category"] == "C1" and entry["task"] == "consult":
                    continue
                _, seat_status = areas.status(patient_id)
                elapsed = max(0, minute - int(entry["entered"]))
                accumulated_wait = int(patient.get("total_wait_minutes", 0)) + elapsed
                risk = abandonment_risk(
                    patient, accumulated_wait, seat_status == "standing",
                    config["abandonment"],
                )
                wait_score = min(accumulated_wait / 180.0, 1.0)
                score = wait_weight * wait_score + (1.0 - wait_weight) * risk
                assigned_doctor = patient.get("_agent_assigned_physician_id")
                compatible = patient.get(
                    "compatible_specialties", [patient["required_specialty"]]
                )
                for doctor in physicians:
                    doctor_id = doctor["physician_id"]
                    if doctor_id not in available_doctors:
                        continue
                    if entry["task"] == "reevaluation":
                        is_compatible = assigned_doctor == doctor_id
                    else:
                        is_compatible = doctor["specialty"] in compatible
                    if is_compatible:
                        # Highest score first; deterministic ties favor the
                        # longer wait, then FIFO and the stable physician id.
                        pairs.append((
                            -score, -risk, -accumulated_wait,
                            int(entry["entered"]), int(entry["sequence"]),
                            doctor_id, patient_id, score,
                        ))
            if not pairs:
                if priority_semantics == "work_conserving":
                    # No current doctor/box/nurse combination can serve this
                    # tier, so test the next tier without removing anyone
                    # from the real waiting queue.
                    remaining.difference_update(tier_patients)
                    continue
                # In strict mode, an unstaffable higher tier blocks lower ones.
                break
            _, _, _, _, _, doctor_id, patient_id, score = min(pairs)
            assignments.append((patient_id, doctor_id, round(score, 4)))
            remaining.remove(patient_id)
            available_doctors.remove(doctor_id)
            nurse_slots -= 1
        return assignments

    def beam_batch_assignments(minute: int,
                               care_waiting: list[str]) -> list[tuple[str, str, float, str]]:
        """Jointly choose the patients and doctors for the current dispatch batch.

        Clinical rank is a hard gate. Within the highest rank that can be
        staffed, the bounded search favors accumulated wait and modeled exit
        risk, then balances each doctor's expected work including follow-up
        reevaluations that return to that same doctor.
        """
        nonlocal agent_search_sequence, agent_search_captured_count
        agent_search_sequence += 1
        capture_tree = (capture_agent_search_tree
                        and observed_start <= minute < observed_end
                        and agent_search_captured_count < agent_search_tree_limit)
        search_id = f"beam-{minute}-{agent_search_sequence}"
        available_doctors = {
            doctor["physician_id"] for doctor in physicians if doctor["available"]
        }
        nurse_slots = available_care_nurse_slots()
        room_slots = available_care_room_slots()
        if (not available_doctors or nurse_slots <= 0 or room_slots <= 0
                or not care_waiting):
            return []
        doctor_by_id = {doctor["physician_id"]: doctor for doctor in physicians}

        queued = [pid for pid in care_waiting if pid in waiting]
        queued.sort(key=lambda pid: care_queue_sort_key(pid, minute))
        search_limit = max(20, search_depth * 4)
        queued = queued[:search_limit]
        max_slots = min(
            len(available_doctors), nurse_slots, room_slots,
            len(queued), search_depth,
        )
        if max_slots <= 0:
            return []
        if capture_tree:
            agent_search_captured_count += 1

        root_node_id = f"{search_id}-root"

        discharge_probability = float(care["reevaluation_discharge_probability"])
        repeat_probability = max(0.0, min(1.0, 1.0 - discharge_probability))
        max_attempts = max(0, int(care["max_treatment_failures_before_hospitalization"]))
        reevaluation_minutes = float(care["reevaluation_duration_minutes"]["mean"])

        def expected_remaining_reevaluations(failures: int) -> float:
            remaining = max(0, max_attempts - int(failures))
            return sum(repeat_probability ** attempt for attempt in range(remaining))

        def expected_job_minutes(patient_id: str, task: str) -> float:
            patient = patients[patient_id]
            if task == "reevaluation":
                remaining_after_this = max(0, max_attempts - int(patient["treatment_failures"]) - 1)
                expected_count = 1.0 + repeat_probability * sum(
                    repeat_probability ** attempt for attempt in range(remaining_after_this)
                )
                return reevaluation_minutes * expected_count
            category = patient["triage_category"]
            consultation = float(care["consultation_minutes_by_category"][category]["mean"])
            future_reevaluations = expected_remaining_reevaluations(
                int(patient["treatment_failures"])
            )
            return consultation + (
                treatment_probability(patient_id) * future_reevaluations
                * reevaluation_minutes
            )

        doctor_loads = {doctor_id: 0.0 for doctor_id in available_doctors}
        downstream_statuses = {
            "waiting_treatment", "nurse_procedure", "in_treatment_observation",
            "waiting_reevaluation",
        }
        for patient_id, patient in patients.items():
            doctor_id = patient.get("_agent_assigned_physician_id")
            if doctor_id not in doctor_loads or patient.get("status") not in downstream_statuses:
                continue
            doctor_loads[doctor_id] += (
                expected_remaining_reevaluations(int(patient["treatment_failures"]))
                * reevaluation_minutes
            )

        def compatible_doctors(patient_id: str, free_doctors: set[str]) -> list[str]:
            entry = waiting[patient_id]
            patient = patients[patient_id]
            assigned = patient.get("_agent_assigned_physician_id")
            if entry["task"] == "reevaluation" and assigned is not None:
                return [assigned] if assigned in free_doctors else []
            compatible = patient.get("compatible_specialties", [patient["required_specialty"]])
            return [did for did in sorted(free_doctors)
                    if doctor_by_id[did]["specialty"] in compatible]

        def pairs_at_next_rank(remaining: tuple[str, ...],
                               free_doctors: set[str]) -> list[tuple[str, str]]:
            rank_groups: dict[int, list[str]] = {}
            for patient_id in remaining:
                entry = waiting.get(patient_id)
                if entry is None:
                    continue
                patient = patients[patient_id]
                if entry["task"] == "consult" and patient["triage_category"] == "C1":
                    continue
                rank = care_priority_key(
                    patient["triage_category"], entry["task"], entry["entered"],
                    entry["sequence"], patient_id,
                )[0]
                rank_groups.setdefault(rank, []).append(patient_id)
            for rank in sorted(rank_groups):
                pairs = [
                    (patient_id, doctor_id)
                    for patient_id in rank_groups[rank]
                    for doctor_id in compatible_doctors(patient_id, free_doctors)
                ]
                if pairs:
                    return pairs
                if priority_semantics == "strict":
                    return []
            return []

        def patient_utility_detail(patient_id: str) -> dict[str, float]:
            patient = patients[patient_id]
            entry = waiting[patient_id]
            _, seat_state = areas.status(patient_id)
            elapsed = max(0, minute - int(entry["entered"]))
            accumulated_wait = int(patient.get("total_wait_minutes", 0)) + elapsed
            wait_score = min(accumulated_wait / 180.0, 1.0)
            risk = abandonment_risk(
                patient, accumulated_wait, seat_state == "standing", config["abandonment"]
            )
            return {
                "wait_minutes": float(accumulated_wait),
                "wait_score": float(wait_score),
                "abandonment_risk": float(risk),
                "utility": 0.5 * float(wait_score) + 0.5 * float(risk),
            }

        def plan_key(state: dict[str, Any]):
            loads = state["doctor_loads"].values()
            max_load = max(loads, default=0.0)
            squared_load = sum(value * value for value in loads)
            path = tuple((pid, did) for pid, did, _ in state["plan"])
            return (-len(state["plan"]), -state["utility"], max_load,
                    squared_load, path)

        beam = [{
            "remaining": tuple(queued),
            "free_doctors": set(available_doctors),
            "doctor_loads": dict(doctor_loads),
            "plan": (),
            "utility": 0.0,
            "tree_node_id": root_node_id,
            "tree_path": (),
        }]
        if capture_tree:
            log(minute, "agent_search_started", search_id=search_id,
                policy="beam_batch", beam_width=beam_width,
                search_depth=min(search_depth, max_slots),
                candidate_count=len(queued),
                available_physicians=sorted(available_doctors),
                available_rooms=room_slots, available_nurses=nurse_slots,
                priority_semantics=priority_semantics)
            log(minute, "agent_search_node", search_id=search_id,
                node_id=root_node_id, parent_id=None, depth=0, node_type="root",
                label=f"{len(queued)} pacientes · {len(available_doctors)} médicos",
                retained=True, plan_length=0, cumulative_utility=0.0,
                max_projected_work_minutes=round(max(doctor_loads.values(), default=0.0), 2))
        node_sequence = 0
        for depth in range(1, max_slots + 1):
            expanded = []
            for state in beam:
                pairs = pairs_at_next_rank(state["remaining"], state["free_doctors"])
                if not pairs:
                    expanded.append(state)
                    continue
                for patient_id, doctor_id in pairs:
                    next_remaining = tuple(
                        pid for pid in state["remaining"] if pid != patient_id
                    )
                    next_doctors = set(state["free_doctors"])
                    next_doctors.remove(doctor_id)
                    next_loads = dict(state["doctor_loads"])
                    if (waiting[patient_id]["task"] == "reevaluation"
                            and patients[patient_id].get("_agent_assigned_physician_id") == doctor_id):
                        next_loads[doctor_id] = max(
                            0.0,
                            next_loads[doctor_id]
                            - expected_remaining_reevaluations(
                                int(patients[patient_id]["treatment_failures"])
                            ) * reevaluation_minutes,
                        )
                    next_loads[doctor_id] += expected_job_minutes(
                        patient_id, waiting[patient_id]["task"]
                    )
                    utility_detail = patient_utility_detail(patient_id)
                    utility = utility_detail["utility"]
                    node_sequence += 1
                    node_id = f"{search_id}-d{depth}-n{node_sequence}"
                    expanded.append({
                        "remaining": next_remaining,
                        "free_doctors": next_doctors,
                        "doctor_loads": next_loads,
                        "plan": state["plan"] + ((patient_id, doctor_id, utility),),
                        "utility": state["utility"] + utility,
                        "tree_node_id": node_id,
                        "tree_parent_id": state["tree_node_id"],
                        "tree_path": state["tree_path"] + (node_id,),
                        "tree_action": (patient_id, doctor_id, utility_detail),
                        "tree_depth": depth,
                    })
            if not expanded:
                break
            new_nodes = [state for state in expanded
                         if state.get("tree_depth") == depth]
            if not new_nodes:
                break
            expanded.sort(key=plan_key)
            if capture_tree:
                # Keep every survivor and the four best pruned branches as a
                # readable sample. The level event retains exact full counts.
                for rank, state in enumerate(expanded[:beam_width + 4], start=1):
                    if state.get("tree_depth") != depth:
                        continue
                    patient_id, doctor_id, utility_detail = state["tree_action"]
                    patient = patients[patient_id]
                    task = waiting[patient_id]["task"]
                    doctor = doctor_by_id[doctor_id]
                    utility = utility_detail["utility"]
                    retained = rank <= beam_width
                    max_work = max(state["doctor_loads"].values(), default=0.0)
                    log(minute, "agent_search_node", search_id=search_id,
                        node_id=state["tree_node_id"],
                        parent_id=state["tree_parent_id"], depth=depth,
                        node_type="action", patient_id=patient_id,
                        patient_category=patient["triage_category"], task=task,
                        physician_id=doctor_id, physician_specialty=doctor["specialty"],
                        box_id=doctor.get("box_id"),
                        wait_minutes=round(utility_detail["wait_minutes"], 1),
                        wait_score=round(utility_detail["wait_score"], 4),
                        abandonment_risk=round(utility_detail["abandonment_risk"], 4),
                        action_utility=round(utility, 4),
                        cumulative_utility=round(state["utility"], 4),
                        max_projected_work_minutes=round(max_work, 2),
                        retained=retained, rank=rank,
                        pruned_reason=None if retained else "Fuera del ancho del haz")
                log(minute, "agent_search_level", search_id=search_id,
                    depth=depth, expanded_count=len(new_nodes),
                    retained_count=sum(state.get("tree_depth") == depth
                                       for state in expanded[:beam_width]),
                    pruned_count=max(0, len(new_nodes) - sum(
                        state.get("tree_depth") == depth
                        for state in expanded[:beam_width])),
                    displayed_pruned_count=min(4, sum(
                        state.get("tree_depth") == depth
                        for state in expanded[beam_width:beam_width + 4])))
            beam = expanded[:beam_width]
            if all(not pairs_at_next_rank(state["remaining"], state["free_doctors"])
                   for state in beam):
                break

        completed = [state for state in beam if state["plan"]]
        if not completed:
            if capture_tree:
                log(minute, "agent_search_completed", search_id=search_id,
                    selected_path_node_ids=[], selected_assignments=[],
                    reason="No se encontró una asignación factible.")
            return []
        best = min(completed, key=plan_key)
        selected = [(patient_id, doctor_id, round(utility, 4), search_id)
                    for patient_id, doctor_id, utility in best["plan"]]
        if capture_tree:
            selected_plan = []
            for patient_id, doctor_id, utility in best["plan"]:
                utility_detail = patient_utility_detail(patient_id)
                selected_plan.append({
                    "patient_id": patient_id,
                    "category": patients[patient_id]["triage_category"],
                    "task": waiting[patient_id]["task"],
                    "physician_id": doctor_id,
                    "box_id": doctor_by_id[doctor_id].get("box_id"),
                    "wait_minutes": round(utility_detail["wait_minutes"], 1),
                    "abandonment_risk": round(
                        utility_detail["abandonment_risk"], 4),
                    "utility": round(utility, 4),
                })
            log(minute, "agent_search_completed", search_id=search_id,
                selected_path_node_ids=list(best["tree_path"]),
                selected_assignments=selected_plan,
                reason="Plan factible con prioridad estricta y carga balanceada.")
        return selected

    def dispatch_care(minute: int) -> None:
        nonlocal boxes_free, box_nurses_free, resuscitation_free
        emergency_order = sorted(
            c1_resuscitation_queue,
            key=lambda pid: (c1_resuscitation_queue[pid]["entered"],
                            c1_resuscitation_queue[pid]["sequence"], pid),
        )
        for patient_id in emergency_order:
            if resuscitation_free <= 0:
                break
            if patient_id not in c1_resuscitation_queue:
                continue
            entry = c1_resuscitation_queue[patient_id]
            nurse_source = entry.get("nurse_source")
            physician_id = entry.get("physician_id")
            if nurse_source is None or physician_id is None:
                continue
            bed_id = reserve_resuscitation_bed()
            if bed_id is None:
                continue
            p = patients[patient_id]
            physician = physician_id_by_box[physician_id]
            c1_resuscitation_queue.pop(patient_id)
            p["total_wait_minutes"] += max(0, minute - int(entry["entered"]))
            p["current_queue_entered"] = None
            p["first_consult_start"] = minute
            p["status"] = "in_consult"
            duration = p.get("_agent_initial_service_duration")
            if duration is None:
                duration = _duration(
                    patient_rng(patient_id, "consult_initial"),
                    care["consultation_minutes_by_category"]["C1"], minimum=5)
            care_active.append({
                "finish": minute + duration, "patient_id": patient_id,
                "task": "consult", "resource": "resuscitation",
                "specialty": physician["specialty"],
                "physician_id": physician_id, "box_nurse": False,
                "nurse_source": nurse_source, "home_box": physician["box_id"],
                "home_box_reserved": bool(entry.get("home_box_reserved", False)),
                "resuscitation_bed_id": bed_id,
                "resuscitation_overflow": False,
            })
            log(minute, "called_to_consult", patient_id,
                seat_released=False, resource="resuscitation",
                resuscitation_bed_id=bed_id)
            log(minute, "care_stage_started", patient_id, task="consult",
                specialty=physician["specialty"],
                required_specialty=p["required_specialty"],
                physician_id=physician_id, home_box=physician["box_id"],
                home_box_reserved=bool(entry.get("home_box_reserved", False)),
                patient_moves_to="resuscitation", resource="resuscitation",
                resuscitation_bed_id=bed_id, resuscitation_overflow=False,
                duration_minutes=duration, nurse_source=nurse_source)

        care_waiting = [patient_id for patient_id, entry in waiting.items()
                        if entry["task"] in {"consult", "reevaluation"}]
        physician_led = agent_dispatch_policy in PHYSICIAN_FIRST_WAIT_WEIGHTS
        batch_planned = agent_dispatch_policy == "beam_batch"
        selected_doctors: dict[str, tuple[Any, ...]] = {}
        if physician_led:
            assignments = physician_first_assignments(minute, care_waiting)
            ordered = [patient_id for patient_id, _, _ in assignments]
            selected_doctors = {
                patient_id: (doctor_id, score)
                for patient_id, doctor_id, score in assignments
            }
        elif batch_planned:
            assignments = beam_batch_assignments(minute, care_waiting)
            ordered = [patient_id for patient_id, _, _, _ in assignments]
            selected_doctors = {
                patient_id: (doctor_id, score, search_id)
                for patient_id, doctor_id, score, search_id in assignments
            }
        else:
            ordered = sorted(care_waiting,
                             key=lambda patient_id: care_queue_sort_key(patient_id, minute))
        for patient_id in ordered:
            if patient_id not in waiting:
                continue
            task = waiting[patient_id]["task"]
            p = patients[patient_id]
            # A lower tier must not bypass a waiting higher tier just because
            # its required specialty happens to be free first.
            if priority_semantics == "work_conserving":
                highest_waiting_priority = highest_feasible_care_priority()
                if highest_waiting_priority is None:
                    break
            else:
                highest_waiting_priority = min(
                    care_priority_key(
                        patients[waiting_id]["triage_category"], entry["task"],
                        entry["entered"], entry["sequence"], waiting_id
                    )[0]
                    for waiting_id, entry in waiting.items()
                    if entry["task"] in {"consult", "reevaluation"}
                )
            current_priority = care_priority_key(
                p["triage_category"], task,
                waiting[patient_id]["entered"], waiting[patient_id]["sequence"],
                patient_id,
            )[0]
            if current_priority > highest_waiting_priority:
                break
            required_specialty = p["required_specialty"]
            if task == "consult" and p["triage_category"] == "C1":
                # C1 cases are dispatched exclusively from the emergency queue.
                continue
            if task in {"consult", "reevaluation"}:
                if (available_care_room_slots() <= 0
                        or available_care_nurse_slots() <= 0):
                    continue
                if physician_led or batch_planned:
                    selection = selected_doctors.get(patient_id)
                    if selection is None:
                        continue
                    if batch_planned:
                        physician_id, projected_load_score, assignment_search_id = selection
                    else:
                        physician_id, projected_load_score = selection
                        assignment_search_id = None
                    physician = physician_id_by_box[physician_id]
                    if not physician["available"]:
                        continue
                else:
                    physician, projected_load_score = choose_physician(
                        patient_id, task, minute)
                    if physician is None:
                        continue
                    assignment_search_id = None
                physician_id = physician["physician_id"]
                room_assignment = reserve_care_room(physician)
                if room_assignment is None:
                    continue
                resource, room_id = room_assignment
                nurse_source = reserve_care_nurse(patient_id, minute)
                if nurse_source is None:
                    release_care_room(resource, room_id)
                    continue
            else:
                continue

            chair_state = leave_waiting(patient_id, minute)
            physician["available"] = False

            if task == "consult":
                duration = p.get("_agent_initial_service_duration")
                if duration is None:
                    spec = care["consultation_minutes_by_category"][p["triage_category"]]
                    duration = _duration(patient_rng(patient_id, "consult_initial"), spec, minimum=5)
                if p["first_consult_start"] is None:
                    p["first_consult_start"] = minute
                if p.get("_agent_assigned_physician_id") is None:
                    p["_agent_assigned_physician_id"] = physician_id
                log(minute, "called_to_consult", patient_id,
                    seat_released=chair_state == "seated", resource=resource)
            else:
                durations = p.get("_agent_reevaluation_durations")
                attempt = max(0, int(p.get("treatments_received", 1)) - 1)
                duration = durations[min(attempt, len(durations) - 1)] if durations else None
                if duration is None:
                    duration = _duration(
                        patient_rng(patient_id, f"reevaluation:{attempt}"),
                        care["reevaluation_duration_minutes"], minimum=5)
                log(minute, "called_to_reevaluation", patient_id,
                    seat_released=chair_state == "seated", resource=resource)

            care_active.append({
                "finish": minute + duration, "patient_id": patient_id,
                "task": task, "resource": resource,
                "specialty": physician["specialty"],
                "physician_id": physician_id,
                "box_nurse": resource == "box" and nurse_source == "attention",
                "nurse_source": nurse_source,
                "home_box": physician["box_id"],
                "consultation_box_id": room_id if resource == "box" else None,
                "resuscitation_bed_id": room_id if resource == "resuscitation" else None,
                "home_box_reserved": False,
                "resuscitation_overflow": resource == "resuscitation",
            })
            p["status"] = f"in_{task}"
            log(minute, "care_stage_started", patient_id, task=task,
                specialty=physician["specialty"], required_specialty=required_specialty,
                physician_id=physician_id, home_box=physician["box_id"],
                consultation_box_id=room_id if resource == "box" else None,
                resuscitation_bed_id=room_id if resource == "resuscitation" else None,
                patient_moves_to=room_id if resource == "box" else "resuscitation",
                resource=resource,
                resuscitation_overflow=resource == "resuscitation",
                duration_minutes=duration,
                dispatch_policy=agent_dispatch_policy,
                agent_selection_score=projected_load_score if resource == "box" else None,
                beam_width=beam_width if agent_dispatch_policy in {"beam", "beam_risk", "beam_batch"} else None,
                search_depth=search_depth if agent_dispatch_policy in {"beam", "beam_risk", "beam_batch"} else None,
                agent_search_id=assignment_search_id,
                compatible_specialties=p.get("compatible_specialties", [required_specialty]),
                nurse_source=nurse_source)

    def dispatch_treatments(minute: int) -> None:
        nonlocal box_nurses_free
        treatment_ids = [pid for pid, item in waiting.items()
                         if item["task"] == "treatment"]
        if agent_dispatch_policy in {"resource_ordered", "resource_prealert"}:
            def treatment_queue_key(pid: str):
                entry = waiting[pid]
                category_rank = care_priority_key(
                    patients[pid]["triage_category"], "treatment",
                    entry["entered"], entry["sequence"], pid,
                )[0]
                if agent_dispatch_policy == "resource_prealert":
                    prealerted = bool(entry.get("prealert_confirmed"))
                    return (category_rank, 0 if prealerted else 1,
                            int(entry.get("prealert_minute") or entry["entered"]),
                            entry["entered"], entry["sequence"], pid)
                return (category_rank, entry["entered"], entry["sequence"], pid)
            order = sorted(treatment_ids, key=treatment_queue_key)
        else:
            order = sorted(
                treatment_ids,
                key=lambda pid: (waiting[pid]["entered"], waiting[pid]["sequence"], pid),
            )
        for patient_id in order:
            if available_care_nurse_slots() <= 0 or patient_id not in waiting:
                break
            entry = waiting.pop(patient_id)
            p = patients[patient_id]
            p["total_wait_minutes"] += max(0, minute - int(entry["entered"]))
            chair_before = areas.status(patient_id)[1]
            areas.pause_for_treatment(patient_id, minute)
            p["current_queue_entered"] = None
            p["status"] = "nurse_procedure"
            nurse_source = reserve_care_nurse(patient_id, minute)
            if nurse_source is None:
                waiting[patient_id] = entry
                continue
            nurse_low = int(care["treatment_nurse_minutes"]["minimum"])
            nurse_high = int(care["treatment_nurse_minutes"]["maximum"])
            if nurse_low < 5 or nurse_high > 10 or nurse_low > nurse_high:
                raise ValueError("La atención de enfermería debe quedar entre 5 y 10 minutos.")
            duration = patient_rng(patient_id, f"treatment_nurse:{patients[patient_id]['treatments_received'] + 1}").randint(nurse_low, nurse_high)
            care_active.append({
                "finish": minute + duration, "patient_id": patient_id,
                "task": "treatment_nursing", "resource": "attention_nurse",
                "specialty": None, "box_nurse": False,
                "nurse_source": nurse_source,
            })
            log(minute, "treatment_nurse_procedure_started", patient_id,
                room="c2", chair_state=chair_before,
                duration_minutes=duration, nurse_source=nurse_source,
                treatment_number=p["treatments_received"] + 1,
                prealert_priority=bool(entry.get("prealert_confirmed")))
            if entry.get("prealert_confirmed"):
                p["_agent_treatment_prealert_confirmed"] = False

    for minute in range(max_time + 1):
        hospital_beds_ready = [event for event in hospitalization_active
                               if event["finish"] <= minute]
        hospitalization_active = [event for event in hospitalization_active
                                  if event["finish"] > minute]
        for event in hospital_beds_ready:
            patient_id = event["patient_id"]
            p = patients[patient_id]
            p["status"] = "hospitalized"
            p["terminal_minute"] = minute
            log(minute, "hospitalized", patient_id, reason=event["reason"],
                exit_route="hospital_transfer",
                treatment_failures=p["treatment_failures"])

        for patient_id in arrivals.get(minute, []):
            p = patients[patient_id]
            entry = "main_door" if p["arrival_mode"] == "own_means" else p["arrival_mode"]
            log(minute, "arrived", patient_id, entry_route=entry,
                arrival_mode=p["arrival_mode"], age_group=p["age_group"],
                cause_group=p["deis_cause_group"], uses_prioria=p["uses_prioria"],
                probable_diagnosis_group=p["probable_diagnosis_group"],
                required_specialty=p["required_specialty"],
                adoption_probability=p["prioria_adoption_probability"])
            if p["triage_category"] == "C1":
                route = "resuscitation"
            elif p["uses_prioria"]:
                route = "prioria"
            else:
                route = "admission"
            log(minute, "pre_admission_route_selected", patient_id,
                route=route,
                prioria_adoption_probability=p["prioria_adoption_probability"])
            if route == "resuscitation":
                enter_resuscitation_queue(patient_id, minute, "C1_directo_desde_ingreso")
            elif route == "prioria":
                # PriorIA combines registration and triage; it bypasses admission.
                enter_pretriage_wait(patient_id, minute, "prioria")
            else:
                p["status"] = "admission_queue"
                admission_queue.append(patient_id)

        finished_admission = [e for e in admission_active if e["finish"] <= minute]
        admission_active = [e for e in admission_active if e["finish"] > minute]
        for event in finished_admission:
            admission_free += 1
            patient_id = event["patient_id"]
            p = patients[patient_id]
            p["admission_completed_at"] = minute
            log(minute, "admission_completed", patient_id,
                next_step="human", adoption_probability=p["prioria_adoption_probability"])
            enter_pretriage_wait(patient_id, minute, "human")

        finished_triage = [e for e in triage_active if e["finish"] <= minute]
        triage_active = [e for e in triage_active if e["finish"] > minute]
        for event in finished_triage:
            triage_busy_nurses -= 1
            if event.get("nurse_source") == "attention_float":
                triage_attention_float_busy -= 1
                box_nurses_free += 1
            if event["mode"] == "prioria":
                prioria_busy -= 1
                cabin_id = event.get("cabin_id")
                if cabin_id and prioria_cabins_in_use.get(cabin_id) == event["patient_id"]:
                    del prioria_cabins_in_use[cabin_id]
            else:
                human_triage_busy -= 1
            patient_id = event["patient_id"]
            patients[patient_id]["triage_completed_at"] = minute
            enter_clinical_wait(patient_id, minute, "consult")
            log(minute, "triage_completed", patient_id, mode=event["mode"],
                category=patients[patient_id]["triage_category"],
                destination=patients[patient_id]["last_room"],
                cabin_id=event.get("cabin_id"))
            if (agent_dispatch_policy == "resource_prealert"
                    and patients[patient_id].get("_agent_predicted_treatment_need")):
                patients[patient_id]["_agent_treatment_prealert_minute"] = minute
                log(minute, "treatment_resource_prealert_created", patient_id,
                    resource="nurse_treatment", provisional=True,
                    blocks_resource=False,
                    prediction_sensitivity=patients[patient_id].get(
                        "_agent_treatment_prediction_sensitivity"),
                    prediction_specificity=patients[patient_id].get(
                        "_agent_treatment_prediction_specificity"))

        finished_care = [e for e in care_active if e["finish"] <= minute]
        care_active = [e for e in care_active if e["finish"] > minute]
        for event in finished_care:
            complete_care(event, minute)

        dispatch_admission(minute)
        dispatch_triage(minute)
        assign_c1_nurses(minute)
        assign_c1_doctors(minute)
        update_triage_float_controller(minute)
        dispatch_care(minute)
        dispatch_treatments(minute)

        for room_name, room in (("c2", areas.c2), ("general", areas.general)):
            for patient_id, risk in room.abandonment_candidates(
                    minute, abandonment_risk, config["abandonment"]):
                if patient_id in pretriage_waiting:
                    was_standing = room.status(patient_id) == "standing"
                    leave_pretriage(patient_id, minute, remove_from_triage_queue=True)
                elif patient_id in waiting:
                    was_standing = room.status(patient_id) == "standing"
                    leave_waiting(patient_id, minute)
                else:
                    continue
                finish_patient(patient_id, minute, "abandoned", "umbral_de_abandono")
                log(minute, "abandonment_risk_crossed", patient_id,
                    room=room_name, risk=round(risk, 5), standing=was_standing)

        record_occupancy(minute)
        attention_nurse_busy_history.append(
            max(0, int(resources.get("box_nurses", 0)) - box_nurses_free)
        )
        if all(p["status"] in TERMINAL for p in patients.values()):
            break
    else:
        for p in patients.values():
            if p["status"] not in TERMINAL:
                p["status"] = "unresolved"
                p["terminal_minute"] = max_time

    standing_patient_minutes = sum(row[0] + row[1] for row in occupancy_snapshots.values())
    chair_occupied_minutes_general = sum(row[2] for row in occupancy_snapshots.values())
    chair_occupied_minutes_c2 = sum(row[3] for row in occupancy_snapshots.values())
    measured_patients = [patients[p["patient_id"]] for p in observed_profiles]
    statuses = [p["status"] for p in measured_patients]
    finished = [p for p in measured_patients
                if p["status"] in {"discharged", "hospitalized"}]
    total_waits = [p["total_wait_minutes"] for p in measured_patients]
    arrival_to_triage = [p["triage_completed_at"] - p["arrival_minute"]
                         for p in measured_patients if p["triage_completed_at"] is not None]
    arrival_to_consult = [p["first_consult_start"] - p["arrival_minute"]
                          for p in measured_patients if p["first_consult_start"] is not None]
    category_counts = {f"C{i}": sum(p["triage_category"] == f"C{i}"
                                    for p in measured_patients) for i in range(1, 6)}
    summary = {
        "scenario_id": config.get("scenario_id", "v2"),
        "seed": int(config["seed"]),
        "base_daily_patients": int(config["daily_patients"]),
        "demand_multiplier": float(config.get("arrival", {}).get("demand_multiplier", 1.0)),
        "generated": len(observed_profiles),
        "discharged": statuses.count("discharged"),
        "hospitalized": statuses.count("hospitalized"),
        "abandoned": statuses.count("abandoned"),
        "discharge_rate": round(statuses.count("discharged") / len(statuses), 4),
        "hospitalization_rate": round(statuses.count("hospitalized") / len(statuses), 4),
        "abandonment_rate": round(statuses.count("abandoned") / len(statuses), 4),
        "unresolved": statuses.count("unresolved"),
        "triage_category_counts": category_counts,
        "physicians_active": len(physicians),
        "consultation_boxes": configured_boxes,
        "dynamic_box_assignment": dynamic_box_assignment,
        "resuscitation_beds": len(resuscitation_bed_ids),
        "resuscitation_overflow_mode": resuscitation_overflow_mode,
        "physician_box_assignments": [
            {"physician_id": physician["physician_id"],
             "specialty": physician["specialty"],
             "box_id": physician["box_id"]}
            for physician in physicians
        ],
        "prioria_users": sum(bool(p["uses_prioria"]) for p in measured_patients),
        "prioria_users_by_age": {
            group: sum(bool(p["uses_prioria"]) and p["age_group"] == group
                       for p in measured_patients)
            for group in ("adult_young", "adult_middle", "adult_older")
        },
        "arrival_mode_counts": {mode: sum(p["arrival_mode"] == mode
                                            for p in measured_patients)
                                for mode in ("own_means", "ambulance", "police")},
        "treatments_started": sum(r["event"] == "treatment_observation_started"
                                   and r.get("patient_id") in observed_ids for r in trace),
        "treatment_failures": sum(r["event"] == "treatment_failed"
                                  and r.get("patient_id") in observed_ids for r in trace),
        "mean_total_wait_minutes": round(sum(total_waits) / len(total_waits), 2) if total_waits else 0,
        "mean_arrival_to_triage_minutes": round(
            sum(arrival_to_triage) / len(arrival_to_triage), 2
        ) if arrival_to_triage else None,
        "mean_arrival_to_first_consult_minutes": round(
            sum(arrival_to_consult) / len(arrival_to_consult), 2
        ) if arrival_to_consult else None,
        "mean_time_to_terminal_minutes": round(
            sum(int(p["terminal_minute"] or 0) - p["arrival_minute"] for p in finished) / len(finished), 2
        ) if finished else None,
        "standing_patient_minutes": standing_patient_minutes,
        "chair_occupied_minutes_general": chair_occupied_minutes_general,
        "chair_occupied_minutes_c2": chair_occupied_minutes_c2,
        "max_general_waiting_chair_occupancy": max_general_chairs,
        "max_c2_waiting_chair_occupancy": max_c2_chairs,
        "max_general_room_population": max_general_population,
        "max_c2_room_population": max_c2_population,
        "max_general_standing": max_standing_general,
        "max_c2_standing": max_standing_c2,
        "spatial_movement_reference": {
            "speed_px_per_second": movement_model.speed_px_per_second,
            "speed_calibration": movement_model.calibration_summary(),
            "route_count": len(route_estimates),
            "distance_method": "orthogonal Manhattan distance between listed waypoint cell centers",
            "reference_route_estimates": route_estimates,
            "travel_time_applied_to_event_clock": False,
        },
        "last_event_minute": max((r["minute"] for r in trace), default=0),
        "metadata": config.get("metadata", {}),
    }
    patient_rows = [{**{k: p[k] for k in (
        "patient_id", "arrival_minute", "age", "age_group", "arrival_mode",
        "prioria_adoption_probability", "uses_prioria", "triage_category",
        "deis_cause_group", "probable_diagnosis_group", "required_specialty",
        "chief_complaint", "heart_rate", "respiratory_rate",
        "temperature_c", "spo2_pct", "systolic_bp", "diastolic_bp", "status",
        "total_wait_minutes", "first_consult_start", "terminal_minute",
        "treatments_received", "treatment_failures", "stages_completed",
    )}, "operational_state": (
        "esperando_reevaluacion" if p["status"] == "waiting_reevaluation"
        else "atendido" if p["first_consult_start"] is not None
        or p["stages_completed"] > 0
        else "categorizado" if p["triage_completed_at"] is not None
        else "no_atendido")}
        for p in patients.values()]
    return summary, trace + [{"event": "patient_summary", **row} for row in patient_rows]


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--output-dir", type=Path, default=Path("outputs/v2"))
    args = parser.parse_args()
    config = json.loads(args.config.read_text(encoding="utf-8"))
    metadata = config.get("metadata", {})
    if metadata.get("deis_values_verified") is not True and metadata.get("test_fixture") is not True:
        raise SystemExit("La configuración debe usar distribuciones DEIS verificadas o declararse como fixture de prueba.")
    summary, trace = simulate_day(config)
    args.output_dir.mkdir(parents=True, exist_ok=True)
    (args.output_dir / "summary.json").write_text(
        json.dumps(summary, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    with (args.output_dir / "trace.jsonl").open("w", encoding="utf-8") as stream:
        for row in trace:
            stream.write(json.dumps(row, ensure_ascii=False) + "\n")
    patient_rows = [row for row in trace if row.get("event") == "patient_summary"]
    if patient_rows:
        with (args.output_dir / "patients.csv").open("w", encoding="utf-8", newline="") as stream:
            writer = csv.DictWriter(stream, fieldnames=list(patient_rows[0]))
            writer.writeheader()
            writer.writerows(patient_rows)
    print(json.dumps(summary, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
