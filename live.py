# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = [
#     "fermion-research==0.2.4",
#     "mlx==0.32.3",
#     "mlx-audio==0.5.7",
#     "onnxruntime==1.30.0",
#     "scipy",
#     "sounddevice",
#     "soundfile",
#     "websockets==17.4",
#     "zstandard",
# ]
# ///
"""The Iridium Live engine: it listens, transcribes, cleans up and reports.

Commands arrive as lines on stdin:
    start | stop | cancel        one recording (a take) from the microphone
    takes keep|drop FOLDER       where takes are written and whether their audio is kept
    retake ID "FILE"             transcribe a saved take again under that history id
    asr NAME | unload            load or release the speech model; `asr tinyasr:LANGUAGE` is TinyASR in that language
                                 (tinyasr.py); `asr api` loads none and transcribes at the API after stop (remote.py),
                                 `asr api-live` over its realtime socket (realtime.py), and apple, elevenlabs,
                                 elevenlabs-v3, assemblyai and deepgram in the app (bridge.py)
    api {"base", "key_env", "name", "model", "timeout_s", "fallback"}   the API (base URL, the environment variable
                                 with its key, its name for the status line), its speech model, and for the app's
                                 engines too the longest wait for one phrase and what a failed take does
    speech N {"text"|"caption"|"error": "…"}   the app's answer to speech request N
    models                       list the API's models: answered with a `models` event
    cleanup off|PROVIDER:MODEL, polish on|off, rules, corrections, benchmark, compare, failure, timeout SECONDS
    hold SECONDS, instructions "TEXT", context "TEXT", rewrite ID "TEXT"

Events leave as one JSON object per line on stdout:
    state, level, partial, final, type, session, rewritten, benchmark, work, notice, ready, stalled, restart
    asr | cleanup                model state: loading, downloading, ready, error, unloaded, off
    take                         one recording: recording, captured, done, empty, failed, discarded
    speech                       a request to the app's engines, numbered in `request`: transcribe a file, or open,
                                 audio, commit or drop of a phrase's Apple stream
    log                          one decision and why, for the app's event log
Every final and session event carries the take it came from; `late` marks a final that arrives after its recording
stopped, which the app types only if nothing has moved since.
"""
import argparse
import ctypes
import faulthandler
import gc
import json
import math
import os
import re
import queue
import sys
import threading
import time
from pathlib import Path
from typing import NamedTuple

os.environ.setdefault("USE_TORCH", "0")

import mlx.core as mx
import numpy as np
import sounddevice as sd
from fermion._speech.engine import read_audio

import asr
import bridge
import cleanup as cleanup_model
import segmenter as seg
import takes as takes_module
import realtime
import remote

TYPE_HOLD_S = 0.7
STALL_S = 90.0
LOAD_TIMEOUT_S = 75.0
STOP_WAIT_S = 3.0
BLOCK = int(0.05 * seg.SAMPLE_RATE)
SILENT_AFTER_S = 1.0
CACHE_DIR = Path.home() / ".cache" / "iridium-live"
if not CACHE_DIR.exists() and (CACHE_DIR.parent / "phonon-live").exists():
    (CACHE_DIR.parent / "phonon-live").rename(CACHE_DIR)
REMOTE_SPEECH = (remote.ENGINE, realtime.ENGINE, *bridge.ENGINES)


def is_engine(name: str) -> bool:
    return name in REMOTE_SPEECH or asr.repo(name) is not None


STOP, QUIT, CONTROL, CANCEL, RESTART = "stop", "quit", "control", "cancel", "restart"


class Block(NamedTuple):
    at: float
    samples: np.ndarray


class Job(NamedTuple):
    kind: str
    data: tuple


class Dictation:
    """What one recording said, with the context it was spoken into."""

    def __init__(self, number: int, context: str = "") -> None:
        self.number = number
        self.context = context
        self.index = 0
        self.phrases: list[tuple[str, str]] = []

    def claim(self) -> str:
        self.index += 1
        return f"{self.number}-{self.index}"

    def before(self) -> str:
        return " ".join(piece for piece in [self.context, *(text for _, text in self.phrases)] if piece)

    def add(self, phrase: str, text: str) -> None:
        self.phrases.append((phrase, text))

    def text(self) -> str:
        return " ".join(text for _, text in self.phrases if text)

    def apply(self, edit: cleanup_model.Edit) -> list[tuple[str, str]]:
        spans, at = [], 0
        for index, (_, text) in enumerate(self.phrases):
            if not text:
                continue
            if spans:
                at += 1
            spans.append((index, at, at + len(text)))
            at += len(text)
        start, end = edit.at, edit.at + len(edit.find)
        hit = [span for span in spans if span[1] < end and start < span[2]]
        if not hit:
            return []
        (first, first_at, _), (last, last_at, _) = hit[0], hit[-1]
        joined = (self.phrases[first][1][:max(0, start - first_at)] + edit.replace
                  + self.phrases[last][1][max(0, end - last_at):])
        joined = re.sub(r"\s+([,.;:?!])", r"\1", " ".join(joined.split()))
        changed = [(first, joined)] + [(index, "") for index, _, _ in hit[1:]]
        for index, text in changed:
            self.phrases[index] = (self.phrases[index][0], text)
        return [(self.phrases[index][0], text) for index, text in changed]


class TimedSpeech:

    def __init__(self, speech):
        self.speech = speech
        self.decode_ms = 0.0
        self.audio_s = 0.0

    def transcribe_array(self, audio):
        start = time.perf_counter()
        result = self.speech.transcribe_array(audio)
        self.decode_ms = (time.perf_counter() - start) * 1000
        self.audio_s = len(audio) / seg.SAMPLE_RATE
        return result

    @property
    def ready(self) -> bool:
        return self.speech is not None

    @property
    def deferred(self) -> bool:
        """Finals are submitted and come back later as `heard` jobs (engines elsewhere); else they are decoded here."""
        return getattr(self.speech, "deferred", False)

    def partial(self, audio, phrase) -> str:
        """A caption of the open phrase, from the engine's own stream when it has one."""
        if not hasattr(self.speech, "partial"):
            return self.transcribe_array(audio)[0]
        start = time.perf_counter()
        answer = self.speech.partial(audio, phrase)
        if answer is None:
            return ""
        self.decode_ms = (time.perf_counter() - start) * 1000
        text, self.audio_s = answer
        return text

    def submit(self, audio, take, meta) -> None:
        self.speech.submit(audio, take, meta)


def shared_words(a: list[str], b: list[str]) -> int:
    return next((i for i, (x, y) in enumerate(zip(a, b)) if x != y), min(len(a), len(b)))


class StablePrefix:

    def __init__(self, hold_s: float):
        self.hold_s = hold_s
        self.reset()

    def reset(self) -> None:
        self.history: list[tuple[float, list[str]]] = []
        self.typed: list[str] = []

    def update(self, text: str, at_s: float) -> str | None:
        words = text.split()
        self.history.append((at_s, words))
        settled = [i for i, (t, _) in enumerate(self.history) if t <= at_s - self.hold_s]
        if not settled:
            return None
        self.history = self.history[settled[-1]:]
        agreed = max(len(words) - 1, 0)
        for _, older in self.history:
            agreed = min(agreed, shared_words(older, words))
        target = words[:agreed]
        if len(target) >= len(self.typed) and target != self.typed:
            self.typed = target
            return " ".join(target)
        return None


class Events:

    def __init__(self):
        self.lock = threading.Lock()

    def send(self, event: dict) -> None:
        with self.lock:
            try:
                print(json.dumps(event), flush=True)
            except BrokenPipeError:
                os._exit(0)

    def log(self, text: str, take: str | None = None) -> None:
        """One decision and why, for the app's event log."""
        self.send({"kind": "log", "text": text, **({"take": take} if take else {})})


class Work:

    def __init__(self, events: Events):
        self.events = events
        self.pending = False
        self.lock = threading.Lock()

    def set(self, pending: bool) -> None:
        with self.lock:
            if pending != self.pending:
                self.pending = pending
                self.events.send({"kind": "work", "pending": pending})

    def update(self, pending) -> None:
        """Decide under the lock: the main loop finishing a take between the check and the event cannot be undone."""
        with self.lock:
            now = pending()
            if now != self.pending:
                self.pending = now
                self.events.send({"kind": "work", "pending": now})

    def done(self) -> None:
        with self.lock:
            self.pending = False
            self.events.send({"kind": "work", "pending": False})


class ModelSlot:
    """One model the engine may hold. Speech models load on their own thread: the main loop never waits."""

    def __init__(self, kind: str, events: Events, control: queue.Queue, audio: queue.Queue, remote_speech=None):
        self.remote_speech = remote_speech or {}  # engine name: the speech object for the speech engines elsewhere
        self.kind, self.events, self.control, self.audio = kind, events, control, audio
        self.label = "speech" if kind == "asr" else "cleanup"
        self.want: str | None = None
        self.key: str | None = None
        self.suspended = False
        self.model = None
        self.loading: str | None = None
        self.results: queue.Queue = queue.Queue()
        self.returned: set[str] = set()
        self.failure: str | None = None
        self.wedged = False

    def say(self, state: str, key: str | None, **extra) -> None:
        self.events.send({"kind": self.kind, "state": state, "model": self.model_id(key), **extra})

    def model_id(self, key: str | None) -> str | None:
        if self.kind == "cleanup":
            return key
        if key in REMOTE_SPEECH:
            return key
        return asr.repo(key) if key else None

    def remote(self, key: str | None) -> bool:
        if self.kind == "cleanup":
            return cleanup_model.provider(key) is not None
        return key in REMOTE_SPEECH

    def _hand_over(self) -> None:
        self.control.put(self)
        self.audio.put(CONTROL)

    def request(self, key: str | None) -> None:
        self.want = key
        if key is None:
            self.say("off", None)
            self._hand_over()
            return
        if self.kind == "cleanup":
            if not self.remote(key):
                self.say("error", key,
                         message="cleanup runs at a provider: use groq, openrouter, anthropic or api, as PROVIDER:MODEL")
                self.want = self.key
                return
            if not key.partition(":")[2]:
                self.say("error", key, message="no model set")
                self.want = self.key
                return
            if message := cleanup_model.missing_key(key):
                self.say("error", key, message=message)
                self.want = self.key
            self._hand_over()
            return
        if self.remote(key):
            self._hand_over()
            return
        if self.wedged:
            self.audio.put(RESTART)
            return

        def fetch() -> None:
            try:
                report = _throttled(lambda fraction: self.say("downloading", key, progress=fraction))
                asr.ensure(key, report)
            except Exception as exc:
                self.say("error", key, message=str(exc))
                self.want = self.key
                self._hand_over()
                return
            self._hand_over()
        threading.Thread(target=fetch, daemon=True).start()

    def suspend(self) -> None:
        self.suspended = True
        self._hand_over()

    def resume(self) -> None:
        self.suspended = False
        self._hand_over()

    @property
    def target(self) -> str | None:
        return self.want if self.remote(self.want) else (None if self.suspended else self.want)

    def changing(self) -> bool:
        return self.target != self.key

    def notify(self, state: str, message: str = "") -> None:
        self.say(state, self.key, **({"message": message} if message else {}))

    def apply(self) -> bool:
        """Install what a loader produced, or start loading what is wanted. Never waits for a model."""
        changed = self._collect()
        key = self.target
        if key == self.key or (key is not None and key == self.loading):
            return changed
        if isinstance(self.model, cleanup_model.Remote):
            self.model.close()
        if self.model is not None:
            self.model = None
            gc.collect()
            mx.clear_cache()
            changed = True
        self.key = None
        if key is None:
            if self.suspended and self.want:
                self.say("unloaded", self.want)
            self.events.log(f"{self.label}: {'unloaded' if self.suspended else 'off'}")
            return True
        if self.remote(key):
            self.model = (cleanup_model.Remote(key, self.notify, stale=lambda: self.want != key)
                          if self.kind == "cleanup" else self.remote_speech[key])
            self.key = key
            self.say("ready", key)
            self.events.log(f"{self.label}: {key}")
            return True
        self.say("loading", key)
        self.events.log(f"{self.label}: loading {key}")
        self.loading, self.failure = key, None
        threading.Thread(target=self._load, args=(key,), daemon=True).start()
        threading.Timer(LOAD_TIMEOUT_S, self._too_slow, args=(key,)).start()
        return changed

    def _collect(self) -> bool:
        changed = False
        while True:
            try:
                state, key, payload = self.results.get_nowait()
            except queue.Empty:
                return changed
            if key == self.loading:
                self.loading = None
            if state == "ready" and key == self.target:
                self.model, self.key = payload, key
                self.say("ready", key)
                self.events.log(f"{self.label}: {key} ready")
                changed = True
            elif state == "ready":
                del payload
                gc.collect()
                mx.clear_cache()
            elif key == self.want:
                self.failure = payload
                self.say("error", key, message=payload)
                self.events.log(f"{self.label}: {key} did not load: {payload}")
                self.want = self.key
                changed = True

    def _load(self, key: str) -> None:
        try:
            model = asr.load(key, CACHE_DIR)
            asr.warm_up(TimedSpeech(model))
        except Exception as exc:
            self.returned.add(key)
            self.results.put(("failed", key, str(exc)))
        else:
            self.returned.add(key)
            self.results.put(("ready", key, model))
        self._hand_over()

    def _too_slow(self, key: str) -> None:
        """A load that outlives the watchdog becomes a visible failure; its thread may never come back."""
        if self.loading != key or key in self.returned:
            return
        self.wedged = True
        self.results.put(("failed", key, "the speech model did not load"))
        self._hand_over()


def load_fallback():
    """Phonon-2 for a take the API or a Swift engine could not transcribe. Runs on the lane's own thread, which also
    decodes with it."""
    asr.ensure("phonon-2", lambda fraction: None)
    model = asr.load("phonon-2", CACHE_DIR)
    asr.warm_up(TimedSpeech(model))
    print("fallback: Phonon-2 loaded on this Mac", file=sys.stderr, flush=True)
    return model


def release_fallback() -> None:
    gc.collect()
    mx.clear_cache()
    print("fallback: Phonon-2 released", file=sys.stderr, flush=True)


def _throttled(report, every: float = 0.25):
    last = [0.0]

    def send(fraction: float) -> None:
        now = time.monotonic()
        if fraction >= 1.0 or now - last[0] >= every:
            last[0] = now
            report(fraction)
    return send


_IOKIT = ctypes.CDLL("/System/Library/Frameworks/IOKit.framework/IOKit")
_CF = ctypes.CDLL("/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation")
_IOKIT.IOServiceMatching.restype = ctypes.c_void_p
_IOKIT.IOServiceMatching.argtypes = [ctypes.c_char_p]
_IOKIT.IOServiceGetMatchingService.restype = ctypes.c_uint32
_IOKIT.IOServiceGetMatchingService.argtypes = [ctypes.c_uint32, ctypes.c_void_p]
_IOKIT.IORegistryEntryCreateCFProperty.restype = ctypes.c_void_p
_IOKIT.IORegistryEntryCreateCFProperty.argtypes = [ctypes.c_uint32, ctypes.c_void_p, ctypes.c_void_p, ctypes.c_uint32]
_IOKIT.IOObjectRelease.argtypes = [ctypes.c_uint32]
_CF.CFStringCreateWithCString.restype = ctypes.c_void_p
_CF.CFStringCreateWithCString.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32]
_CF.CFBooleanGetValue.restype = ctypes.c_bool
_CF.CFBooleanGetValue.argtypes = [ctypes.c_void_p]
_CF.CFRelease.argtypes = [ctypes.c_void_p]
_CLAMSHELL = _CF.CFStringCreateWithCString(None, b"AppleClamshellState", 0x08000100)


def lid_closed() -> bool:
    root = _IOKIT.IOServiceGetMatchingService(0, _IOKIT.IOServiceMatching(b"IOPMrootDomain"))
    if not root:
        return False
    value = _IOKIT.IORegistryEntryCreateCFProperty(root, _CLAMSHELL, None, 0)
    _IOKIT.IOObjectRelease(root)
    if not value:
        return False
    closed = _CF.CFBooleanGetValue(value)
    _CF.CFRelease(value)
    return closed


class NoMicrophone(RuntimeError):
    pass


class Recorder:
    """Opens the microphone and feeds every block to the take on disk and to the engine."""

    def __init__(self, wav: str | None, audio: queue.Queue, events: Events, takes: takes_module.Takes,
                 on_stop=None, on_cancel=None):
        self.wav, self.audio, self.events, self.takes = wav, audio, events, takes
        self.on_stop = on_stop or (lambda: None)
        self.on_cancel = on_cancel or (lambda: None)
        self.lock = threading.Lock()
        self.close_source = None
        self.stuck = False
        self.number = 0
        self.take: str | None = None
        self.heard = False
        self.microphone = ""
        self.devices = None

    @property
    def recording(self) -> bool:
        return self.close_source is not None

    def prepare(self) -> None:
        """Re-open CoreAudio before it is needed: doing it when the hotkey arrives costs the first words."""
        with self.lock:
            if self.close_source or self.wav:
                return
            try:
                sd._terminate()
                sd._initialize()
                self.devices = sd.query_devices()
            except Exception as exc:
                self.devices = None
                print(f"could not prepare the microphone: {exc}", file=sys.stderr, flush=True)

    def start(self, context: str) -> None:
        with self.lock:
            if self.close_source:
                return
            take = self.takes.begin(time.time())
            self.take = take
            self.audio.put(Job("start", (context, take)))
            try:
                if self.stuck:
                    raise RuntimeError("the microphone is stuck; the engine is restarting")
                self.close_source = self._open_file() if self.wav else self._open_microphone()
            except Exception as exc:
                self.take = None
                self.takes.resolve(take, takes_module.FAILED,
                                   str(exc) if isinstance(exc, NoMicrophone) else "The microphone did not start")
                self.audio.put(CANCEL)
                print(f"could not start recording: {exc}", file=sys.stderr, flush=True)
                self.events.send({"kind": "notice",
                                  "text": str(exc) if isinstance(exc, NoMicrophone) else "Microphone failed to start"})
                self.events.send({"kind": "state", "recording": False})
                self.events.send({"kind": "work", "pending": False})
                return
            self.number += 1
            self.heard = False
            threading.Timer(SILENT_AFTER_S, self._check_heard, args=(self.number,)).start()
        print(f"recording from {self.microphone}" if self.microphone else "recording", file=sys.stderr, flush=True)
        self.events.send({"kind": "state", "recording": True})

    def stop(self) -> None:
        with self.lock:
            if not self.close_source:
                return
            self._close()
            self.takes.end()
            self.audio.put(STOP)
            if self.stuck:
                self.audio.put(RESTART)
        print("stopped", file=sys.stderr, flush=True)
        self.events.send({"kind": "state", "recording": False})
        self.on_stop()
        threading.Thread(target=self.prepare, daemon=True).start()

    def cancel(self) -> None:
        with self.lock:
            if not self.close_source:
                return
            self.on_cancel()
            self._close()
            self.take = None
            self.takes.discard()
            markers = []
            while True:
                try:
                    item = self.audio.get_nowait()
                except queue.Empty:
                    break
                if not isinstance(item, Block):
                    markers.append(item)
            for item in markers:
                self.audio.put(item)
            self.audio.put(CANCEL)
            if self.stuck:
                self.audio.put(RESTART)
        print("cancelled", file=sys.stderr, flush=True)
        self.events.send({"kind": "state", "recording": False})
        threading.Thread(target=self.prepare, daemon=True).start()

    def _close(self) -> None:
        closing = threading.Thread(target=self.close_source, daemon=True)
        closing.start()
        closing.join(STOP_WAIT_S)
        self.close_source = None
        if closing.is_alive():
            self.stuck = True
            print("the microphone did not close: the engine restarts after this recording", file=sys.stderr, flush=True)

    def _check_heard(self, number: int) -> None:
        with self.lock:
            if not self.close_source or number != self.number or self.heard:
                return
        print(f"no sound from {self.microphone}", file=sys.stderr, flush=True)
        self.events.send({"kind": "notice", "text": f"No sound from {self.microphone}"})

    def _capture(self, block: np.ndarray) -> None:
        if not self.heard and np.any(block):
            self.heard = True
        self.takes.feed(block)
        self.audio.put(Block(time.time() - block.size / seg.SAMPLE_RATE, block))
        rms = float(np.sqrt(np.mean(block * block))) + 1e-9
        self.events.send({"kind": "level", "value": round(min(max((20 * math.log10(rms) + 60) / 50, 0.0), 1.0), 3)})

    def _open_microphone(self):
        devices = self.devices
        if devices is None:
            sd._terminate()
            sd._initialize()
            devices = sd.query_devices()
        self.devices = None
        built_in = next((i for i, d in enumerate(devices) if d["max_input_channels"] > 0
                         and d["name"].startswith("MacBook") and "Microphone" in d["name"]), None)
        device = built_in
        if built_in is None or lid_closed():
            device = sd.default.device[0]
            if device is None or device < 0 or device == built_in:
                raise NoMicrophone("Lid closed and no other microphone connected" if built_in is not None
                                   else "No microphone connected")
        self.microphone = devices[device]["name"]
        stream = sd.InputStream(device=device, samplerate=seg.SAMPLE_RATE, channels=1, dtype="float32",
                                blocksize=BLOCK, callback=lambda indata, *_: self._capture(indata[:, 0].copy()))
        stream.start()

        def close() -> None:
            stream.stop()
            stream.close()
        return close

    def _open_file(self):
        audio = read_audio(self.wav)
        closed = threading.Event()

        def play() -> None:
            started = time.monotonic()
            for i in range(0, len(audio), BLOCK):
                if closed.is_set():
                    return
                self._capture(audio[i:i + BLOCK])
                time.sleep(max(0.0, started + (i + BLOCK) / seg.SAMPLE_RATE - time.monotonic()))
            self.stop()
        threading.Thread(target=play, daemon=True).start()
        return closed.set


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--wav", help="on start, play this file at real time instead of opening the microphone")
    parser.add_argument("--asr", default="phonon-2", help="the speech model to load, a name the asr command takes")
    parser.add_argument("--takes", help="write recordings to this folder before the app says where they belong")
    args = parser.parse_args()
    if not is_engine(args.asr):
        parser.error(f"no speech engine is called {args.asr}")
    faulthandler.enable()

    events = Events()
    audio: queue.Queue = queue.Queue()
    control: queue.Queue = queue.Queue()
    work = Work(events)
    working = threading.Event()
    taken = [time.monotonic()]
    discarding = threading.Event()
    session: seg.Segmenter | None = None

    def stopped() -> None:
        """Right after a stop: work is pending while the main loop still has the take (a busy loop, or an engine
        elsewhere)."""
        end_stream()
        take = recorder.take
        work.update(lambda: take in open_takes)

    takes = takes_module.Takes(events)
    if args.takes:
        takes.configure(Path(args.takes).expanduser(), True)
    recorder = Recorder(args.wav, audio, events, takes, stopped, discarding.set)

    def tell(text: str) -> None:
        print(text, file=sys.stderr, flush=True)
        events.send({"kind": "notice", "text": text})

    def list_models() -> None:
        """The API's models for the cleanup model picker: `auto` first when it has it."""
        base = remote.api.base
        try:
            ids = remote.models(remote.api)
        except remote.Unavailable as exc:
            events.send({"kind": "models", "base": base, "models": [], "message": str(exc)})
            return
        events.send({"kind": "models", "base": base, "models": remote.choices(ids)})

    api_client = remote.Client(remote.api)
    swift = bridge.Bridge(events.send)
    api_stream = realtime.Stream(remote.api, notice=tell)
    apple_stream = bridge.Stream(swift, notice=tell)
    streams = (api_stream, apple_stream)
    streaming = [None]  # the stream the recording began, ended when it stops
    lane = remote.Lane(lambda phrase: audio.put(Job("heard", (phrase,))),
                       load_local=load_fallback, release_local=release_fallback, notice=tell)
    engine_failed: dict[str, str] = {}
    remote_speech = {remote.ENGINE: remote.Speech(lane, api_client, holds=True),
                     realtime.ENGINE: remote.Speech(lane, api_client, live=api_stream, partials=True),
                     **{engine: remote.Speech(lane, bridge.Client(swift, engine),
                                              live=apple_stream if engine == bridge.APPLE else None)
                        for engine in bridge.ENGINES}}
    speech_slot = ModelSlot("asr", events, control, audio, remote_speech)

    def begin_stream() -> None:
        """A recording starts: the stream of the speech it is heard by, if that has one, opens for it."""
        speech_wanted = remote_speech.get(speech_slot.want)
        streaming[0] = speech_wanted.live if speech_wanted is not None else None
        if streaming[0] is not None:
            streaming[0].begin()

    def end_stream() -> None:
        stream, streaming[0] = streaming[0], None
        if stream is not None:
            stream.end()

    cleanup_slot = ModelSlot("cleanup", events, control, audio)
    speech = TimedSpeech(None)
    stable = StablePrefix(TYPE_HOLD_S)
    dictations: dict[str, Dictation] = {}
    open_takes: list[str] = []
    numbers = [0]
    bench = cleanup_model.Bench(
        lambda phrase, results: events.send({"kind": "benchmark", "phrase": phrase, "results": results}))
    polishing = True
    benchmarking = False
    context = ""
    failure = {"mode": "raw", "retries": 0}
    compare: list[str] = []
    detector = [None]
    no_detector = [False]
    announced = [False]
    replay = {"file": "", "at": 0.0}
    catching_up = [False]
    queued_retakes: list[tuple[str, str]] = []
    cleanup_down = [None]  # the cleanup provider whose last phrase failed: no retries until it answers again

    def watch_for_stalls() -> None:
        reported = None
        while True:
            time.sleep(5)
            held = taken[0]
            if working.is_set() and time.monotonic() - held > STALL_S and reported != held:
                reported = held
                print(f"stalled: one item in hand for {time.monotonic() - held:.0f} s", file=sys.stderr, flush=True)
                faulthandler.dump_traceback(file=sys.stderr, all_threads=True)
                events.send({"kind": "stalled"})

    threading.Thread(target=watch_for_stalls, daemon=True).start()

    def resume() -> None:
        if speech_slot.suspended:
            speech_slot.resume()

    def read_commands() -> None:
        nonlocal polishing, benchmarking, context

        def comparing() -> None:
            bench.configure(cleanup_slot.want if benchmarking else None, compare)

        for line in sys.stdin:
            command, _, argument = line.strip().partition(" ")
            if command == "speech":
                swift.answer(argument)
                continue
            if command == "compare":
                compare[:] = [model for model in argument.split(",") if model]
                comparing()
                continue
            if command == "start":
                resume()
                begin_stream()
                recorder.start(context)
                if not recorder.recording:
                    end_stream()
                context = ""
                if isinstance(cleaner := cleanup_slot.model, cleanup_model.Remote) and not cleaner.stale():
                    cleaner.warm()
            elif command == "stop":
                recorder.stop()
            elif command == "cancel":
                recorder.cancel()
                end_stream()
            elif command == "hold":
                stable.hold_s = min(max(float(argument), 0.2), 3.0)
            elif command == "cleanup":
                cleanup_slot.request(None if argument == "off" else argument)
                comparing()
            elif command == "polish":
                polishing = argument != "off"
            elif command == "rules":
                cleanup_model.set_rules([name for name in argument.split(",") if name])
            elif command == "failure":
                mode, _, retries = argument.partition(" ")
                failure.update(mode=mode if mode in ("raw", "notify", "retry") else "raw",
                               retries=int(retries) if retries.isdigit() else 0)
            elif command == "corrections":
                numbers_said = argument.split()
                cleanup_model.set_corrections(int(numbers_said[0]) if numbers_said and numbers_said[0].isdigit() else None,
                                              int(numbers_said[1]) if len(numbers_said) > 1 and numbers_said[1].isdigit() else 2)
            elif command == "benchmark":
                benchmarking = argument == "on"
                comparing()
            elif command == "asr" and is_engine(argument):
                resume()
                speech_slot.request(argument)
            elif command == "unload":
                recorder.stop()
                speech_slot.suspend()
                lane.release()
            elif command == "api":
                try:
                    config = json.loads(argument)
                    moved = remote.api.update(config.get("base"), config.get("key_env"), config.get("name"))
                    model_changed = config.get("model") and config.get("model") != api_client.model
                    api_client.configure(config.get("model"), config.get("timeout_s"))
                    swift.timeout_s = api_client.timeout_s
                    lane.configure(config.get("fallback"))
                    if moved or model_changed:
                        api_stream.configure(config.get("model"))
                except Exception as exc:
                    print(f"api: {exc}", file=sys.stderr, flush=True)
            elif command == "models":
                threading.Thread(target=list_models, daemon=True).start()
            elif command == "timeout":
                try:
                    cleanup_model.set_timeout(float(argument))
                except ValueError:
                    pass
            elif command in ("instructions", "context", "rewrite", "retake"):
                payload = argument
                identifier = ""
                if command in ("rewrite", "retake"):
                    identifier, _, payload = argument.partition(" ")
                try:
                    text = json.loads(payload)
                    if not isinstance(text, str):
                        raise ValueError("not a string")
                except Exception as exc:
                    cleanup_slot.say("error", cleanup_slot.key, message=f"{command}: {exc}")
                else:
                    if command == "instructions":
                        cleanup_model.set_instructions(text)
                    elif command == "context":
                        context = text
                    elif command == "rewrite":
                        audio.put(Job("rewrite", (identifier, text)))
                    else:
                        resume()
                        audio.put(Job("retake", (identifier, text)))
            elif command == "takes":
                mode, _, directory = argument.partition(" ")
                takes.configure(Path(directory).expanduser(), mode == "keep")

    def commands_then_quit() -> None:
        try:
            read_commands()
        finally:
            recorder.stop()
            audio.put(QUIT)

    threading.Thread(target=commands_then_quit, daemon=True).start()
    events.send({"kind": "state", "recording": False})
    threading.Thread(target=recorder.prepare, daemon=True).start()

    started = time.perf_counter()
    mx.set_cache_limit(256 << 20)

    def find_voices() -> None:
        """The voice detector is a download on a first run: the main loop must not wait for it."""
        try:
            detector[0] = seg.Vad(seg.ensure_vad(CACHE_DIR))
        except Exception as exc:
            no_detector[0] = True
            print(f"the voice detector did not load: {exc}", file=sys.stderr, flush=True)
        audio.put(CONTROL)

    threading.Thread(target=find_voices, daemon=True).start()
    speech_slot.request(args.asr)

    def send(event: dict) -> None:
        events.send(event)
        print(f"{event['kind']:7} {speech.decode_ms:4.0f} ms for {speech.audio_s:4.1f} s  {event['text']}",
              file=sys.stderr, flush=True)

    def numbered() -> int:
        numbers[0] += 1
        return numbers[0]

    def on_partial(text: str) -> None:
        if discarding.is_set():
            return
        send({"kind": "partial", "text": text})
        if (cleanup_slot.model is None and not catching_up[0] and not lane.pending()
                and (typed := stable.update(text, speech.audio_s))):
            send({"kind": "type", "text": typed, "final": False})

    def on_final(text: str, timing: seg.Timing, samples: np.ndarray, take: str, via: str | None = None) -> None:
        if discarding.is_set():
            return
        dictation = dictations.get(take)
        if dictation is None:
            dictation = dictations[take] = Dictation(numbered())
        late = catching_up[0]
        if replay["file"]:
            heard = [{"file": replay["file"], "start_s": round(timing.started - replay["at"], 3),
                      "end_s": round(timing.started - replay["at"] + timing.speech_s, 3)}]
        else:
            heard = takes.locate(timing.started, timing.started + timing.speech_s)
        phrase = dictation.claim()
        before = dictation.before()
        final = {"kind": "final", "text": text}
        cleanup = None
        if cleanup_slot.changing():
            cleanup_slot.apply()  # a change in Settings counts from this phrase on, however far behind the loop is
        decided = "no cleanup"
        if cleaner := cleanup_slot.model:
            at = time.perf_counter()
            edited = None
            down = cleanup_down[0] == cleaner.key
            retries = failure["retries"] if failure["mode"] == "retry" and not down else 0
            if cleanup_model.corrections() and dictation.text() and cleanup_model.may_correct(text):
                rewritten, stats, edit = cleaner.correct(text, before, dictation.text(), retries)
                if edit and (changed := dictation.apply(edit)):
                    edited = {"phrases": [{"id": id, "text": new} for id, new in changed], "text": dictation.text()}
                    cleaner.trace["edit"]["phrases"] = edited["phrases"]
            else:
                rewritten, stats = cleaner.rewrite(text, before, retries)
            ms = (time.perf_counter() - at) * 1000
            cleanup = stats._replace(ms=round(ms))._asdict()
            final = {"kind": "final", "text": rewritten, "raw": text,
                     "cleanup_ms": 0.0 if stats.skipped else round(ms, 1),
                     "correction": dict(cleaner.trace, ms=round(ms))}
            if stats.failed and failure["mode"] != "raw":
                final["text"] = ""
                final["failed"] = stats.error
                takes.hold(take)
            if edited:
                final["edit"] = edited
            print(f"cleanup {ms:5.0f} ms  {cleaner.note}", file=sys.stderr, flush=True)
            if stats.failed:
                cleanup_down[0] = cleaner.key
                tries = f"{cleaner.tries} {'try' if cleaner.tries == 1 else 'tries'}"
                decided = (f"cleanup by {stats.provider} failed after {tries} in {ms:.0f} ms: {stats.error}; "
                           + ("typed as heard" if failure["mode"] == "raw" else "nothing typed, in History with Retry"))
            elif stats.skipped:
                decided = "cleanup not needed"
            else:
                if cleaner.tries:
                    cleanup_down[0] = None
                decided = (f"cleanup by {stats.provider} not used ({stats.error}); typed as heard" if stats.error else
                           f"cleaned by {stats.provider}:{stats.model}"
                           + (f" (answered by {stats.served})" if stats.served and stats.served != stats.model else "")
                           + f" in {ms:.0f} ms" + ("; it corrected earlier phrases" if edited else ""))
            if down and failure["mode"] == "retry" and failure["retries"]:
                decided += f" (no retries: {cleaner.name} failed the phrase before)"
        final["id"] = phrase
        final["session"] = dictation.number
        final["take"] = take
        if late:
            final["late"] = True
        final["timing"] = {"speech_ms": round(timing.speech_s * 1000),
                           "endpoint_ms": round((timing.closed - timing.last_speech) * 1000),
                           "queue_ms": round((timing.decode_at - timing.closed) * 1000),
                           "decode_ms": round((timing.decoded - timing.decode_at) * 1000),
                           "cleanup": cleanup,
                           "total_ms": round((time.time() - timing.last_speech) * 1000)}
        if via:
            final["timing"]["via"] = via
        if heard:
            final["audio"] = heard
        send(final)
        if not late:
            send({"kind": "type", "text": final["text"], "final": True})
        by = via or (speech_slot.key if not speech.deferred or replay["file"] else "phonon-2 on this Mac")
        events.log(f"phrase {phrase}: heard by {by}; {decided}; "
                   + ("a retake, for History only" if replay["file"] else
                      "late: it came back after the recording stopped" if late else "sent to type"), take)
        stable.reset()
        dictation.add(phrase, final["text"])
        if cleanup is not None and not cleanup["skipped"] and not cleanup["failed"]:
            bench.submit(phrase, text, before)

    def whole(text: str) -> tuple[str, dict | None, dict | None]:
        if cleanup_slot.changing():
            cleanup_slot.apply()
        cleaner = cleanup_slot.model
        if cleaner is None:
            return text, None, None
        at = time.perf_counter()
        written, stats = cleaner.whole(text)
        ms = (time.perf_counter() - at) * 1000
        print(f"whole   {ms:5.0f} ms  {len(text)} chars", file=sys.stderr, flush=True)
        return written, stats._replace(ms=round(ms))._asdict(), dict(cleaner.trace, ms=round(ms))

    def finish_dictation(take: str) -> bool:
        """Polish what a take said and report it. False when the take said nothing."""
        dictation = dictations.pop(take, None)
        if dictation is None or not dictation.phrases:
            return False
        said = dictation.text()
        text, cost, trace = (whole(said) if polishing else (said, None, None))
        events.send({"kind": "session", "session": dictation.number, "take": take, "text": text, "heard": said,
                     "phrases": [phrase for phrase, _ in dictation.phrases],
                     "polished": bool(cost) and not cost["error"], "timing": cost, "correction": trace})
        events.log("polish: " + ("off" if not polishing else "no cleanup" if cost is None else
                                 f"not used ({cost['error']})" if cost["error"] else
                                 f"no change in {cost['ms']} ms" if text == said else
                                 f"rewrote the recording in {cost['ms']} ms"), take)
        return True

    def close_take(take: str, state: str, reason: str = "") -> None:
        dictations.pop(take, None)
        if take in open_takes:
            open_takes.remove(take)
        takes.resolve(take, state, reason)

    def deliver(take: str) -> None:
        """Everything this take said is decoded: polish it, report it and release its audio."""
        said = finish_dictation(take)
        close_take(take, takes_module.DONE if said else takes_module.EMPTY)

    def settle() -> None:
        """The main loop is done for now: work is pending only while a stopped take or a retake still waits."""
        waiting = [take for take in open_takes if not (take == recorder.take and recorder.recording)]
        work.set(bool(waiting or queued_retakes))

    def fail_takes(reason: str) -> None:
        for take in list(open_takes):
            if take == recorder.take and recorder.recording:
                continue
            session.forget(take)
            lane.forget(take)
            for stream in streams:
                stream.forget(take)
            engine_failed.pop(take, None)
            close_take(take, takes_module.FAILED, reason)
        for take, _ in queued_retakes:
            events.send({"kind": "retake", "take": take, "failed": reason})
        queued_retakes.clear()
        settle()

    def deliver_waiting() -> None:
        """Takes whose audio waited for a model are transcribed in the order they were spoken."""
        if session is None or not speech.ready or session.vad is None:
            return
        try:
            catching_up[0] = not recorder.recording and session.pending.size > 0
            session.catch_up()
            if not recorder.recording:
                session.finish()
            for take in session.waiting():
                catching_up[0] = take != recorder.take or not recorder.recording
                session.drain(take)
        finally:
            catching_up[0] = False
        for take in list(open_takes):
            if take == recorder.take and recorder.recording:
                continue
            conclude(take)
        settle()

    def conclude(take: str) -> None:
        """A stopped take whose phrases are all back: delivered, or failed when its engine failed it."""
        if (take == recorder.take and recorder.recording) or lane.pending(take):
            return
        reason = engine_failed.pop(take, None)
        lane.close(take)
        if reason is None:
            deliver(take)
        else:
            close_take(take, takes_module.FAILED, reason)

    def heard(phrase: remote.Phrase) -> None:
        """A phrase back from its engine elsewhere (or from this Mac standing in), in the order it was spoken."""
        take = phrase.take
        lane.done(phrase)
        if take not in open_takes:
            return
        recording_it = take == recorder.take and recorder.recording
        if phrase.error:
            if take not in engine_failed:
                engine_failed[take] = phrase.error
                tell(phrase.error)
        elif phrase.text and take not in engine_failed:
            started, last_speech, closed = phrase.meta
            speech.decode_ms = (phrase.answered_at - phrase.sent_at) * 1000
            speech.audio_s = len(phrase.audio) / seg.SAMPLE_RATE
            catching_up[0] = not recording_it
            try:
                on_final(phrase.text, seg.Timing(speech.audio_s, started, last_speech, closed, phrase.sent_at,
                                                 phrase.answered_at), phrase.audio, take, phrase.via)
            finally:
                catching_up[0] = False
        if stable.typed and not recording_it and not lane.pending(take):
            send({"kind": "type", "text": " ".join(stable.typed), "final": True})
            stable.reset()
        conclude(take)
        settle()

    def retake(take: str, path: str) -> None:
        """Transcribe a saved take again, under the history entry that asked for it."""
        try:
            samples = read_audio(path)
        except Exception as exc:
            events.send({"kind": "retake", "take": take, "failed": str(exc)})
            return
        base = time.time() - len(samples) / seg.SAMPLE_RATE
        replay.update(file=path, at=base)
        dictations[take] = Dictation(numbered())
        now = TimedSpeech(speech.speech.blocking()) if speech.deferred else speech
        again = seg.Segmenter(now, seg.Vad(seg.ensure_vad(CACHE_DIR)), on_final=on_final)
        again.take = take
        try:
            catching_up[0] = True
            for i in range(0, len(samples), BLOCK):
                chunk = samples[i:i + BLOCK]
                again.feed(chunk, base + (i + len(chunk)) / seg.SAMPLE_RATE)
            again.finish()
            said = finish_dictation(take)
        except remote.Unavailable as exc:
            dictations.pop(take, None)
            events.send({"kind": "retake", "take": take, "failed": str(exc)})
            return
        finally:
            catching_up[0] = False
            replay.update(file="", at=0.0)
            if now is not speech:
                lane.release()
        events.send({"kind": "retake", "take": take, "said": said})

    session = seg.Segmenter(speech, None, on_partial=on_partial, on_final=on_final)
    try:
        while True:
            working.clear()
            block = audio.get()
            taken[0] = time.monotonic()
            working.set()
            if block is QUIT:
                break
            if block is CONTROL:
                while True:
                    try:
                        slot = control.get_nowait()
                    except queue.Empty:
                        break
                    if slot is speech_slot and slot.key and slot.changing():  # the engine leaving ends its phrase
                        session.finish()
                        stable.reset()
                    if slot.apply() and slot is speech_slot:
                        speech.speech = slot.model
                        gc.collect()
                        mx.clear_cache()
                if session.vad is None and detector[0] is not None:
                    session.vad = detector[0]
                if not announced[0] and speech.ready and session.vad is not None:
                    announced[0] = True
                    print(f"ready in {time.perf_counter() - started:.1f} s", file=sys.stderr, flush=True)
                    events.send({"kind": "ready", "cues": cleanup_model.CUES,
                                 "starting_cues": cleanup_model.STARTING_CUES})
                if no_detector[0]:
                    fail_takes("The voice detector did not load")
                if speech_slot.failure:
                    speech_slot.failure = None
                    fail_takes("The speech model did not load")
                deliver_waiting()
                while queued_retakes and speech.ready:
                    retake(*queued_retakes.pop(0))
                    settle()
            elif block is STOP:
                session.finish()
                take = recorder.take
                lane.send_held(take)  # after stop: the recording's phrases go out now
                if stable.typed and not lane.pending(take):
                    send({"kind": "type", "text": " ".join(stable.typed), "final": True})
                    stable.reset()
                if take is None or take not in open_takes:
                    work.done()
                elif no_detector[0]:
                    fail_takes("The voice detector did not load")
                elif speech.ready and session.vad is not None:
                    deliver_waiting()
                    if not lane.pending(take):
                        work.done()
                elif speech_slot.loading or (session.vad is None and not no_detector[0]):
                    work.set(True)
                else:
                    fail_takes("The speech model did not load")
            elif block is RESTART:
                fail_takes("The engine restarted")
                takes.close()
                swift.discard()
                events.send({"kind": "restart"})
                os._exit(0)
            elif block is CANCEL:
                session.discard()
                stable.reset()
                if open_takes:
                    cancelled = open_takes[-1]
                    dictations.pop(cancelled, None)
                    open_takes.remove(cancelled)
                    lane.forget(cancelled)
                    for stream in streams:
                        stream.forget(cancelled)
                work.done()
                discarding.clear()
            elif isinstance(block, Job):
                if block.kind == "start":
                    spoken_into, take = block.data
                    dictations[take] = Dictation(numbered(), spoken_into)
                    open_takes.append(take)
                    session.take = take
                    heard_by = (speech_slot.key if speech_slot.key == speech_slot.want
                                else f"{speech_slot.key or 'none'}, switching to {speech_slot.want}")
                    events.log(f"recording: speech {heard_by}, cleanup {cleanup_slot.want or 'off'}", take)
                    if getattr(speech.speech, "holds", False):
                        lane.hold(take)  # after stop: its phrases wait for the end of the recording
                elif block.kind == "retake":
                    if speech.ready:
                        retake(*block.data)
                    else:
                        queued_retakes.append(block.data)
                        work.set(True)
                elif block.kind == "heard":
                    heard(*block.data)
                else:
                    identifier, text = block.data
                    written, cost, trace = whole(text)
                    events.send({"kind": "rewritten", "id": identifier, "text": written, "timing": cost,
                                 "correction": trace})
            else:
                session.feed(block.samples, block.at)
    except (KeyboardInterrupt, BrokenPipeError):
        pass
    fail_takes("Iridium Live quit")
    takes.close()
    swift.discard()
    os._exit(0)


if __name__ == "__main__":
    main()
