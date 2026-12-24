"""Strict versioned audio directory and dual-attachment validation."""

import json
import re
from dataclasses import asdict

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.type_def.audio_evidence import attachment_key, checked_id, original_key


def require(condition, message):
    if not condition:
        raise ValidationError("invalid audio evidence: " + message)


def digest(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def text(value):
    return isinstance(value, str) and bool(value.strip())


def span(value, duration):
    require(isinstance(value, dict), "span object")
    a, b = value.get("start_ms"), value.get("end_ms")
    require(type(a) is int and type(b) is int and 0 <= a < b <= duration, "time range")


def validate_attachment(value, *, transcript=None, max_items=32):
    require(isinstance(value, dict), "attachment object")
    require(
        type(value.get("schema_version")) is int and value["schema_version"] == 1,
        "unsupported schema_version",
    )
    for key in ("asset_id", "analysis_id"):
        checked_id(value.get(key))
    kind = value.get("record_type")
    if kind == "audio_transcript":
        timeline = value.get("timeline", {})
        duration = timeline.get("duration_ms")
        require(type(duration) is int and duration > 0, "duration")
        require(
            timeline.get("unit") == "ms" and timeline.get("origin") == "original_audio_start",
            "timeline",
        )
        precision = timeline.get("time_precision_ms")
        require(type(precision) is int and precision > 0, "time precision")
        coverage = value.get("coverage", {})
        require(coverage.get("state") in {"completed", "partial"}, "coverage state")
        for key in ("processed_ranges", "failed_ranges"):
            require(isinstance(coverage.get(key), list), "coverage ranges")
            for pair in coverage[key]:
                require(isinstance(pair, list) and len(pair) == 2, "range pair")
                span(dict(start_ms=pair[0], end_ms=pair[1]), duration)
        if coverage["state"] == "completed":
            require(
                coverage["failed_ranges"] == [] and coverage["processed_ranges"] == [[0, duration]],
                "complete coverage",
            )
        else:
            require(bool(coverage["failed_ranges"]), "partial coverage requires gaps")
        require(isinstance(value.get("utterances"), list), "utterances")
        ids = set()
        for utterance in value["utterances"]:
            span(utterance, duration)
            uid = checked_id(utterance.get("utterance_id"))
            require(uid not in ids and text(utterance.get("text")), "utterance identity/text")
            ids.add(uid)
            require(utterance.get("speaker_id") is None or text(utterance["speaker_id"]), "speaker")
        require(isinstance(value.get("raw_asr"), list), "raw ASR")
        require(isinstance(value.get("sound_events"), list), "sound events")
    elif kind == "audio_semantics":
        require(
            text(value.get("transcript_ref")) and digest(value.get("transcript_sha256")),
            "transcript binding",
        )
        items = value.get("items")
        require(isinstance(items, list) and len(items) <= max_items, "items budget")
        ids = set()
        for item in items:
            require(isinstance(item, dict), "item")
            uid = checked_id(item.get("audio_item_id"))
            require(uid not in ids and text(item.get("content")), "item identity/content")
            ids.add(uid)
            spans = item.get("evidence_spans")
            require(isinstance(spans, list) and bool(spans), "item evidence")
            for evidence in spans:
                require(isinstance(evidence, dict), "evidence object")
                refs = evidence.get("utterance_ids")
                require(isinstance(refs, list) and bool(refs), "utterance references")
                if transcript is not None:
                    require(
                        all(value[k] == transcript[k] for k in ("asset_id", "analysis_id")),
                        "transcript identity",
                    )
                    span(evidence, transcript["timeline"]["duration_ms"])
                    utterances = {u["utterance_id"]: u for u in transcript["utterances"]}
                    require(all(r in utterances for r in refs), "unknown utterance")
                    require(
                        all(
                            evidence["start_ms"] <= utterances[r]["start_ms"]
                            and evidence["end_ms"] >= utterances[r]["end_ms"]
                            for r in refs
                        ),
                        "evidence must include referenced utterances",
                    )
                    require(
                        not any(
                            evidence["start_ms"] < end and evidence["end_ms"] > start
                            for start, end in transcript["coverage"]["failed_ranges"]
                        ),
                        "evidence crosses failed ASR coverage",
                    )
    else:
        raise ValidationError("unsupported audio attachment record_type")
    return value


def validate(value, scope):
    require(isinstance(value, dict), "record object")
    require(
        type(value.get("schema_version")) is int and value["schema_version"] == 1,
        "unsupported schema_version",
    )
    require(value.get("scope") == asdict(scope), "scope mismatch")
    checked_id(value.get("asset_id"))
    kind = value.get("record_type")
    if kind == "audio_asset":
        require(value.get("state") in {"available", "access_closed"}, "asset state")
        require(digest(value.get("sha256")), "asset digest")
        for key in ("byte_size", "duration_ms", "sample_rate_hz", "channels"):
            require(type(value.get(key)) is int and value[key] > 0, key)
        require(
            "original_ref" in value
            and (value["original_ref"] is None or text(value["original_ref"])),
            "original reference",
        )
        for key in ("source_ref", "mime_type", "container", "codec", "created_at"):
            require(text(value.get(key)), key)
    elif kind == "audio_analysis":
        checked_id(value.get("analysis_id"))
        state = value.get("analysis_state")
        require(state in {"reserved", "transcript_ready", "completed", "partial"}, "analysis state")
        for prefix in ("transcript", "semantic"):
            ref, sha = value.get(prefix + "_ref"), value.get(prefix + "_sha256")
            require((ref is None and sha is None) or (text(ref) and digest(sha)), "reference pair")
        require(
            state != "reserved"
            or (value.get("transcript_ref") is None and value.get("semantic_ref") is None),
            "reserved references",
        )
        require(state == "reserved" or text(value.get("transcript_ref")), "transcript required")
        require(
            state not in {"completed", "partial"} or text(value.get("semantic_ref")),
            "semantics required",
        )
        require(
            state != "transcript_ready" or value.get("semantic_ref") is None,
            "transcript_ready cannot have semantics",
        )
    elif kind == "audio_ingest_ledger":
        checked_id(value.get("payload_id"))
        prep = value.get("preparation", {})
        require(prep.get("phase") in {"reserved", "file_verified", "asset_published"}, "phase")
        require(text(prep.get("operation_token")) and digest(prep.get("sha256")), "preparation")
        require(isinstance(prep.get('retain_original', True), bool), "retention policy")
        require(
            prep.get("fs_key") == original_key(value["asset_id"], prep["operation_token"]),
            "original key",
        )
        require(type(prep.get("byte_size")) is int and prep["byte_size"] > 0, "original size")
        require(text(value.get("source_ref")), "source reference")
        require(
            isinstance(value.get("items"), list) and isinstance(value.get("history"), list),
            "items/history",
        )
        if value.get("analysis_id") is not None:
            checked_id(value["analysis_id"])
            require(prep["phase"] == "asset_published", "analysis before asset")
            pub = value.get("analysis_publication")
            require(isinstance(pub, dict) and text(pub.get("operation_token")), "publication token")
            for prefix, filename in (("transcript", "transcript"), ("semantic", "semantics")):
                require(
                    pub.get(prefix + "_key")
                    == attachment_key(value["asset_id"], value["analysis_id"], filename),
                    "fixed publication key",
                )
                sha, ref = pub.get(prefix + "_sha256"), pub.get(prefix + "_ref")
                require(sha is None or digest(sha), "publication digest")
                require(ref is None or (text(ref) and digest(sha)), "publication reference")
                if sha is not None:
                    require(
                        type(pub.get(prefix + "_byte_size")) is int
                        and pub[prefix + "_byte_size"] > 0,
                        "publication size",
                    )
            require(
                not pub.get("semantic_sha256") or pub.get("transcript_ref"),
                "semantics before transcript",
            )
        ids, units = set(), set()
        for item in value["items"]:
            require(value.get("analysis_id") is not None, "items before analysis")
            require(
                value["analysis_publication"].get("semantic_sha256") is not None,
                "items before semantic reservation",
            )
            uid, unit = checked_id(item.get("audio_item_id")), checked_id(item.get("unit_id"))
            require(uid not in ids and unit not in units, "duplicate reservation")
            ids.add(uid)
            units.add(unit)
            require(item.get("commit_state") in {"pending", "committed"}, "commit state")
            require(
                item.get("index_state") in {"pending", "repair_required", "ready"}, "index state"
            )
            require(
                item["commit_state"] == "committed" or item["index_state"] == "pending",
                "index ready before commit",
            )
    else:
        raise ValidationError("unsupported audio record_type")
    return value


def encode(value):
    try:
        return json.dumps(
            value, ensure_ascii=False, sort_keys=True, allow_nan=False, separators=(",", ":")
        ).encode("utf-8")
    except (TypeError, ValueError) as exc:
        raise ValidationError("invalid audio JSON") from exc


def dumps(value, scope):
    return encode(validate(value, scope))


def loads(raw, scope):
    try:
        value = json.loads(raw)
    except (TypeError, ValueError) as exc:
        raise ValidationError("corrupt audio evidence") from exc
    return validate(value, scope)
