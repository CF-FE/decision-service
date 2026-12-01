import json
from collections import defaultdict
from datetime import datetime
from statistics import median


def _latest_observation(registrations, kind, fields, *, artifact_version=None):
    events = defaultdict(list)
    for registration in registrations:
        observation = registration[kind]
        if observation is not None and (artifact_version is None
                                        or observation["artifact_version"] == artifact_version):
            events[observation["event_id"]].append(observation)

    candidates = []
    for revisions in events.values():
        latest = max(item["revision"] for item in revisions)
        candidates.extend(item for item in revisions if item["revision"] == latest)
    if not candidates:
        return None
    latest_at = max(item["observed_at"] for item in candidates)
    values = {tuple(item[field] for field in fields) for item in candidates
              if item["observed_at"] == latest_at}
    return next(iter(values)) if len(values) == 1 else None


def _ratio(numerator, denominator):
    return {"numerator": numerator, "denominator": denominator,
            "rate": numerator / denominator if denominator else None}


def summarize(rows, start, end):
    units = defaultdict(list)
    for row in rows:
        units[row["root_registration_id"]].append(json.loads(row["body"]))

    groups = {}
    for registrations in units.values():
        registrations.sort(key=lambda entry: (entry["registered_at"],
                                                entry["previous_registration_id"] is not None,
                                                entry["registration_id"]))
        first = next(entry for entry in registrations if entry["previous_registration_id"] is None)
        # Use the first registration that carries the stable node. Its current
        # revision may correct the occurrence time; later arrivals are not clocks.
        reached = next((entry["node"]["reached_at"] for entry in registrations
                        if entry["node"]["reached_at"] is not None), None)
        if not start <= (reached or first["registered_at"]) < end:
            continue

        key = (first["scene_id"], first["goal"]["goal_id"])
        group = groups.setdefault(key, {
            "due": 0, "known": 0, "met": 0, "unknown_node": 0, "commits": set(),
            "selection": {"recommended": 0, "other": 0, "unknown": 0}, "durations": [],
        })
        group["commits"].update(entry["rule"]["commit"] for entry in registrations)
        if reached is None:
            group["unknown_node"] += 1
            continue

        group["due"] += 1
        application = _latest_observation(
            registrations, "application", ("selection", "effective_candidate_id", "artifact_version")
        )
        result = _latest_observation(
            registrations, "result", ("outcome", "observed_at", "artifact_version"),
            artifact_version=application[2] if application and application[0] != "unknown" else None,
        )
        if result and result[0] in ("met", "not_met") and result[1] >= reached:
            group["known"] += 1
            group["met"] += result[0] == "met"
        group["selection"][application[0] if application else "unknown"] += 1

        measured = [entry for entry in registrations if entry["first_effective_action"]]
        if measured:
            first_action = min(measured, key=lambda entry: entry["first_effective_action"]["occurred_at"])
            action_time = datetime.fromisoformat(first_action["first_effective_action"]["occurred_at"])
            ready_time = datetime.fromisoformat(first_action["evidence_ready_at"])
            group["durations"].append((action_time - ready_time).total_seconds())

    return [
        {
            "scene_id": scene_id, "goal_id": goal_id, "rule_commits": sorted(group["commits"]),
            "due": group["due"], "pending": group["due"] - group["known"],
            "unknown_node": group["unknown_node"],
            "target_attainment": _ratio(group["met"], group["known"]),
            "result_coverage": _ratio(group["known"], group["due"]),
            "selection": group["selection"],
            "efficiency": {"sample_count": len(group["durations"]),
                           "median_seconds": median(group["durations"]) if group["durations"] else None},
        }
        for (scene_id, goal_id), group in sorted(groups.items())
    ]
