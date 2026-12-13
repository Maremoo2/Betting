"""Deliver reviewed originals to the existing Collector model admission gate."""

import base64
import binascii
import json
from datetime import datetime, timedelta
from pathlib import Path

from .admission_originals import verified_original
from .cloud_run003_model import IndependentScratchEvidence
from .horse_identity import AttestedHorseIdentity, ModelIdentityEvidence
from .providers.atg import AtgClient
from .shadow import ShadowPolicy

MAX_BUNDLE_BYTES = 16 * 1024 * 1024


def _original(entry, role, now, cutoff):
    uri, digest = entry["uri"], entry["sha256"]
    observed = datetime.fromisoformat(entry["observed_at_utc"])
    if observed.utcoffset() != timedelta(0) or observed >= cutoff or observed > now:
        raise ValueError("ADMISSION_INGRESS_ORIGINAL_TIME_INVALID")
    raw = base64.b64decode(entry["body_b64"], validate=True)
    document = verified_original(role, uri, digest, observed, raw, now)
    if document is None:
        raise ValueError("ADMISSION_INGRESS_ORIGINAL_UNVERIFIED")
    return (uri, digest, observed, raw), document


def load_reviewed_evidence(path: Path, store, imported, *, now: datetime):
    """A bundle carries bytes and locators. Repository-pinned review grants trust."""
    with path.open("rb") as stream:
        body = stream.read(MAX_BUNDLE_BYTES + 1)
    if len(body) > MAX_BUNDLE_BYTES:
        raise ValueError("ADMISSION_INGRESS_BUNDLE_TOO_LARGE")
    selected = {entry["race_id"] for entry in imported if entry.get("source_ready") is True}
    identities, scratches = {}, {}
    try:
        bundle = json.loads(body)
        if bundle["schema"] != "REVIEWED_MODEL_EVIDENCE_BUNDLE_V1" or not isinstance(bundle["races"], list):
            raise ValueError("ADMISSION_INGRESS_SCHEMA_INVALID")
        seen = set()
        for entry in bundle["races"]:
            race_id = entry["race_id"]
            if race_id not in selected or race_id in seen:
                raise ValueError("ADMISSION_INGRESS_RACE_SCOPE_CONFLICT")
            seen.add(race_id)
            start = datetime.fromisoformat(store.get_race(race_id)["start_time_utc"])
            cutoff = start - timedelta(minutes=ShadowPolicy().target_minutes_to_start)
            if now >= cutoff:
                raise ValueError("ADMISSION_INGRESS_RACE_CUTOFF_PASSED")
            if entry.get("scratch") is not None:
                meta, document = _original(entry["scratch"], "INDEPENDENT_SCRATCH", now, cutoff)
                uri, digest, observed, raw = meta
                scratch = IndependentScratchEvidence(
                    race_id, tuple((sid, flag) for sid, flag in document["roster"]), observed, digest, uri, raw,
                )
                if not scratch.is_usable(race_id, now):
                    raise ValueError("ADMISSION_INGRESS_SCRATCH_BINDING_INVALID")
                scratches[race_id] = scratch
            if not isinstance(entry["identities"], list):
                raise TypeError("ADMISSION_INGRESS_SCHEMA_INVALID")
            for pair in entry["identities"]:
                registry, doc = _original(pair["registry"], "REGISTRY_BINDING", now, cutoff)
                history, history_doc = _original(pair["history"], "ATG_HISTORY", now, cutoff)
                races = history_doc.get("races")
                if (not isinstance(races, list) or len(races) != 1
                        or AtgClient._parse_time(races[0].get("startTime")) != start):
                    raise ValueError("ADMISSION_INGRESS_ATG_START_CONFLICT")
                key = race_id, doc["selection_id"]
                if doc["race_id"] != race_id or key in identities or doc["history_original_sha256"] != history[1]:
                    raise ValueError("ADMISSION_INGRESS_IDENTITY_BINDING_CONFLICT")
                uri, digest, observed, raw = registry
                history_uri, history_digest, history_observed, history_raw = history
                identities[key] = ModelIdentityEvidence(
                    AttestedHorseIdentity(*key, doc["horse_id"], doc["source"], doc["source_version"]),
                    observed, uri, digest, doc["atg_horse_id"], doc["snapshot_id"], history_uri,
                    history_digest, history_observed, raw, history_raw,
                )
    except (AttributeError, KeyError, TypeError, binascii.Error, json.JSONDecodeError) as exc:
        raise ValueError("ADMISSION_INGRESS_BUNDLE_INVALID") from exc
    return {"identity_evidence": tuple(identities.values()), "scratch_evidence": tuple(scratches.values())}
