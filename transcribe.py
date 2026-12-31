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
"""Transcribe a meeting's audio file with Phonon-2, Parakeet or TinyASR on this Mac, or at the API, for MeetingKit (run
by Sources/FileTranscriber.swift):

    uv run --quiet --script transcribe.py --asr phonon-2|parakeet|tinyasr:LANGUAGE|api [--api '{"base", "key_env",
                                          "name", "model", "timeout_s"}'] FILE

FILE is a 16 kHz mono 16-bit WAV of any length, read a second at a time. Silero VAD splits it into phrases as dictation
does (segmenter.py) and each phrase is transcribed, up to four at once at the API, all given back in spoken order. A
phrase's words share its span (from its start, as long as its audio) in proportion to their length. One JSON object per
line on stdout:
    {"kind": "progress", "value": 0.42}                                    seconds of audio done, of all of it
    {"kind": "done", "language": "en", "words": [{"text": "Hello,", "start": 0.51, "end": 0.8}, ...]}   then exit 0
    {"kind": "error", "message": "plain words"}                            then exit 1
Diagnostics go to stderr. The dependencies are live.py's, so uv runs both in one environment.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import traceback
import wave
from collections import deque
from concurrent.futures import Future, ThreadPoolExecutor
from pathlib import Path

os.environ.setdefault("USE_TORCH", "0")

import numpy as np

import asr
import remote
import segmenter as seg

CACHE_DIR = Path.home() / ".cache" / "iridium-live"
BLOCK = seg.SAMPLE_RATE  # samples read at a time
AT_ONCE = 4  # phrases under way together at the API
LANGUAGE = "en"
NAMES = {"phonon-2": "Phonon-2", "parakeet": "Parakeet", "tinyasr": "TinyASR"}


class Failed(Exception):
    """What went wrong, in plain words: the app shows it."""


def say(event: dict) -> None:
    print(json.dumps(event), flush=True)


def spread(text: str, start: float, seconds: float) -> list[dict]:
    """A phrase's words over its span, each as long as its share of the characters."""
    words = text.split()
    total = sum(len(word) for word in words)
    timed, at = [], 0
    for word in words:
        timed.append({"text": word, "start": round(start + seconds * at / total, 3),
                      "end": round(start + seconds * (at + len(word)) / total, 3)})
        at += len(word)
    return timed


class Phrases:
    """What the segmenter talks to: each closed phrase goes to `transcribe`, up to `at_once` of them under way
    together, and comes back as words in spoken order."""

    ready = True
    deferred = True

    def __init__(self, transcribe, at_once: int = 1):
        self.transcribe = transcribe
        self.at_once = at_once
        self.pool = ThreadPoolExecutor(at_once)
        self.under_way: deque[tuple[float, float, Future]] = deque()
        self.words: list[dict] = []

    def submit(self, audio: np.ndarray, take, meta) -> None:
        while len(self.under_way) >= self.at_once:
            self._collect()
        self.under_way.append((meta[0], len(audio) / seg.SAMPLE_RATE, self.pool.submit(self.transcribe, audio)))

    def done_s(self, read_s: float) -> float:
        """How much of the audio is transcribed: up to the first phrase still under way."""
        while self.under_way and self.under_way[0][2].done():
            self._collect()
        return min(read_s, self.under_way[0][0]) if self.under_way else read_s

    def finish(self) -> list[dict]:
        while self.under_way:
            self._collect()
        self.pool.shutdown()
        return self.words

    def close(self) -> None:
        self.pool.shutdown(wait=False, cancel_futures=True)

    def _collect(self) -> None:
        start, seconds, future = self.under_way.popleft()
        self.words.extend(spread(future.result(), start, seconds))


def open_audio(path: str) -> wave.Wave_read:
    name = Path(path).name
    try:
        audio = wave.open(path, "rb")
    except OSError as exc:
        raise Failed(f"{name} could not be read: {exc.strerror or exc}") from None
    except (EOFError, wave.Error):
        raise Failed(f"{name} is not a WAV file") from None
    if audio.getframerate() != seg.SAMPLE_RATE or audio.getsampwidth() != 2:
        audio.close()
        raise Failed(f"{name} is {audio.getframerate()} Hz {8 * audio.getsampwidth()}-bit, not 16 kHz 16-bit")
    return audio


def transcribe_file(audio: wave.Wave_read, phrases: Phrases, vad, progress) -> list[dict]:
    """The words of the whole file in spoken order. `progress(fraction)` hears how much is done."""
    channels, total_s = audio.getnchannels(), audio.getnframes() / seg.SAMPLE_RATE
    segmenter = seg.Segmenter(phrases, vad)
    read, done_s = 0, 0.0
    try:
        while data := audio.readframes(BLOCK):
            block = np.frombuffer(data, dtype="<i2").astype(np.float32) / 32768.0
            if channels > 1:
                block = block.reshape(-1, channels).mean(axis=1)
            segmenter.feed(block, read / seg.SAMPLE_RATE)  # where the block starts in the file
            read += len(block)
            done_s = max(done_s, phrases.done_s(read / seg.SAMPLE_RATE))  # a phrase opens back at its preroll
            progress(done_s / total_s)
        segmenter.finish()
        words = phrases.finish()
    finally:
        phrases.close()
    if total_s:
        progress(1.0)
    return words


def engine(name: str, api: str):
    """The engine's way to transcribe one phrase, and how many phrases it takes at once."""
    if name == remote.ENGINE:
        config = json.loads(api or "{}")
        remote.api.update(config.get("base"), config.get("key_env"), config.get("name"))
        if not remote.api.key():
            raise Failed(f"{remote.api.name}: no key")
        client = remote.Client(remote.api)
        client.configure(config.get("model"), config.get("timeout_s"))
        return client.transcribe, AT_ONCE
    try:
        asr.ensure(name, lambda fraction: print(f"downloading {name}: {fraction:.0%}", file=sys.stderr, flush=True))
        model = asr.load(name, CACHE_DIR)
    except Exception as exc:
        raise Failed(f"{NAMES[name.partition(':')[0]]} did not load: {exc}") from None

    def decode(audio: np.ndarray) -> str:
        try:
            return model.transcribe_array(audio)[0]
        except Exception as exc:
            raise Failed(f"This Mac could not transcribe: {exc}") from None
    return decode, 1


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--asr", required=True)
    parser.add_argument("--api", default="{}", help='the API: {"base", "key_env", "name", "model", "timeout_s"}')
    parser.add_argument("file")
    args = parser.parse_args()
    if args.asr != remote.ENGINE and asr.repo(args.asr) is None:
        parser.error(f"no speech engine is called {args.asr}")
    shown = [-1.0]

    def progress(fraction: float) -> None:
        value = round(min(max(fraction, 0.0), 1.0), 2)
        if value > shown[0]:
            shown[0] = value
            say({"kind": "progress", "value": value})

    try:
        with open_audio(args.file) as audio:
            transcribe, at_once = engine(args.asr, args.api)
            try:
                vad = seg.Vad(seg.ensure_vad(CACHE_DIR))
            except Exception as exc:
                raise Failed(f"The voice detector did not load: {exc}") from None
            print(f"{args.asr}: {audio.getnframes() / seg.SAMPLE_RATE:.0f} s of audio", file=sys.stderr, flush=True)
            words = transcribe_file(audio, Phrases(transcribe, at_once), vad, progress)
    except (Failed, remote.Unavailable) as exc:
        say({"kind": "error", "message": str(exc)})
        return 1
    except Exception as exc:
        traceback.print_exc()
        say({"kind": "error", "message": f"The transcription failed: {exc}"})
        return 1
    print(f"{args.asr}: {len(words)} words", file=sys.stderr, flush=True)
    say({"kind": "done", "language": args.asr.partition(":")[2] or LANGUAGE, "words": words})
    return 0


if __name__ == "__main__":
    code = main()
    sys.stdout.flush()
    os._exit(code)  # a phrase still under way at the API when another failed does not hold up the exit
