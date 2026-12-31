"""The app's Swift engines in dictation (bridge.py) against a fake app that answers on the dispatcher: file requests,
timeouts and the lane's fallback, Apple's stream with captions, a cancelled phrase dropped, and a failed stream that
gives the rest of the take to file requests."""
import base64
import contextlib
import io
import json
import queue
import sys
import threading
import time
import unittest
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import bridge  # noqa: E402
import remote  # noqa: E402


def tone(mark: int, seconds: float = 0.5) -> np.ndarray:
    """Audio the fake app recognises: every sample is mark / 100."""
    return np.full(int(seconds * remote.SAMPLE_RATE), mark / 100, dtype=np.float32)


def mark_of(samples: np.ndarray) -> int:
    return round(float(samples[0]) * 100) if len(samples) else 0


def until(condition, within: float = 5.0) -> bool:
    deadline = time.monotonic() + within
    while time.monotonic() < deadline:
        if condition():
            return True
        time.sleep(0.01)
    return condition()


class LocalModel:
    def transcribe_array(self, audio):
        return f"local {mark_of(audio)}", None, None


class FakeApp:
    """The app's side of the bridge. It hears the engine's speech events and answers each with what `script(event)`
    gives, (delay, answer) pairs, as `speech N {...}` commands on the dispatcher, in order, from a thread of its own as
    the app's commands come. Every event it hands the script carries `samples`: a file's audio, read before the engine
    deletes it, or all of a stream's audio so far."""

    def __init__(self, script, timeout_s: float = 2.0):
        self.script = script
        self.bridge = bridge.Bridge(self.send, timeout_s)
        self.lock = threading.Lock()
        self.events: list[dict] = []
        self.streams: dict[int, list[np.ndarray]] = {}
        self.answered = 0
        self.answers: queue.Queue = queue.Queue()
        threading.Thread(target=self._answer, daemon=True).start()

    def send(self, event: dict) -> None:
        event = dict(event)
        if event["op"] == "file":
            with wave.open(event["file"], "rb") as wav:
                event["format"] = (wav.getnchannels(), wav.getframerate(), wav.getsampwidth())
                event["samples"] = np.frombuffer(wav.readframes(wav.getnframes()), dtype="<i2") / 32767
        else:
            with self.lock:
                audio = self.streams.setdefault(event["request"], [])
                if event["op"] == "audio":
                    audio.append(np.frombuffer(base64.b64decode(event["pcm"]), dtype="<i2") / 32767)
                event["samples"] = np.concatenate(audio) if audio else np.zeros(0)
        with self.lock:
            self.events.append(event)
        for delay, answer in self.script(event):
            self.answers.put((event["request"], delay, answer))

    def ops(self, request: int) -> list[str]:
        with self.lock:
            return [event["op"] for event in self.events if event["request"] == request]

    def heard(self, request: int) -> np.ndarray:
        with self.lock:
            return np.concatenate(self.streams[request])

    def _answer(self) -> None:
        while True:
            number, delay, answer = self.answers.get()
            time.sleep(delay)
            self.bridge.answer(f"{number} {json.dumps(answer)}")
            with self.lock:
                self.answered += 1


class BridgeTest(unittest.TestCase):

    def lane(self, **options):
        emitted: list[remote.Phrase] = []
        arrived = threading.Condition()

        def emit(phrase):
            with arrived:
                emitted.append(phrase)
                arrived.notify_all()

        def wait_for(count: int, within: float = 5.0) -> list[remote.Phrase]:
            with arrived:
                self.assertTrue(arrived.wait_for(lambda: len(emitted) >= count, within),
                                f"{len(emitted)} of {count} phrases came back")
                return list(emitted)

        return remote.Lane(emit, **options), wait_for, emitted

    def apple(self, app: FakeApp, **options):
        notices: list[str] = []
        stream = bridge.Stream(app.bridge, notice=notices.append)
        lane, wait_for, emitted = self.lane(notice=notices.append, **options)
        speech = remote.Speech(lane, bridge.Client(app.bridge, bridge.APPLE), live=stream)
        stream.begin()
        return stream, lane, speech, wait_for, emitted, notices

    def test_file_request_round_trip(self):
        app = FakeApp(lambda event: [(0.05, {"text": f"  heard   {mark_of(event['samples'])} "})])
        client = bridge.Client(app.bridge, "elevenlabs")
        self.assertEqual(client.transcribe(tone(3)), "heard 3")
        self.assertEqual(client.transcribe(tone(4, 1.0)), "heard 4")
        first, second = app.events
        self.assertEqual({key: first[key] for key in ("kind", "op", "engine")},
                         {"kind": "speech", "op": "file", "engine": "elevenlabs"})
        self.assertEqual(first["format"], (1, 16000, 2), "16 kHz mono 16-bit")
        self.assertEqual((len(first["samples"]), len(second["samples"])), (8000, 16000))
        self.assertLess(first["request"], second["request"], "numbered in the order asked, never twice")
        self.assertFalse(Path(first["file"]).exists() or Path(second["file"]).exists(), "deleted once answered")
        self.assertEqual(app.bridge.waiting, {})

    def test_failed_or_unanswered_request_is_unavailable(self):
        def script(event):
            mark = mark_of(event["samples"])
            if mark == 1:
                return [(0.0, {"error": "No Deepgram key"})]
            if mark == 2:
                return [(0.0, {"caption": "a caption is not an answer"}), (0.5, {"text": "too late"})]
            return []
        app = FakeApp(script, timeout_s=0.3)
        client = bridge.Client(app.bridge, "deepgram")
        with self.assertRaises(remote.Unavailable) as caught:
            client.transcribe(tone(1))
        self.assertEqual(str(caught.exception), "No Deepgram key")
        started = time.monotonic()
        with self.assertRaises(remote.Unavailable) as caught:
            client.transcribe(tone(2))
        self.assertEqual(str(caught.exception), "Deepgram did not answer in 0.3 s")
        self.assertLess(time.monotonic() - started, 0.5)
        self.assertFalse(Path(app.events[1]["file"]).exists(), "a phrase that timed out is deleted too")
        self.assertTrue(until(lambda: app.answered == 3))
        self.assertEqual(app.bridge.waiting, {}, "the late answer found nobody waiting")
        with contextlib.redirect_stderr(io.StringIO()) as said:
            for line in ("seven {}", "7 [1]", "7", "7 {not json"):
                app.bridge.answer(line)
        self.assertEqual(said.getvalue().count("speech: not an answer"), 4)

    def test_unanswered_phrase_falls_back_on_the_lane(self):
        app = FakeApp(lambda event: [], timeout_s=0.3)
        notices: list[str] = []
        lane, wait_for, _ = self.lane(load_local=LocalModel, notice=notices.append)
        speech = remote.Speech(lane, bridge.Client(app.bridge, "assemblyai"))
        speech.submit(tone(1), "take", (1.0, 1.4, 1.5))
        first = wait_for(1)[0]
        self.assertEqual((first.text, first.local, first.via), ("local 1", True, None))
        self.assertEqual(notices, ["AssemblyAI did not answer in 0.3 s: using this Mac"])
        speech.submit(tone(2), "take", (2.0, 2.4, 2.5))
        self.assertEqual(wait_for(2)[1].text, "local 2")
        self.assertEqual(len(app.events), 1, "the rest of the take stays on this Mac")
        lane.configure(fallback="fail")
        speech.submit(tone(3), "next", (3.0, 3.4, 3.5))
        self.assertEqual(wait_for(3)[2].error, "AssemblyAI did not answer in 0.3 s")

    def test_apple_stream_captions_then_final(self):
        def script(event):
            if event["op"] == "audio":
                return [(0.0, {"caption": f"hearing {len(event['samples']) / remote.SAMPLE_RATE:.1f} s"})]
            if event["op"] == "commit":
                return [(0.0, {"text": f" final  {mark_of(event['samples'])} "})]
            return []
        app = FakeApp(script)
        stream, lane, speech, wait_for, _, notices = self.apple(app)
        audio, phrase = tone(5, 1.0), ("take", 1.0)
        self.assertIsNone(speech.partial(audio[:4800], phrase), "no caption before the app has heard anything")
        self.assertTrue(until(lambda: app.answered == 1))
        self.assertEqual(speech.partial(audio[:9600], phrase), ("hearing 0.3 s", 0.3))
        self.assertTrue(until(lambda: app.answered == 2))
        self.assertEqual(speech.partial(audio[:9600], phrase), ("hearing 0.6 s", 0.6))
        self.assertIsNone(speech.partial(audio[:9600], phrase), "each caption is handed out once")
        speech.submit(audio, "take", (1.0, 1.8, 2.0))
        final = wait_for(1)[0]
        self.assertEqual((final.text, final.via, final.local), ("final 5", "apple", False))
        request = app.events[0]["request"]
        self.assertEqual(app.events[0]["engine"], "apple")
        self.assertEqual(app.ops(request), ["open", "audio", "audio", "audio", "commit"])
        np.testing.assert_allclose(app.heard(request), audio, atol=1 / 32767,
                                   err_msg="all of the phrase went out once, in order")
        self.assertEqual((stream.order, stream.down, notices), ([], None, []))

    def test_cancelled_phrase_is_dropped(self):
        app = FakeApp(lambda event: [(0.3, {"text": f"phrase {mark_of(event['samples'])}"})]
                      if event["op"] == "commit" else [])
        stream, lane, speech, wait_for, emitted, _ = self.apple(app)
        speech.partial(tone(1, 0.5), ("gone", 1.0))
        speech.partial(tone(2, 0.5), ("kept", 2.0))
        gone, kept = (event["request"] for event in app.events if event["op"] == "open")
        speech.submit(tone(1, 0.6), "gone", (1.0, 1.4, 1.6))
        self.assertTrue(until(lambda: "commit" in app.ops(gone)))
        lane.forget("gone")
        stream.forget("gone")
        speech.submit(tone(2, 0.6), "kept", (2.0, 2.4, 2.6))
        self.assertEqual([phrase.text for phrase in wait_for(1)], ["phrase 2"])
        time.sleep(0.4)
        self.assertEqual(app.ops(gone), ["open", "audio", "audio", "commit", "drop"])
        self.assertEqual(app.ops(kept), ["open", "audio", "audio", "commit"])
        self.assertEqual(([phrase.text for phrase in emitted], lane.pending(), stream.order), (["phrase 2"], 1, []))

    def test_failed_stream_gives_the_take_to_file_requests(self):
        def script(event):
            if event["op"] == "commit":
                return [(0.0, {"error": "Apple's speech assets are not installed"})]
            if event["op"] == "file":
                return [(0.0, {"text": f"file {mark_of(event['samples'])}"})]
            return []
        app = FakeApp(script)
        stream, lane, speech, wait_for, _, notices = self.apple(app)
        self.assertIsNone(speech.partial(tone(1), ("take", 1.0)))
        speech.submit(tone(1), "take", (1.0, 1.4, 1.5))
        first = wait_for(1)[0]
        self.assertEqual((first.text, first.via, first.local), ("file 1", "apple", False))
        self.assertEqual(notices, ["Apple's speech assets are not installed: no captions from Apple until the next "
                                   "recording"])
        self.assertIsNone(speech.partial(tone(2), ("take", 2.0)), "no captions for the rest of the take")
        speech.submit(tone(2), "take", (2.0, 2.4, 2.5))
        self.assertEqual(wait_for(2)[1].text, "file 2")
        self.assertEqual([event["op"] for event in app.events], ["open", "audio", "commit", "file", "file"])
        self.assertEqual({event["engine"] for event in app.events if event["op"] == "file"}, {"apple"})
        stream.begin()
        self.assertIsNone(speech.partial(tone(3), ("next", 3.0)))
        self.assertEqual([event["op"] for event in app.events[-2:]], ["open", "audio"],
                         "the next recording tries the stream again")

    def test_unanswered_stream_drops_the_phrase_and_asks_for_the_file(self):
        app = FakeApp(lambda event: [(0.0, {"text": "from the file"})] if event["op"] == "file" else [],
                      timeout_s=0.3)
        stream, lane, speech, wait_for, _, notices = self.apple(app)
        speech.submit(tone(1), "take", (1.0, 1.4, 1.5))
        self.assertEqual(wait_for(1)[0].text, "from the file")
        self.assertEqual([event["op"] for event in app.events], ["open", "audio", "commit", "drop", "file"])
        self.assertEqual(notices, ["Apple did not answer in 0.3 s: no captions from Apple until the next recording"])


if __name__ == "__main__":
    unittest.main()
