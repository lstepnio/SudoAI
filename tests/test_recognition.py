import hashlib
import io
import struct
import unittest
import wave
from dataclasses import replace

from sudoai.recognition import AudioChunk, iter_plan, plan, render_spans, render_unit


def wav(values, rate=1000, channels=1, width=2):
    out = io.BytesIO()
    with wave.open(out, "wb") as audio:
        audio.setnchannels(channels)
        audio.setsampwidth(width)
        audio.setframerate(rate)
        audio.writeframes(struct.pack("<" + "h" * len(values), *values))
    return out.getvalue()


def pcm(data):
    with wave.open(io.BytesIO(data)) as audio:
        return audio.readframes(audio.getnframes())


def chunk(seq, values, start=None, rate=1000, **changes):
    start = seq * 20000 if start is None else start
    item = AudioChunk(
        "meeting",
        "system",
        seq,
        start,
        start + len(values) * 1000 // rate,
        "audio/wav",
        wav(values, rate),
    )
    return replace(item, **changes)


class RecognitionTests(unittest.TestCase):
    def test_exact_order_sources_and_immutable_assets(self):
        chunks = [chunk(0, [1000] * 20000), chunk(1, [-2000] * 1000)]
        hashes = [hashlib.sha256(c.data).hexdigest() for c in chunks]
        units = plan(chunks, max_unit_ms=30000)
        self.assertEqual(len(units), 1)
        self.assertEqual(pcm(units[0].data), b"".join(pcm(c.data) for c in chunks))
        self.assertEqual(units[0].data.count(b"RIFF"), 1)
        self.assertEqual([s.seq for s in units[0].sources], [0, 1])
        self.assertEqual(render_unit(chunks, units[0]), units[0].data)
        self.assertEqual(hashes, [hashlib.sha256(c.data).hexdigest() for c in chunks])

    def test_quiet_boundary_preserves_tone_across_upload_seam(self):
        values = [1000] * 14000 + [0] * 2000 + [2000] * 8000
        chunks = [chunk(0, values[:20000]), chunk(1, values[20000:])]
        units = plan(chunks)
        self.assertEqual(units[0].end_ms, 15800)
        self.assertEqual([s.seq for s in units[1].sources], [0, 1])
        self.assertEqual(b"".join(pcm(u.data) for u in units), pcm(wav(values)))

    def test_join_breaks_and_rounding_does_not_drop_samples(self):
        first, second = chunk(0, [1000] * 20000), chunk(1, [2000] * 1000)
        rounded = replace(second, start_ms=19998, end_ms=20998)
        units = plan([first, rounded], max_unit_ms=30000)
        self.assertEqual(len(units), 1)
        self.assertEqual(len(pcm(units[0].data)), 42000)
        self.assertEqual(units[0].end_ms, 21000)
        for other in (
            replace(second, seq=2),
            replace(second, track="mic"),
            replace(second, session_id="other"),
            replace(second, start_ms=20003, end_ms=21003),
            chunk(1, [2000] * 2000, rate=2000),
        ):
            with self.subTest(other=(other.seq, other.track, other.session_id)):
                self.assertEqual(len(plan([first, other], max_unit_ms=30000)), 2)
        gaps = [{"track": "system", "start_ms": 19999, "end_ms": 20001}]
        self.assertEqual(len(plan([first, second], gaps, 30000)), 2)
        unrelated = [{**gaps[0], "track": "mic"}]
        self.assertEqual(len(plan([first, second], unrelated, 30000)), 1)

    def test_duration_mismatch_and_truncation_rejected(self):
        source = chunk(0, [1000] * 1000)
        with self.assertRaises(ValueError):
            plan([replace(source, end_ms=1010)])
        with self.assertRaises(ValueError):
            plan([replace(source, data=source.data[:-2])])
        with self.assertRaises(ValueError):
            plan([source, source])

    def test_continuous_sound_bounded_and_same_anchor_units(self):
        source = chunk(0, [2000] * 45000)
        units = plan([source])
        self.assertEqual(
            [(u.start_ms, u.end_ms) for u in units],
            [(0, 20000), (20000, 40000), (40000, 45000)],
        )
        self.assertEqual([u.chunk_seq for u in units], [0, 0, 0])
        self.assertEqual(units, plan([source]))
        for unit in units:
            self.assertEqual(render_unit([source], unit), unit.data)
        self.assertEqual(b"".join(pcm(u.data) for u in units), pcm(source.data))

    def test_pause_offsets_silence_and_noise_are_retained(self):
        chunks = [chunk(0, [0] * 20000), chunk(1, [5, -5] * 1000, start=30000)]
        units = plan(chunks)
        self.assertEqual(units[1].start_ms, 30000)
        self.assertEqual(pcm(units[0].data), bytes(40000))
        self.assertEqual(pcm(units[1].data), pcm(chunks[1].data))

    def test_unsupported_formats_standalone_unchanged(self):
        source = chunk(0, [1] * 1000)
        stereo = replace(source, data=wav([1] * 2000, channels=2))
        compressed = replace(source, mime="audio/ogg", data=b"opaque-compressed")
        for item in (stereo, compressed):
            units = plan([item])
            self.assertEqual(units[0].data, item.data)
            self.assertEqual(units[0].mime, item.mime)
            self.assertFalse(units[0].sources)
            self.assertEqual(render_unit([item], units[0]), item.data)

    def test_fractional_frame_times_replay_exactly(self):
        source = chunk(0, [2000] * 100000, rate=44100)
        units = plan([source], max_unit_ms=1001)
        self.assertEqual(b"".join(pcm(u.data) for u in units), pcm(source.data))
        for unit in units:
            self.assertLessEqual(unit.end_ms - unit.start_ms, 1001)
            self.assertEqual(render_unit([source], unit), unit.data)

    def test_lazy_stream_does_not_load_entire_track(self):
        loaded = []

        def loader(seq):
            def load():
                loaded.append(seq)
                return wav([1000 + seq] * 20000)

            return load

        chunks = [
            AudioChunk(
                "meeting",
                "system",
                seq,
                seq * 20000,
                (seq + 1) * 20000,
                "audio/wav",
                loader(seq),
            )
            for seq in range(12)
        ]
        stream = iter_plan(chunks)
        self.assertFalse(loaded)
        first = next(stream)
        self.assertEqual(loaded, [0, 1])
        self.assertEqual(pcm(first.data), pcm(wav([1000] * 20000)))
        total = len(pcm(first.data))
        for index, unit in enumerate(stream, start=1):
            self.assertLessEqual(len(loaded), index + 2)
            self.assertEqual(pcm(unit.data), pcm(wav([1000 + index] * 20000)))
            total += len(pcm(unit.data))
        self.assertEqual(loaded, list(range(12)))
        self.assertEqual(total, 12 * 20000 * 2)

    def test_lazy_sources_exact_playback_loads_only_referenced_chunks(self):
        values = [1000] * 14000 + [0] * 2000 + [2000] * 8000
        originals = [
            chunk(0, values[:20000]),
            chunk(1, values[20000:]),
            chunk(2, [2000] * 1000, start=24000),
        ]
        units = plan(originals)
        loaded = []

        def lazy(source):
            def load():
                loaded.append(source.seq)
                return source.data

            return replace(source, data=load)

        chunks = [lazy(source) for source in originals]
        data, mime = render_spans(chunks, units[0].sources)
        self.assertEqual(mime, "audio/wav")
        self.assertEqual(data, units[0].data)
        self.assertEqual(loaded, [0])
        loaded.clear()
        self.assertEqual(render_unit(chunks, units[1]), units[1].data)
        self.assertEqual(loaded, [0, 1, 2])

    def test_lazy_and_eager_plans_identical_at_quiet_rounded_seams(self):
        chunks = [
            chunk(0, [0] * 20000),
            chunk(1, [1000] * 14000 + [0] * 6000, start=19998),
            chunk(2, [2000] * 20000, start=39997),
        ]
        lazy = [
            replace(source, data=lambda source=source: source.data) for source in chunks
        ]
        self.assertEqual(list(iter_plan(lazy)), plan(chunks))
        self.assertEqual(
            b"".join(pcm(unit.data) for unit in iter_plan(lazy)),
            b"".join(pcm(source.data) for source in chunks),
        )


if __name__ == "__main__":
    unittest.main()
