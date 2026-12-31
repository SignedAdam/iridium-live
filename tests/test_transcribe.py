"""Meeting files transcribed by transcribe.py with a stand-in speech engine and voice detector: phrases in spoken order
whatever order they come back in, a phrase's words over its span by their length, a few phrases at once, progress up
to the whole file, and unreadable files in plain words."""
import sys
import tempfile
import threading
import time
import unittest
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import remote  # noqa: E402
import segmenter as seg  # noqa: E402
import transcribe  # noqa: E402

# (seconds, level): silence, then phrases whose every sample is mark / 100
LAYOUT = [(1.0, 0.0), (1.0, 0.2), (1.5, 0.0), (1.5, 0.3), (1.5, 0.0), (0.8, 0.4), (1.5, 0.0), (1.2, 0.5), (1.0, 0.0)]
TEXTS = {20: "Hello there,", 30: "a bbb", 40: "", 50: "Good morning everyone."}
DELAYS = {20: 0.4, 30: 0.0, 40: 0.2, 50: 0.1}


class LoudVad:
    """A voice detector for synthetic audio: a frame is speech when it is loud."""

    def __call__(self, frame: np.ndarray) -> float:
        return 1.0 if float(np.abs(frame).mean()) > 0.1 else 0.0

    def reset(self) -> None:
        pass


class Engine:
    """Names a phrase by its level, after a delay of its own; counts how many phrases it has at once."""

    def __init__(self, failing: int | None = None):
        self.failing = failing
        self.lock = threading.Lock()
        self.active = 0
        self.most_active = 0

    def __call__(self, audio: np.ndarray) -> str:
        mark = round(float(np.abs(audio).max()) * 100)
        with self.lock:
            self.active += 1
            self.most_active = max(self.most_active, self.active)
        time.sleep(DELAYS[mark])
        with self.lock:
            self.active -= 1
        if mark == self.failing:
            raise remote.Unavailable("Albastar is busy")
        return TEXTS[mark]


class Spans(transcribe.Phrases):
    """Phrases that also keep where each one starts and how long its audio is."""

    def __init__(self, *args):
        super().__init__(*args)
        self.spans: list[tuple[float, float]] = []

    def submit(self, audio, take, meta) -> None:
        self.spans.append((meta[0], len(audio) / seg.SAMPLE_RATE))
        super().submit(audio, take, meta)


class TranscribeTest(unittest.TestCase):

    def setUp(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        self.folder = Path(folder.name)

    def wav(self, layout=LAYOUT, rate: int = seg.SAMPLE_RATE, name: str = "meeting.wav") -> str:
        samples = np.concatenate([np.full(round(seconds * rate), level, dtype=np.float32)
                                  for seconds, level in layout])
        path = self.folder / name
        with wave.open(str(path), "wb") as wav:
            wav.setnchannels(1)
            wav.setsampwidth(2)
            wav.setframerate(rate)
            wav.writeframes(remote.pcm16(samples))
        return str(path)

    def run_file(self, phrases: transcribe.Phrases, path: str | None = None):
        progress: list[float] = []
        with transcribe.open_audio(path or self.wav()) as audio:
            words = transcribe.transcribe_file(audio, phrases, LoudVad(), progress.append)
        return words, progress

    def test_words_share_their_phrase_by_length(self):
        words = transcribe.spread("I am here", 2.0, 1.4)
        self.assertEqual([word["text"] for word in words], ["I", "am", "here"])
        self.assertEqual([(word["start"], word["end"]) for word in words],
                         [(2.0, 2.2), (2.2, 2.6), (2.6, 3.4)])
        self.assertEqual(transcribe.spread("  ", 1.0, 1.0), [])

    def test_phrases_in_spoken_order_whatever_order_they_come_back_in(self):
        engine = Engine()
        phrases = Spans(engine, 4)
        words, progress = self.run_file(phrases)
        self.assertEqual([word["text"] for word in words],
                         ["Hello", "there,", "a", "bbb", "Good", "morning", "everyone."])
        self.assertGreater(engine.most_active, 1, "phrases are under way together")
        self.assertLessEqual(engine.most_active, 4)
        spoken, at = [], 0.0
        for seconds, level in LAYOUT:
            if level:
                spoken.append((at, at + seconds))
            at += seconds
        self.assertEqual(len(phrases.spans), len(spoken))
        for (start, seconds), (speech_start, speech_end) in zip(phrases.spans, spoken):
            self.assertLessEqual(speech_start - seg.PREROLL_S - 0.1, start, "a phrase starts with its preroll")
            self.assertLessEqual(start, speech_start)
            self.assertLessEqual(speech_end, start + seconds + 0.05)
            self.assertLessEqual(start + seconds, speech_end + seg.FINAL_TAIL_S + 0.1, "and ends with its tail")
        expected = [word for (start, seconds), text in zip(phrases.spans, [TEXTS[20], TEXTS[30], TEXTS[40], TEXTS[50]])
                    for word in transcribe.spread(text, start, seconds)]
        self.assertEqual(words, expected)
        self.assertEqual(progress, sorted(progress), "progress only goes up")
        self.assertEqual(progress[-1], 1.0)
        self.assertLess(progress[0], 1.0)

    def test_at_most_so_many_at_once(self):
        engine = Engine()
        words, _ = self.run_file(transcribe.Phrases(engine, 2))
        self.assertEqual(engine.most_active, 2)
        self.assertEqual(len(words), 7)

    def test_a_failed_phrase_fails_the_file(self):
        with self.assertRaises(remote.Unavailable) as caught:
            self.run_file(transcribe.Phrases(Engine(failing=30), 4))
        self.assertEqual(str(caught.exception), "Albastar is busy")

    def test_unreadable_files_in_plain_words(self):
        with self.assertRaises(transcribe.Failed) as caught:
            transcribe.open_audio(self.wav([(1.0, 0.0)], rate=44100, name="loud.wav"))
        self.assertEqual(str(caught.exception), "loud.wav is 44100 Hz 16-bit, not 16 kHz 16-bit")
        (self.folder / "notes.wav").write_text("not audio")
        with self.assertRaises(transcribe.Failed) as caught:
            transcribe.open_audio(str(self.folder / "notes.wav"))
        self.assertEqual(str(caught.exception), "notes.wav is not a WAV file")
        with self.assertRaises(transcribe.Failed) as caught:
            transcribe.open_audio(str(self.folder / "missing.wav"))
        self.assertEqual(str(caught.exception), "missing.wav could not be read: No such file or directory")


if __name__ == "__main__":
    unittest.main()
