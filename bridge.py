"""Swift engines in dictation: the app transcribes for the engine (Sources/SpeechBridge.swift).

Requests leave as events (stdout), kind "speech", numbered in "request", unique in the engine process:
    {"op": "file", "request": 7, "engine": "elevenlabs", "file": "/…/7.wav"}   transcribe this phrase (16 kHz mono
                                                                             16-bit WAV), deleted once answered or
                                                                             timed out
    {"op": "open", "request": 8, "engine": "apple"}                          an Apple stream for one phrase starts
    {"op": "audio", "request": 8, "pcm": "<base64>"}                         more of its audio: int16 LE, mono, 16 kHz
    {"op": "commit", "request": 8}                                           it closed and all its audio went: answer
    {"op": "drop", "request": 8}                                             discard it, no answer wanted
Answers arrive as commands (stdin): `speech 7 {"text": "hello there"}` the final text (may be empty),
`speech 8 {"caption": "hello th"}` a caption of an open stream, `speech 7 {"error": "No ElevenLabs key"}` failed.

A request that fails or is not answered within the speech timeout raises remote.Unavailable, so the lane (remote.py)
falls back as it does for the API. Apple gives captions through its stream; when the stream fails, that phrase and
the rest of the take go to Apple as file requests. The cloud engines get file requests only: a caption would cost a
request each.
"""
from __future__ import annotations

import base64
import itertools
import json
import shutil
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import NamedTuple

import numpy as np

import remote
from segmenter import SAMPLE_RATE

APPLE = "apple"
ENGINES = {APPLE: "Apple", "elevenlabs": "ElevenLabs v2", "elevenlabs-v3": "ElevenLabs v3",
           "assemblyai": "AssemblyAI", "deepgram": "Deepgram"}


class Answer(NamedTuple):
    text: str
    round_trip_ms: int


class Bridge:
    """The engine's side of the app's speech: request numbers, unique in this process, and the answers to them."""

    def __init__(self, send, timeout_s: float = 8.0):
        self.send = send  # one event to the app
        self.timeout_s = timeout_s  # the speech timeout: the longest wait for one phrase
        self.lock = threading.Lock()
        self.numbers = itertools.count(1)
        self.waiting: dict[int, object] = {}
        self.files: Path | None = None

    def request(self, on_answer) -> int:
        """A new request number; `on_answer(answer)` hears each answer to it until `close`."""
        with self.lock:
            number = next(self.numbers)
            self.waiting[number] = on_answer
        return number

    def close(self, number: int) -> None:
        with self.lock:
            self.waiting.pop(number, None)

    def answer(self, argument: str) -> None:
        """One `speech N {...}` command from the app, handed to the request that waits for it."""
        number, _, payload = argument.partition(" ")
        try:
            number, answer = int(number), json.loads(payload)
        except ValueError:
            answer = None
        if not isinstance(answer, dict):
            print(f"speech: not an answer: {argument[:120]}", file=sys.stderr, flush=True)
            return
        with self.lock:
            on_answer = self.waiting.get(number)
        if on_answer is not None:
            on_answer(answer)

    def folder(self) -> Path:
        """Where file requests are written: a folder of this process's own."""
        with self.lock:
            if self.files is None:
                self.files = Path(tempfile.mkdtemp(prefix="iridium-speech-"))
            return self.files

    def discard(self) -> None:
        """The engine is going: no phrase's audio stays on disk."""
        with self.lock:
            folder, self.files = self.files, None
        if folder is not None:
            shutil.rmtree(folder, ignore_errors=True)


class Client:
    """A Swift engine for closed phrases, each sent to the app as a `file` request. What the lane asks of
    remote.Client: `transcribe`, `engine`, `name` and `timeout_s`."""

    def __init__(self, bridge: Bridge, engine: str):
        self.bridge = bridge
        self.engine = engine
        self.name = ENGINES[engine]

    @property
    def timeout_s(self) -> float:
        return self.bridge.timeout_s

    def transcribe(self, samples: np.ndarray) -> str:
        """The phrase's text. Raises remote.Unavailable when the app fails it or does not answer in time."""
        answered = threading.Event()
        answer: dict = {}

        def hear(reply: dict) -> None:
            if "text" in reply or "error" in reply:
                answer.update(reply)
                answered.set()

        timeout_s = self.timeout_s
        number = self.bridge.request(hear)
        try:
            path = self.bridge.folder() / f"{number}.wav"
            path.write_bytes(remote.wav_bytes(samples))
        except OSError as exc:
            self.bridge.close(number)
            raise remote.Unavailable(f"{self.name}: the phrase could not be written ({exc.strerror or exc})") from None
        try:
            self.bridge.send({"kind": "speech", "op": "file", "request": number, "engine": self.engine,
                              "file": str(path)})
            answered.wait(timeout_s)
        finally:
            self.bridge.close(number)
            path.unlink(missing_ok=True)
        if not answered.is_set():
            raise remote.Unavailable(f"{self.name} did not answer in {timeout_s:g} s")
        if "error" in answer:
            raise remote.Unavailable(str(answer["error"] or f"{self.name} failed"))
        return " ".join(str(answer.get("text") or "").split())


class Request:
    """One phrase on Apple's stream: open while the segmenter still adds audio, then committed, then answered."""

    def __init__(self, key):
        self.key = key  # (take, started), as the segmenter names the phrase
        self.number = 0
        self.opened = False
        self.sent = 0  # samples sent
        self.over = False  # dropped: nothing more of it goes out
        self.caption: tuple[str, float] | None = None  # the newest caption not handed out yet, and its audio seconds
        self.done = threading.Event()
        self.text = ""
        self.error: BaseException | None = None
        self.sent_at = 0.0


class Stream:
    """Apple's on-device speech in the app, a stream per phrase, with captions: the interface realtime.Stream gives
    the lane (remote.py). Safe to call from any thread."""

    ENGINE = APPLE

    def __init__(self, bridge: Bridge, notice=None):
        self.bridge = bridge
        self.name = ENGINES[APPLE]
        self.notice = notice or (lambda text: None)
        self.lock = threading.Lock()
        self.sending = threading.Lock()  # a request's open, audio, commit and drop leave in that order
        self.order: list[Request] = []  # opened and not answered, in the order they were spoken
        self.down: str | None = None  # why the stream gave up; cleared when the next recording starts

    def begin(self) -> None:
        """A recording starts: try the stream again if it gave up on the last take."""
        with self.lock:
            self.down = None

    def end(self) -> None:
        """The recording stopped. Nothing stays open: the app opens a stream per phrase and ends it with the final."""

    def offer(self, audio: np.ndarray, phrase) -> tuple[str, float] | None:
        """Never waits. The open phrase's audio not sent yet goes out; returns its newest caption not handed out yet:
        the text and the seconds of audio it is about."""
        with self.lock:
            if self.down is not None:
                return None
            request = self._request(phrase)
            caption, request.caption = request.caption, None
        self._send(request, audio)
        return caption

    def transcribe(self, samples: np.ndarray, timeout_s: float = 8.0, phrase=None) -> Answer:
        """The phrase closed: the rest of its audio and the commit go out; waits for its final text."""
        deadline = time.monotonic() + timeout_s
        with self.lock:
            if self.down is not None:
                raise remote.Unavailable(self.down)
            request = self._request(phrase)
        self._send(request, samples, commit=True)
        if not request.done.wait(max(0.0, deadline - time.monotonic())):
            raise TimeoutError(f"{self.name} did not answer in {timeout_s:g} s")
        if request.error is not None:
            raise request.error
        return Answer(request.text, round((time.monotonic() - request.sent_at) * 1000))

    def forget(self, take) -> None:
        """A cancelled or failed take: the app drops its phrases."""
        with self.lock:
            dropped = [request for request in self.order if request.key and request.key[0] == take]
            self.order = [request for request in self.order if request not in dropped]
        for request in dropped:
            self._drop(request, remote.Unavailable("dropped"))

    def give_up(self, reason: BaseException | str) -> None:
        """The stream failed this take: what waits and what comes until the next recording fails at once, so the lane
        sends those phrases as file requests. Says so once."""
        reason = reason if isinstance(reason, str) else self._explain(reason)
        with self.lock:
            if self.down is not None:
                return
            self.down = reason
            waiting, self.order = self.order, []
        print(f"apple stream: {reason}", file=sys.stderr, flush=True)
        self.notice(f"{reason}: no captions from {self.name} until the next recording")
        for request in waiting:
            self._drop(request, remote.Unavailable(reason))

    def _explain(self, exc: BaseException) -> str:
        if isinstance(exc, (remote.Unavailable, TimeoutError)) and str(exc):
            return str(exc)
        return f"{self.name} failed: {exc}"

    def _request(self, phrase) -> Request:
        """Under the lock: the request for this phrase, new at the end of the order if there is none."""
        if phrase is not None:
            for request in self.order:
                if request.key == phrase:
                    return request
        request = Request(phrase)
        request.number = self.bridge.request(lambda answer: self._answered(request, answer))
        self.order.append(request)
        return request

    def _send(self, request: Request, audio: np.ndarray, commit: bool = False) -> None:
        with self.sending:
            if request.over:
                return
            if not request.opened:
                request.opened = True
                self.bridge.send({"kind": "speech", "op": "open", "request": request.number, "engine": self.ENGINE})
            if len(audio) > request.sent:
                pcm = remote.pcm16(audio[request.sent:])
                request.sent = len(audio)
                self.bridge.send({"kind": "speech", "op": "audio", "request": request.number,
                                  "pcm": base64.b64encode(pcm).decode()})
            if commit:
                request.sent_at = time.monotonic()
                self.bridge.send({"kind": "speech", "op": "commit", "request": request.number})

    def _drop(self, request: Request, error: BaseException) -> None:
        """Nothing more of it goes out, the app discards it, and whoever waits for it hears `error`."""
        with self.sending:
            if request.opened and not request.over:
                self.bridge.send({"kind": "speech", "op": "drop", "request": request.number})
            request.over = True
        self.bridge.close(request.number)
        request.error = error
        request.done.set()

    def _answered(self, request: Request, answer: dict) -> None:
        """An answer from the app, on the thread that reads its commands."""
        if "error" in answer:
            with self.lock:
                current = request in self.order
            if current:
                with self.sending:
                    request.over = True  # the app ended this one: not even a drop goes out for it
                self.give_up(str(answer["error"] or f"{self.name} failed"))
        elif "caption" in answer:
            text = " ".join(str(answer["caption"] or "").split())
            with self.lock:
                if text and request in self.order:
                    request.caption = (text, request.sent / SAMPLE_RATE)
        elif "text" in answer:
            with self.lock:
                if request not in self.order:
                    return  # dropped or given up
                self.order.remove(request)
            self.bridge.close(request.number)
            request.text = " ".join(str(answer["text"] or "").split())
            request.done.set()
