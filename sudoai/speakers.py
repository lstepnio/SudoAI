"""Conservative source attribution; a device track is not a person's identity.

SpeakerIdentityStatus adapted from BasedHardware/omi, MIT, pinned revision
01363aa14f50338464e491c6214038ed9eac3d4d. See sudoai/OMI-LICENSE.txt.
No voice embeddings or reusable biometric profiles are created.
"""

import re
from difflib import SequenceMatcher
from enum import Enum

WORDS = re.compile(r"[^\W_]+(?:['’][^\W_]+)*")
NUMBER_WORDS = {
    word: str(value)
    for value, word in enumerate(
        "zero one two three four five six seven eight nine ten eleven twelve thirteen fourteen fifteen sixteen seventeen eighteen nineteen".split()
    )
}


def word_key(word):
    folded = word.casefold()
    return NUMBER_WORDS.get(folded, folded)


def shared_cut(boundary, positions, raw, words):
    offset = positions.get(boundary)
    if offset is None or offset == 0 or positions.get(boundary - 1) != offset - 1:
        return None
    # Include nearby context so a repeated phrase cannot move a speaker change.
    left = 2 if positions.get(boundary - 2) == offset - 2 else 1
    right = 2 if positions.get(boundary + 1) == offset + 1 else 1
    anchor = raw[boundary - left : boundary + right]
    if any(
        sum(source[i : i + len(anchor)] == anchor for i in range(len(source))) != 1
        for source in (raw, words)
    ):
        return None
    return offset


def reconcile_speaker_text(text, segments):
    """Align speaker changes. Merge sentence breaks the models disagree on."""
    if not segments:
        return segments
    matches = list(WORDS.finditer(text))
    words = [word_key(match[0]) for match in matches]
    raw = []
    boundaries = []
    for segment in segments:
        tokens = [word_key(word) for word in WORDS.findall(segment["text"])]
        if not tokens:
            return segments
        raw.extend(tokens)
        boundaries.append(len(raw))
    if not words or max(len(raw), len(words)) > 512:
        return segments
    aligned = SequenceMatcher(None, raw, words, autojunk=False)
    if aligned.ratio() < 0.6:
        return segments
    positions = {
        block.a + i: block.b + i
        for block in aligned.get_matching_blocks()
        for i in range(block.size)
    }
    cuts = [0]
    turns = [segments[0]]
    for boundary, following in zip(boundaries[:-1], segments[1:], strict=True):
        offset = shared_cut(boundary, positions, raw, words)
        previous = turns[-1]
        if offset is not None:
            cuts.append(matches[offset].start())
            turns.append(following)
        elif (
            previous["label"]
            and previous["end_ms"] <= following["start_ms"]
            and all(
                previous[key] == following[key]
                for key in ("label", "source", "identity_status", "speaker_scope")
            )
        ):
            # An uncertain break within the same voice needs no word attribution.
            turns[-1] = {**previous, "end_ms": following["end_ms"]}
        else:
            return segments
    cuts.append(len(text))
    return [
        {
            **segment,
            "text": text[start:end].strip(),
            "text_source": "speech_transcription",
        }
        for segment, start, end in zip(turns, cuts[:-1], cuts[1:], strict=True)
    ]


class SpeakerIdentityStatus(str, Enum):
    unknown = "unknown"
    user = "user"
    not_user = "not_user"
    no_match = "no_match"
    ambiguous = "ambiguous"


def source_speaker(track):
    return {
        "label": {
            "mic": "Microphone",
            "system": "Application audio",
            "omi": "Omi audio",
        }.get(track, "Audio"),
        "source": "capture_track",
        "identity_status": SpeakerIdentityStatus.unknown.value,
        "voice_profile": None,
    }


async def diarize(provider, data, mime, duration_ms, references=()):
    """Provider labels are estimates, scoped to this request, never biometric proof.

    Adapter follows OpenAI's documented diarized_json file API. Its specialized
    model is deprecated with a documented retirement date of 2027-02-26.
    """
    import math

    if len(references) > 4:
        raise ValueError("At most four voice references are supported")
    fields = {
        "model": "gpt-4o-transcribe-diarize",
        "response_format": "diarized_json",
        "chunking_strategy": "auto",
    }
    if references:
        fields["known_speaker_names[]"] = [r["name"] for r in references]
        fields["known_speaker_references[]"] = [r["data_url"] for r in references]
    result = await provider.post(
        "audio/transcriptions", data=fields, files={"file": ("audio.wav", data, mime)}
    )
    if (
        not isinstance(result, dict)
        or not isinstance(result.get("text"), str)
        or not isinstance(result.get("segments"), list)
    ):
        raise TypeError("Missing diarized transcript")
    segments = []
    known = {r["name"] for r in references}
    for segment in result["segments"]:
        start, end = segment.get("start"), segment.get("end")
        if (
            isinstance(start, bool)
            or isinstance(end, bool)
            or not isinstance(start, (int, float))
            or not isinstance(end, (int, float))
            or not math.isfinite(start)
            or not math.isfinite(end)
            or start < 0
            or end <= start
            or end * 1000 > duration_ms + 2
            or not isinstance(segment.get("text"), str)
            or not isinstance(segment.get("speaker"), str)
        ):
            raise ValueError("Invalid diarized segment")
        label = segment["speaker"][:100]
        segments.append(
            {
                "start_ms": round(start * 1000),
                "end_ms": round(end * 1000),
                "text": segment["text"],
                "label": label,
                "source": "known_voice_reference"
                if label in known
                else "provider_diarization",
                "identity_status": "unverified_match" if label in known else "unknown",
                "speaker_scope": "chunk",
                "text_source": "diarization",
            }
        )
    return result["text"], segments
