"""Content-addressed caller WAVs and an explicitly budgeted live provider."""

from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
import errno
from hashlib import sha256
from http.client import HTTPException
import json
import os
from pathlib import Path
from tempfile import NamedTemporaryFile
import time
from urllib.error import HTTPError, URLError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from uuid import uuid4
import wave
from zipfile import BadZipFile, ZipFile

import numpy as np

from runner.budget import Bound

from .pcm import PCM, resample
from .speech_text import NORMALIZER_VERSION, normalize_caller_text


TTS_VOICES = frozenset({"alloy", "ash", "coral", "echo", "fable", "onyx", "nova", "sage", "shimmer"})
SPEECH_URL = "https://api.openai.com/v1/audio/speech"
MAX_WAV_BYTES = 32 * 1024 * 1024
NUSD_PER_CHARACTER = 15_000


class SpeechError(RuntimeError):
    pass


class InvalidSpeechWav(SpeechError):
    def __init__(self, info):
        self.wav_info = info
        super().__init__(f"Caller speech returned an invalid PCM WAV ({json.dumps(info, sort_keys=True)})")


@dataclass(frozen=True)
class SpeechRequest:
    text: str
    voice: str = "alloy"
    speed: float = 1.0

    def identity(self, provider):
        text = normalize_caller_text(self.text)
        if not text or len(text) > 4096:
            raise ValueError("Speech input must have 1–4096 normalized characters")
        if self.voice not in TTS_VOICES or not 0.25 <= self.speed <= 4.0:
            raise ValueError("Unsupported tts-1 voice or speed")
        return {
            "provider": provider.name,
            "model": provider.model,
            "normalizer": NORMALIZER_VERSION,
            "input": text,
            "voice": self.voice,
            "speed": float(self.speed),
            "response_format": "wav",
        }


@dataclass(frozen=True)
class SpeechAsset:
    key: str
    original_wav: bytes
    pcm: PCM
    manifest: dict

    def pcm_at(self, rate):
        return resample(self.pcm, rate)


class FakeCallerSpeech:
    name = "synthetic_fixture"
    model = "deterministic-tone-v1"

    def synthesize(self, request):
        identity = _json_bytes(request)
        frequency = 280 + int.from_bytes(sha256(identity).digest()[:2], "big") % 350
        rate = 16000
        length = min(48000, max(4000, 480 * len(request["input"])))
        length = round(length / request["speed"])
        phase = np.arange(length, dtype=np.int64) * frequency % rate
        samples = 11000 - (44000 * abs(phase - rate // 2) // rate)
        fade = np.minimum(np.minimum(np.arange(length), np.arange(length)[::-1]), 320)
        return PCM.from_samples(samples * fade // 320, rate).wav(), {}


class _RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        return None


class OpenAICallerSpeech:
    name = "openai"
    model = "tts-1"

    def __init__(self, *, api_key, ledger, timeout=45.0, transport=None):
        if not api_key.strip() or timeout <= 0 or ledger is None:
            raise ValueError("OpenAI caller speech needs a key, a positive timeout and the project ledger")
        self._api_key = api_key
        self._ledger = ledger
        self._timeout = timeout
        self._transport = transport if transport is not None else build_opener(_RejectRedirects()).open

    def synthesize(self, request):
        payload = {
            field: request[field] for field in ("model", "input", "voice", "speed", "response_format")
        }
        if payload["model"] != self.model:
            raise ValueError("Unexpected caller synthesis model")
        http_request = Request(
            SPEECH_URL,
            data=_json_bytes(payload),
            headers={
                "Authorization": f"Bearer {self._api_key}",
                "Content-Type": "application/json",
                "Accept": "audio/wav",
            },
            method="POST",
        )
        # An uncertain provider attempt may already have spent this reservation.
        # A retry therefore uses a new ticket, even for the same audio identity.
        ticket = f"tts-{uuid4().hex}"
        bound = Bound(caller_tts=len(payload["input"]) * NUSD_PER_CHARACTER)
        self._ledger.reserve("caller-tts", [(ticket, bound)])
        try:
            with self._transport(http_request, timeout=self._timeout) as response:
                receipt = {
                    "request_id": response.headers.get("x-request-id"),
                    "returned_model": response.headers.get("openai-model"),
                    "reservation_ticket": ticket,
                }
                mime = response.headers.get("Content-Type", "").partition(";")[0].strip().lower()
                length = response.headers.get("Content-Length", "")
                http_info = {"http_media_type": mime if mime in {"audio/wav", "audio/x-wav", "audio/wave",
                             "audio/vnd.wave", "application/octet-stream"} else ("other" if mime else None),
                             "http_content_length": int(length) if length.isascii() and length.isdecimal()
                             and len(length) <= 18 else None}
                original = response.read(MAX_WAV_BYTES + 1)
        except HTTPError as error:
            raise SpeechError(f"Caller speech endpoint returned HTTP {error.code}") from None
        except (URLError, TimeoutError, OSError, HTTPException):
            raise SpeechError("Caller speech connection failed") from None
        _validated_pcm(original, http_info)
        self._ledger.settle(ticket, bound)
        self._ledger.export()
        if receipt["returned_model"] and receipt["returned_model"] != self.model:
            raise SpeechError("Caller speech endpoint reported an unexpected model")
        return original, receipt


def _json_bytes(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"),
                      allow_nan=False).encode("utf-8")


def _validated_pcm(original, http_info=None):
    info = {"received_bytes":len(original), "riff_wave":False, **(http_info or {})}
    if len(original) > MAX_WAV_BYTES:
        raise InvalidSpeechWav({**info, "reason":"size_limit"})
    try:
        pcm = PCM.from_wav(original, header_info=info)
    except (EOFError, ValueError, wave.Error):
        raise InvalidSpeechWav(info) from None
    if info.get("http_content_length") not in (None, len(original)):
        raise InvalidSpeechWav({**info, "reason":"incomplete_http_body"})
    if not pcm.samples:
        raise InvalidSpeechWav({**info, "reason":"empty_data"})
    return pcm


@contextmanager
def _cache_lock(path):
    # OS locks release on process exit. Keep the lock file so waiters and new
    # processes always lock the same inode across an interrupted write.
    with path.open("a+b") as lock:
        if os.name == "nt":
            import msvcrt

            deadline = time.monotonic() + 120
            while True:
                lock.seek(0)
                try:
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                    break
                except OSError as error:
                    if error.errno not in (errno.EACCES, errno.EAGAIN) or time.monotonic() >= deadline:
                        raise
                    time.sleep(0.05)
        else:
            import fcntl

            fcntl.flock(lock.fileno(), fcntl.LOCK_EX)
        yield


class SpeechCache:
    def __init__(self, root, provider=None):
        self.root = Path(root)
        self.provider = provider if provider is not None else FakeCallerSpeech()

    def find(self, request):
        identity = request.identity(self.provider)
        key = sha256(_json_bytes(identity)).hexdigest()
        path = self.root / f"{key}.zip"
        return self._read(path, key, identity) if path.exists() else None

    def get_or_create(self, request):
        identity = request.identity(self.provider)
        key = sha256(_json_bytes(identity)).hexdigest()
        self.root.mkdir(parents=True, exist_ok=True)
        path = self.root / f"{key}.zip"
        with _cache_lock(path.with_suffix(".lock")):
            if path.exists():
                return self._read(path, key, identity)
            original, receipt = self.provider.synthesize(identity)
            pcm = _validated_pcm(original)
            manifest = {
                "key": key,
                "request": identity,
                "provider_receipt": receipt,
                "generated_utc": datetime.now(UTC).isoformat(timespec="seconds"),
                "wav_sha256": sha256(original).hexdigest(),
                "source_pcm_sha256": pcm.digest,
                "source_sample_rate": pcm.rate,
                "samples": pcm.samples,
            }
            self._write(path, original, manifest)
            return SpeechAsset(key, original, pcm, manifest)

    @staticmethod
    def _read(path, key, identity):
        try:
            with ZipFile(path) as entry:
                if (entry.getinfo("original.wav").file_size > MAX_WAV_BYTES
                        or entry.getinfo("manifest.json").file_size > 65536):
                    raise ValueError("Oversized cache entry")
                original = entry.read("original.wav")
                manifest = json.loads(entry.read("manifest.json"))
            pcm = _validated_pcm(original)
            if (
                manifest["key"] == key
                and manifest["request"] == identity
                and manifest["wav_sha256"] == sha256(original).hexdigest()
                and manifest["source_pcm_sha256"] == pcm.digest
                and manifest["source_sample_rate"] == pcm.rate
                and manifest["samples"] == pcm.samples
            ):
                return SpeechAsset(key, original, pcm, manifest)
        except (BadZipFile, SpeechError, TypeError, KeyError, RuntimeError, ValueError):
            pass
        raise SpeechError("Caller audio cache integrity check failed")

    @staticmethod
    def _write(path, original, manifest):
        name = None
        try:
            with NamedTemporaryFile(dir=path.parent, delete=False) as temp:
                name = temp.name
                with ZipFile(temp, "w") as entry:
                    entry.writestr("original.wav", original)
                    entry.writestr("manifest.json", _json_bytes(manifest))
                temp.flush()
                os.fsync(temp.fileno())
            os.replace(name, path)
        finally:
            if name:
                Path(name).unlink(missing_ok=True)
