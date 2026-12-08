"""Build one opt-in quota handoff through the regular P4 transfer contract."""
import hashlib
import json
import math
import re

from pult_budget import freeze_exhausted_source

HASH = re.compile(r"[0-9a-f]{64}\Z")
REQUIRED = ("cli", "auth", "guard", "memory", "quota", "delivery")


def target_from_control(groups, grant, project, now):
    """A fresh, project-scoped participant receipt supplies the eligible destination."""
    for group in groups:
        if (not group.get("online") or group.get("executor") != grant.get("to_executor")
                or group.get("host") != grant.get("to_host")):
            continue
        at = group.get("observed_at")
        if not isinstance(at, (int, float)) or not 0 <= now - at < 300:
            continue
        for row in group.get("participants", []):
            if (row.get("participant_id") != grant.get("participant_id")
                    or row.get("provider") != grant.get("target_provider")
                    or row.get("availability") != "enabled" or project not in row.get("projects", [])):
                continue
            components = row.get("components", {})
            if all(components.get(name, {}).get("status") == "reported_verified"
                   and (components[name].get("valid_until") or 0) > now for name in REQUIRED):
                return row["provider"]
    return None


def proposal(run, grant, stop, release, target, *, now):
    """Read only a verified, spent-preserving exit and produce an idempotent P4 request."""
    if not grant or grant.get("enabled") is not True or grant.get("from_run") != run["id"]:
        return None
    if run.get("resume_of") is not None or stop.get("code") != "provider_exhausted":
        return None
    if release.get("safe") is not True or target != grant.get("target_provider"):
        return None
    source = stop.get("provider")
    if source != grant.get("source_provider") or source == target:
        return None
    anchor = grant.get("decision_sha")
    package = grant.get("sha256")
    if not isinstance(anchor, str) or not HASH.fullmatch(anchor) or release.get("decision_sha") != anchor:
        return None
    if not isinstance(package, str) or not HASH.fullmatch(package):
        return None
    if not release.get("no_deadline") and not (release.get("deadline") or 0) > now:
        return None
    observation = stop.get("observation") or {}
    total = run.get("budget")
    spent = release.get("spent")
    if total is None or spent is None or not math.isclose(observation.get("spent", -1), spent, abs_tol=1e-9):
        return None
    before = freeze_exhausted_source(observation, source, total, now)
    if not 0 <= before["spent"] < total:
        return None
    if target in ({row["provider"] for row in before["windows"].values()}
                  | {row["provider"] for row in before["archived_accounts"].values()}):
        return None
    profile = {key: grant.get(key) for key in ("participant_id", "model", "effort")}
    profile["provider"] = target
    if not profile["participant_id"] or not profile["model"] or not isinstance(profile["effort"], str):
        return None
    identity = json.dumps([run["id"], anchor, package, grant["to_executor"], grant["to_host"]],
                          ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return {
        "kind": "handoff", "operation_id": "quota-" + hashlib.sha256(identity).hexdigest()[:40],
        "from_run": run["id"], "to_executor": grant["to_executor"], "to_host": grant["to_host"],
        "task_version": grant["task_version"], "file_id": grant["file_id"], "sha256": package,
        "target_profile": profile,
        "reason": "Исчерпан подтверждённый ресурс " + source + ". Общий расход " +
                  f"{before['spent']:g} из {total:g}% условной недели.",
    }
