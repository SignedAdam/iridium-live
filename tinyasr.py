"""TinyASR by Telegram, on this Mac's CPU: the library the app carries (libtinyasr.dylib, built by the Makefile) and one
model pack of 30 to 40 MB per group of languages.

An engine name says the language, since the library recognizes in exactly one: `tinyasr:en-US`, `tinyasr:ru`. The
region is ignored and the pack that has the language is downloaded on first use. Captions come from a streaming
session that is fed only the audio it has not heard yet; a closed phrase is decoded again whole, which is more
accurate.
"""
from __future__ import annotations

import ctypes
import gzip
import json
from pathlib import Path

import numpy as np

import downloads
import segmenter as seg

ENGINE = "tinyasr"
REPO = "TelegramMessenger/TinyASR"
REVISION = "0b8ad96c026b90e3d47e20fa2b3d7b0c87a68239"
# a language in several packs is taken from the first
PACKS = ("en-ru-uk", "en-es-it-pt", "fr-de", "nl-sv-no-da-is-af", "pl-cs-sk", "hu-fi-et", "bg-sr-hr-bs-sl-mk", "lt-lv",
         "ro-sq", "tr-az", "hi-mr-ur", "gu-bn-pa-si-or-as", "ta-te-kn-ml", "id-ms", "th-lo", "ka-hy", "kk-ky", "tt-ba",
         "en-km", "am", "ar", "be", "bn", "el", "fa", "he", "ja", "ko", "ku", "mn", "my", "tg", "tk", "uz", "vi", "yue",
         "zh")
# language tags the packs write in their own way
CODES = {"nb": "no-Bokmål", "nn": "no-Nynorsk", "ckb": "ku-Sorani", "kmr": "ku-Kurmanji", "zh-tw": "zh-Hant"}
# the older packs write « » in every language; these write quotation marks
QUOTES = {code: str.maketrans("«»", '""') for code in ("en", "de", "pt", "id", "ms", "tr")}
THREADS = 4  # one cluster of performance cores
LIBRARY = "libtinyasr.dylib"
HERE = Path(__file__).resolve().parent


def language(name: str) -> str | None:
    """The library's code for the language of an engine name; None when it is not a TinyASR name it can serve."""
    engine, _, tag = name.partition(":")
    if engine != ENGINE or not tag:
        return None
    base = tag.lower().split("-")[0]
    code = CODES.get(tag.lower()) or CODES.get(base) or base
    return code if _pack(code) else None


def _pack(code: str) -> str | None:
    base = code.split("-")[0]
    return next((pack for pack in PACKS if base in pack.split("-")), None)


def ensure(name: str, report) -> Path:
    """The language's pack as it was downloaded; downloads it when it is not there."""
    from huggingface_hub import get_hf_file_metadata, hf_hub_download, hf_hub_url
    from huggingface_hub.errors import LocalEntryNotFoundError

    file = f"models/{_pack(language(name))}.tzf.gz"
    try:
        return Path(hf_hub_download(REPO, file, revision=REVISION, local_files_only=True))
    except LocalEntryNotFoundError:
        pass
    report(0.0)
    size = get_hf_file_metadata(hf_hub_url(REPO, file, revision=REVISION)).size or 0
    with downloads.Progress([downloads.hub_dir(REPO)], size, report):
        return Path(hf_hub_download(REPO, file, revision=REVISION))


def load(name: str, cache_dir: Path) -> "Speech":
    return Speech(gzip.decompress(ensure(name, lambda fraction: None).read_bytes()),
                  seg.ensure_vad(cache_dir).read_bytes(), language(name))


def _library() -> ctypes.CDLL:
    """Next to this file in the app; in a checkout, inside the app `make` built."""
    paths = [HERE / LIBRARY, HERE / ".build" / "Iridium Live.app" / "Contents" / "Resources" / LIBRARY]
    path = next((path for path in paths if path.exists()), None)
    if path is None:
        raise RuntimeError(f"{LIBRARY} is missing: build the app with make")
    library = ctypes.CDLL(str(path))
    handle, text, size, samples = ctypes.c_void_p, ctypes.c_char_p, ctypes.c_size_t, ctypes.POINTER(ctypes.c_float)
    for function, result, *arguments in (
            ("load", handle, text, size, text, size, text, size),
            ("free", None, handle),
            ("set_threads", None, handle, ctypes.c_uint32),
            ("session_new", handle, handle, text, handle, ctypes.c_uint32, ctypes.c_int, text, size),
            ("session_push", text, handle, samples, size),
            ("session_free", None, handle),
            ("file_new", handle, handle, text, ctypes.c_uint32, text, size),
            ("file_push", None, handle, samples, size),
            ("file_finish", None, handle),
            ("file_next", text, handle),
            ("file_free", None, handle)):
        entry = getattr(library, f"tinyasr_{function}")
        entry.restype, entry.argtypes = result, arguments
    return library


def _samples(audio: np.ndarray):
    return audio.ctypes.data_as(ctypes.POINTER(ctypes.c_float)), len(audio)


class Speech:
    """The recognizer in one language. Not for several threads at once."""

    def __init__(self, model: bytes, vad: bytes, code: str):
        self.library = _library()
        self.code = code.encode()
        self.quotes = QUOTES.get(code, {})
        self.session = None
        self._end_captions()
        self.models = self._made(self.library.tinyasr_load, model, len(model), vad, len(vad))
        self.library.tinyasr_set_threads(self.models, THREADS)

    def __del__(self):
        if getattr(self, "models", None):
            self._end_captions()
            self.library.tinyasr_free(self.models)
            self.models = None

    def transcribe_array(self, audio: np.ndarray) -> tuple[str, int, bool]:
        """A closed phrase: its text, how many words, and whether it was cut short (never)."""
        self._end_captions()
        audio = np.ascontiguousarray(audio, dtype=np.float32)
        file = self._made(self.library.tinyasr_file_new, self.models, self.code, 0)
        words: list[dict] = []
        try:
            self.library.tinyasr_file_push(file, *_samples(audio))
            self.library.tinyasr_file_finish(file)
            while piece := self.library.tinyasr_file_next(file):
                words += json.loads(piece)
        finally:
            self.library.tinyasr_file_free(file)
        text = self._written(words)
        if not text:  # the whole-phrase pass comes back empty for some short phrases the streaming one does hear
            text = self.partial(np.concatenate([audio, np.zeros(seg.SAMPLE_RATE // 2, np.float32)]), "again")[0]
            self._end_captions()
        return text, len(text.split()), False

    def partial(self, audio: np.ndarray, phrase) -> tuple[str, float]:
        """A caption of the open phrase: its text so far and the seconds of audio it is about."""
        if phrase != self.phrase:
            self._end_captions()
            self.session = self._made(self.library.tinyasr_session_new, self.models, self.code, None, 0, 0)
            self.phrase = phrase
        fresh = np.ascontiguousarray(audio[self.heard:], dtype=np.float32)
        self.heard = len(audio)
        for event in json.loads(self.library.tinyasr_session_push(self.session, *_samples(fresh))):
            if event["type"] == "commit":
                self.words += event["words"]
            elif event["type"] == "partial":
                self.open = event["open"] + event["tail"]
        return self._written(self.words + self.open), len(audio) / seg.SAMPLE_RATE

    def _written(self, words: list[dict]) -> str:
        """Words as text; one marked `join` is written without a space before it (Chinese, Khmer). The library ends a
        phrase it takes for unfinished with "...", and a phrase closes at every pause: left out, or half the pauses
        would show."""
        text = "".join(("" if word.get("join") else " ") + word["text"] for word in words).strip()
        return text.removesuffix("...").translate(self.quotes)

    def _end_captions(self) -> None:
        if self.session:
            self.library.tinyasr_session_free(self.session)
        self.session = self.phrase = None
        self.heard = 0  # samples of the phrase the session has been given
        self.words: list[dict] = []  # the phrase's words that no longer change
        self.open: list[dict] = []  # and those that still may

    def _made(self, make, *arguments):
        """What `make` returns, or its reason as an error."""
        reason = ctypes.create_string_buffer(512)
        made = make(*arguments, reason, len(reason))
        if not made:
            raise RuntimeError(reason.value.decode("utf-8", "replace") or "TinyASR did not start")
        return made
