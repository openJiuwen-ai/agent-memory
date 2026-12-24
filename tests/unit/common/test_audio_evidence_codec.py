"""Audio time/schema invariants without model services."""

import pytest

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.type_def.audio_evidence import attachment_key, checked_id
from jiuwen_memory.common.type_def.audio_evidence_codec import validate_attachment

pytestmark = pytest.mark.unit


def transcript():
    return dict(
        record_type="audio_transcript",
        schema_version=1,
        asset_id="asset",
        analysis_id="v1",
        timeline=dict(
            unit="ms", origin="original_audio_start", duration_ms=10000, time_precision_ms=1000
        ),
        coverage=dict(state="completed", processed_ranges=[[0, 10000]], failed_ranges=[]),
        utterances=[
            dict(utterance_id="a", start_ms=0, end_ms=3000, text="提议", speaker_id=None),
            dict(utterance_id="b", start_ms=2000, end_ms=4000, text="不同意", speaker_id=None),
        ],
        sound_events=[],
        raw_asr=[],
    )


def semantics():
    return dict(
        record_type="audio_semantics",
        schema_version=1,
        asset_id="asset",
        analysis_id="v1",
        transcript_ref="managed",
        transcript_sha256="a" * 64,
        items=[
            dict(
                audio_item_id="i",
                content="提议遭反对",
                evidence_spans=[dict(start_ms=0, end_ms=4000, utterance_ids=["a", "b"])],
            )
        ],
    )


def test_overlap_and_same_version_evidence_are_valid():
    assert validate_attachment(transcript())["utterances"][1]["start_ms"] == 2000
    assert validate_attachment(semantics(), transcript=transcript())["items"]
    assert attachment_key("asset", "v1", "transcript") != attachment_key("asset", "v1", "semantics")


@pytest.mark.parametrize(
    "mutation",
    [
        lambda v: v.update(schema_version=True),
        lambda v: v.update(schema_version=99),
        lambda v: v["utterances"][0].update(start_ms=-1),
        lambda v: v["utterances"][0].update(end_ms=11000),
        lambda v: v["utterances"][1].update(utterance_id="a"),
        lambda v: v["coverage"].update(failed_ranges=[[4000, 5000]]),
    ],
)
def test_corrupt_transcript_rejected(mutation):
    value = transcript()
    mutation(value)
    with pytest.raises(ValidationError):
        validate_attachment(value)


def test_semantics_reject_unknown_utterances_and_gaps():
    value = semantics()
    value["items"][0]["evidence_spans"][0]["utterance_ids"] = ["missing"]
    with pytest.raises(ValidationError):
        validate_attachment(value, transcript=transcript())
    value = transcript()
    value["coverage"] = dict(
        state="partial", processed_ranges=[[0, 2000], [3000, 10000]], failed_ranges=[[2000, 3000]]
    )
    with pytest.raises(ValidationError):
        validate_attachment(semantics(), transcript=value)


@pytest.mark.parametrize("value", ["..", ".", "../escape", "a/b", "", None])
def test_audio_ids_cannot_escape_keys(value):
    with pytest.raises(ValidationError):
        checked_id(value)
