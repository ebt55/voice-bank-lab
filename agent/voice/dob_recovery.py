"""Optional bounded acoustic replay of one formatted word on the regional STT route."""

import asyncio
import math
import re
from time import perf_counter

from deepgram.listen.v1.types import ListenV1Error, ListenV1Results

from runner.budget import SPEECH_TARIFF


DOB_SOURCE = "dob_recovery_source"
RATE = SPEECH_TARIFF["sample_rate"]
CACHE_SAMPLES = 20 * RATE
MAX_SUBMISSION_SAMPLES = round(4.5 * RATE)
SHOULDER = RATE // 4
PREFIX = RATE // 4
TAIL = RATE // 2
MAX_ATTEMPTS = 2
TIMEOUT_SECONDS = 5
_DATE_TOKEN = re.compile(r"([0-9]{1,2})([/.-])([0-9]{1,2})\2([0-9]{4})")


def rounded_seconds(samples):
    return (samples + RATE - 1) // RATE


def _request_id(connection):
    socket = getattr(connection, "_websocket", None)
    response = getattr(socket, "response", None)
    headers = getattr(response, "headers", None) or getattr(socket, "response_headers", None)
    value = headers.get("dg-request-id") if headers is not None else None
    return value if isinstance(value, str) and value else None


def _alternative(result):
    alternatives = getattr(getattr(result, "channel", None), "alternatives", None)
    return alternatives[0] if alternatives else None


def _matched_word(result, start, end):
    for word in getattr(_alternative(result), "words", None) or ():
        if (getattr(word, "start", None), getattr(word, "end", None)) != (start, end):
            continue
        match = _DATE_TOKEN.fullmatch((getattr(word, "word", "") or "").strip(" ,.!?;:"))
        if match:
            first, second = int(match[1]), int(match[3])
            if first != second and 1 <= first <= 12 and 1 <= second <= 12:
                return True
    return False


def _segment(result):
    alt = _alternative(result)
    if not getattr(result, "is_final", False) or not getattr(alt, "transcript", "").strip():
        return None
    return {"display":alt.transcript, "words":[{key:getattr(word, key, None)
            for key in ("word", "punctuated_word", "start", "end", "confidence", "language")}
            for word in alt.words or ()]}


class DOBRecovery:
    def __init__(self, connect, samples_per_connection, audio_limit, *, timeout=TIMEOUT_SECONDS):
        self.connect = connect
        self.samples_per_connection = samples_per_connection
        self.audio_limit = audio_limit
        self.timeout = timeout
        self.attempts = []
        self.uncertain = False
        self._held = {}
        self._sending = set()
        self._tried = set()
        self._connection = None
        self._first_sample = 0
        self._pcm = bytearray()
        self._local_spans = set()

    @property
    def held_seconds(self):
        return sum(rounded_seconds(n) for n in self._held.values())

    @property
    def meter_complete(self):
        return not (self.uncertain or self._held or self._sending)

    def capture(self, connection, start, audio):
        """Keep only the recent contiguous PCM on the primary socket, in memory."""
        if connection is not self._connection or start != self._first_sample + len(self._pcm) // 2:
            self._connection = connection
            self._first_sample = start
            self._pcm.clear()
        self._pcm.extend(audio)
        excess = len(self._pcm) // 2 - CACHE_SAMPLES
        if excess > 0:
            del self._pcm[:2 * excess]
            self._first_sample += excess

    def _window(self, connection, start, end, *, shoulder=SHOULDER, limit=MAX_SUBMISSION_SAMPLES):
        if connection is not self._connection:
            return None
        last_sample = self._first_sample + len(self._pcm) // 2
        if not self._first_sample <= start < end <= last_sample:
            return None
        left, right = max(self._first_sample, start - shoulder), min(last_sample, end + shoulder)
        if right - left + PREFIX + TAIL > limit:
            return None
        begin = 2 * (left - self._first_sample)
        captured = bytes(self._pcm[begin:begin + 2 * (right - left)])
        return left, right, bytes(2 * PREFIX) + captured + bytes(2 * TAIL)

    async def recover_local(self, frame, start_seconds, end_seconds):
        from .local_dob import recognize

        evidence = {"method": "offline_windows_dictation", "segments": [], "submitted_samples": 0}
        connection = frame.metadata.get(DOB_SOURCE)
        source = frame.metadata.get("source_occurrence")
        if (type(source) is not int or source < 1 or connection is None or
                not all(type(t) in (float, int) and math.isfinite(t) for t in (start_seconds, end_seconds))
                or not 0 <= start_seconds < end_seconds or end_seconds - start_seconds > 4
                or not _matched_word(frame.result, start_seconds, end_seconds)):
            return {**evidence, "outcome": "unbound_or_invalid_word"}
        start, end = round(start_seconds * RATE), round(end_seconds * RATE)
        key = (connection, start, end)
        if key in self._local_spans or len(self._local_spans) >= MAX_ATTEMPTS:
            return {**evidence, "outcome": "local_span_limit"}
        window = self._window(connection, start, end, shoulder=round(.12 * RATE), limit=5 * RATE)
        if not window:
            return {**evidence, "outcome": "window_unavailable"}
        left, right, pcm = window
        self._local_spans.add(key)
        return {**evidence, "source_occurrence": source, "window_start_seconds": left / RATE,
                "window_end_seconds": right / RATE, "secondary_prefix_seconds": PREFIX / RATE,
                "local_samples": len(pcm) // 2, **await recognize(pcm)}

    async def recover(self, frame, start_seconds, end_seconds):
        rejected = {"segments":[], "submitted_samples":0}
        if len(self.attempts) >= MAX_ATTEMPTS:
            return {**rejected, "outcome":"attempt_limit"}
        connection = frame.metadata.get(DOB_SOURCE)
        request_id = _request_id(connection)
        if not request_id:
            return {**rejected, "outcome":"missing_primary_request"}
        if (not all(isinstance(t, (int, float)) and math.isfinite(t) for t in (start_seconds, end_seconds))
                or not 0 <= start_seconds < end_seconds
                or end_seconds - start_seconds > MAX_SUBMISSION_SAMPLES / RATE
                or not _matched_word(frame.result, start_seconds, end_seconds)):
            return {**rejected, "outcome":"invalid_word_span"}
        start, end = round(start_seconds * RATE), round(end_seconds * RATE)
        key = (request_id, start, end)
        if key in self._tried:
            return {**rejected, "outcome":"duplicate_span"}
        window = self._window(connection, start, end)
        if window is None:
            return {**rejected, "outcome":"window_unavailable"}
        left, right, pcm = window
        samples = len(pcm) // 2
        if (sum(rounded_seconds(n) for n in self.samples_per_connection.values()) + self.held_seconds
                + rounded_seconds(samples) > self.audio_limit):
            return {**rejected, "outcome":"sample_cap"}

        # No await separates the combined headroom check from its reservation.
        # Primary submissions see this hold until the bytes become an actual submission.
        ticket = object()
        self._held[ticket] = samples
        self._tried.add(key)
        row = {"primary_request_id":request_id, "secondary_request_id":None,
               "word_start_seconds":start_seconds, "word_end_seconds":end_seconds,
               "window_start_seconds":left / RATE, "window_end_seconds":right / RATE,
               "secondary_prefix_seconds":PREFIX / RATE, "secondary_tail_seconds":TAIL / RATE,
               "planned_samples":samples, "submitted_samples":0, "rounded_seconds":0,
               "model":SPEECH_TARIFF["stt_model"], "region":SPEECH_TARIFF["endpoint"],
               "smart_format":False, "outcome":"started"}
        self.attempts.append(row)
        started = perf_counter()
        segments = []
        try:
            async with asyncio.timeout(self.timeout):
                segments = await self._stream(ticket, pcm, row)
            if row["outcome"] == "started":
                row["outcome"] = "recognized" if segments else "no_transcript"
        except TimeoutError:
            row["outcome"] = "timeout"
        except asyncio.CancelledError:
            row["outcome"] = "cancelled"
            raise
        except Exception:
            row["outcome"] = "provider_error"
        finally:
            self._held.pop(ticket, None)
            row["elapsed_ms"] = round(1000 * (perf_counter() - started), 3)
        return {**row, "segments":segments}

    async def _stream(self, ticket, pcm, row):
        async with self.connect(model=SPEECH_TARIFF["stt_model"], language=SPEECH_TARIFF["stt_language"],
                                encoding="linear16", sample_rate=str(RATE), channels="1", multichannel="false",
                                smart_format="false", numerals="false", punctuate="true", endpointing="false",
                                interim_results="false") as socket:
            try:
                row["secondary_request_id"] = _request_id(socket)
                if not row["secondary_request_id"] or row["secondary_request_id"] == row["primary_request_id"]:
                    row["outcome"] = "missing_distinct_secondary_request"
                    return []
                samples = self._held.pop(ticket)
                self.samples_per_connection[ticket] = samples
                row.update(submitted_samples=samples, rounded_seconds=rounded_seconds(samples))
                self._sending.add(ticket)
                try:
                    await socket.send_media(pcm)
                except BaseException:
                    # The server may have received any prefix of this charged write.
                    self.uncertain = True
                    raise
                finally:
                    self._sending.remove(ticket)
                await socket.send_close_stream()
                segments = []
                async for response in socket:
                    if isinstance(response, ListenV1Error):
                        row["outcome"] = "provider_error"
                        return []
                    if isinstance(response, ListenV1Results) and (segment := _segment(response)) is not None:
                        segments.append(segment)
                return segments
            except asyncio.CancelledError:
                # Do not wait for the default WebSocket close timer on a superseded turn.
                transport = getattr(getattr(socket, "_websocket", None), "transport", None)
                if transport is not None:
                    transport.abort()
                raise
