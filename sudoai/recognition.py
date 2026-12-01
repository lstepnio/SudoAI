"""Recognition windows independent of immutable upload chunks.

Only compatible mono PCM16 WAV is joined. Quiet boundaries are preferred;
uninterrupted speech still requires a hard bounded cut. Rounded capture stamps
never cause PCM samples to be dropped or inserted. Sources retain exact frames,
whereas displayed/citation times have the protocol's millisecond precision.
"""

import io
import math
import struct
import wave
from collections.abc import Callable
from dataclasses import dataclass

PLANNER_VERSION = "pcm-window-v1"


@dataclass(frozen=True)
class AudioChunk:
    session_id: str
    track: str
    seq: int
    start_ms: int
    end_ms: int
    mime: str
    data: bytes | Callable[[], bytes]


@dataclass(frozen=True)
class AudioSpan:
    session_id: str
    track: str
    seq: int
    start_frame: int
    end_frame: int


@dataclass(frozen=True)
class RecognitionUnit:
    track: str
    chunk_seq: int
    start_ms: int
    end_ms: int
    mime: str
    data: bytes
    sources: tuple[AudioSpan, ...] = ()
    session_id: str = ""


def _load(chunk):
    return chunk.data() if callable(chunk.data) else chunk.data


def _decode(chunk, data=None):
    if chunk.mime not in {"audio/wav", "audio/x-wav"}:
        return None
    try:
        with wave.open(io.BytesIO(_load(chunk) if data is None else data)) as wav:
            if (wav.getnchannels(), wav.getsampwidth(), wav.getcomptype()) != (
                1,
                2,
                "NONE",
            ):
                return None
            rate = wav.getframerate()
            count = wav.getnframes()
            pcm = wav.readframes(count)
    except wave.Error as exc:
        # The stdlib WAV reader rejects IEEE float and other encoded WAV at
        # open time. These are standalone provider inputs, not mergeable PCM.
        if str(exc).startswith("unknown format:"):
            return None
        raise ValueError("Invalid WAV recognition input") from exc
    except EOFError as exc:
        raise ValueError("Invalid WAV recognition input") from exc
    if rate <= 0 or not count or len(pcm) != count * 2:
        raise ValueError("Incomplete PCM recognition input")
    if abs(count * 1000 - (chunk.end_ms - chunk.start_ms) * rate) > rate:
        raise ValueError("PCM duration differs from capture metadata")
    return rate, pcm


def _wav(pcm, rate):
    out = io.BytesIO()
    with wave.open(out, "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(pcm)
    return out.getvalue()


def _field(gap, name):
    return getattr(gap, name) if hasattr(gap, name) else gap[name]


def _has_gap(gaps, before, after):
    # Any explicit positive-duration gap crossing this seam forbids joining,
    # even when rounded chunk stamps make the seam appear contiguous.
    lo, hi = sorted((before.end_ms, after.start_ms))
    for gap in gaps:
        try:
            sid = _field(gap, "session_id")
        except (KeyError, AttributeError, IndexError):
            sid = before.session_id
        if sid != before.session_id or _field(gap, "track") != before.track:
            continue
        start, end = _field(gap, "start_ms"), _field(gap, "end_ms")
        if end > start and start <= hi and end >= lo:
            return True
    return False


def _cut(pcm, rate, start, target):
    """Choose a quiet run in the final eight seconds, otherwise use target."""
    width = max(1, rate // 50)
    frames = []
    for pos in range(start, target, width):
        stop = min(target, pos + width)
        values = struct.unpack_from("<" + "h" * (stop - pos), pcm, pos * 2)
        rms = math.sqrt(sum(x * x for x in values) / len(values))
        frames.append((pos, stop, rms))
    levels = sorted(frame[2] for frame in frames)
    # Conservative absolute ceiling prevents sustained speech/tone being called
    # quiet simply because all frames have similar amplitude.
    floor = levels[(len(levels) - 1) // 5]
    threshold = min(300.0, max(40.0, floor * 1.5))
    search_start = max(start, target - rate * 8)
    runs, run = [], None
    for pos, stop, rms in frames:
        if pos < search_start or rms > threshold:
            if run is not None:
                runs.append((run, pos))
                run = None
        elif run is None:
            run = pos
    if run is not None:
        runs.append((run, target))
    eligible = [(a, b) for a, b in runs if b - a >= math.ceil(rate * 0.3)]
    if not eligible:
        return target
    a, b = max(eligible, key=lambda pair: (pair[1] - pair[0], pair[1]))
    return max(a + 1, b - math.ceil(rate * 0.2))


class _Window:
    def __init__(self, chunk, rate, max_unit_ms):
        self.first = chunk
        self.rate = rate
        self.limit = max(1, rate * max_unit_ms // 1000)
        self.pcm = b""
        self.spans = []
        self.consumed = 0

    def append(self, chunk, pcm):
        self.pcm += pcm
        self.spans.append(
            AudioSpan(chunk.session_id, chunk.track, chunk.seq, 0, len(pcm) // 2)
        )

    def drain(self, final=False):
        while len(self.pcm) // 2 > self.limit or (final and self.pcm):
            count = len(self.pcm) // 2
            end = min(count, self.limit)
            if end < count:
                end = _cut(self.pcm, self.rate, 0, end)
            used, remaining, left = [], [], end
            for span in self.spans:
                length = span.end_frame - span.start_frame
                take = min(length, left)
                if take:
                    used.append(
                        AudioSpan(
                            span.session_id,
                            span.track,
                            span.seq,
                            span.start_frame,
                            span.start_frame + take,
                        )
                    )
                if take < length:
                    remaining.append(
                        AudioSpan(
                            span.session_id,
                            span.track,
                            span.seq,
                            span.start_frame + take,
                            span.end_frame,
                        )
                    )
                left -= take
            unit = RecognitionUnit(
                self.first.track,
                used[0].seq,
                self.first.start_ms + self.consumed * 1000 // self.rate,
                self.first.start_ms + (self.consumed + end) * 1000 // self.rate,
                "audio/wav",
                _wav(self.pcm[: end * 2], self.rate),
                tuple(used),
                self.first.session_id,
            )
            self.pcm = self.pcm[end * 2 :]
            self.spans = remaining
            self.consumed += end
            yield unit


def iter_plan(chunks, gaps=(), max_unit_ms=20000):
    """Yield windows with at most one window plus one upload chunk buffered.

    Unsupported formats remain standalone, including their original MIME/bytes.
    Millisecond timestamps are conservative sample-timeline positions; exact
    replay must use sources via render_unit or repeat this deterministic plan.
    """
    if not isinstance(max_unit_ms, int) or max_unit_ms <= 0:
        raise ValueError("max_unit_ms must be a positive integer")
    chunks = sorted(chunks, key=lambda c: (c.session_id, c.track, c.seq))
    identities = [(c.session_id, c.track, c.seq) for c in chunks]
    if len(identities) != len(set(identities)):
        raise ValueError("Duplicate source chunk identity")
    gaps = tuple(gaps)
    window, before = None, None
    for chunk in chunks:
        data = _load(chunk)
        decoded = _decode(chunk, data)
        joins = (
            decoded is not None
            and before is not None
            and (chunk.session_id, chunk.track, chunk.seq)
            == (before.session_id, before.track, before.seq + 1)
            and window is not None
            and decoded[0] == window.rate
            and abs(chunk.start_ms - before.end_ms) <= 2
            and not _has_gap(gaps, before, chunk)
        )
        if window is not None and not joins:
            yield from window.drain(final=True)
            window = None
        if decoded is None:
            yield RecognitionUnit(
                chunk.track,
                chunk.seq,
                chunk.start_ms,
                chunk.end_ms,
                chunk.mime,
                data,
                session_id=chunk.session_id,
            )
        else:
            rate, pcm = decoded
            if window is None:
                window = _Window(chunk, rate, max_unit_ms)
            window.append(chunk, pcm)
            # Do not retain another copy of the loaded upload while suspended.
            data = decoded = pcm = None
            yield from window.drain()
        before = chunk
    if window is not None:
        yield from window.drain(final=True)


def plan(chunks, gaps=(), max_unit_ms=20000):
    """Materialize recognition units for small callers; workers use iter_plan."""
    return list(iter_plan(chunks, gaps, max_unit_ms))


def render_unit(chunks, unit):
    """Replay the exact sample spans used for recognition, without ms rounding."""
    lookup = {(c.session_id, c.track, c.seq): c for c in chunks}
    if not unit.sources:
        return _load(lookup[(unit.session_id, unit.track, unit.chunk_seq)])
    return render_spans(lookup.values(), unit.sources)[0]


def render_spans(chunks, spans):
    """Render persisted exact frame spans; only referenced lazy sources load."""
    lookup = {(c.session_id, c.track, c.seq): c for c in chunks}
    parts, rate = [], None
    for span in spans:
        chunk = lookup[(span.session_id, span.track, span.seq)]
        decoded = _decode(chunk)
        if decoded is None:
            raise ValueError("Unsupported source in PCM recognition unit")
        source_rate, pcm = decoded
        if rate is not None and rate != source_rate:
            raise ValueError("Recognition source sample rates differ")
        if not 0 <= span.start_frame < span.end_frame <= len(pcm) // 2:
            raise ValueError("Recognition source span is outside PCM")
        rate = source_rate
        parts.append(pcm[span.start_frame * 2 : span.end_frame * 2])
    if rate is None:
        raise ValueError("No recognition source spans")
    return _wav(b"".join(parts), rate), "audio/wav"
