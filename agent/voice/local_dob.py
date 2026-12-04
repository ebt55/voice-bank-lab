"""Read lexical words from a bounded, already-decoded DOB span using offline Windows dictation."""

import asyncio
import json
from math import isfinite
import os
import shutil
import subprocess

from .dob_words import MONTHS, MONTH_NAMES, _day, _year


# Open dictation receives only PCM. It has no DOB candidates, account records or grammar hints.
_DICTATION = """
$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Speech
$pcm = [IO.MemoryStream]::new()
$engine = $null
try {
    [Console]::OpenStandardInput().CopyTo($pcm)
    $pcm.Position = 0
    $format = [System.Speech.AudioFormat.SpeechAudioFormatInfo]::new(16000,
        [System.Speech.AudioFormat.AudioBitsPerSample]::Sixteen,
        [System.Speech.AudioFormat.AudioChannel]::Mono)
    $engine = [System.Speech.Recognition.SpeechRecognitionEngine]::new([Globalization.CultureInfo]'en-US')
    $engine.UpdateRecognizerSetting('AdaptationOn', 0)
    $engine.MaxAlternates = 5
    $engine.LoadGrammar([System.Speech.Recognition.DictationGrammar]::new())
    $engine.SetInputToAudioStream($pcm, $format)
    $segments = @()
    while ($true) {
        try {
            $result = $engine.Recognize()
        } catch {
            # SAPI detaches a consumed finite stream after its final recognition.
            if ($pcm.Position -eq $pcm.Length -and $_.Exception.GetBaseException() -is [InvalidOperationException]) { break }
            throw
        }
        if ($null -eq $result) { break }
        # The per-word ranges are relative to this recognition, even when its input had leading silence.
        $resultStart = $result.Audio.AudioPosition.TotalSeconds
        function Read-Words($phrase) {
            foreach ($word in $phrase.Words) {
                $audio = $result.GetAudioForWordRange($word, $word)
                $start = $resultStart + $audio.AudioPosition.TotalSeconds
                @{word=$word.LexicalForm; start=$start; end=$start+$audio.Duration.TotalSeconds}
            }
        }
        $alternatives = @(foreach ($alternative in $result.Alternates) {
            @{words=@(Read-Words $alternative); confidence=$alternative.Confidence}
        })
        $segments += @{words=@(Read-Words $result); start=$resultStart; confidence=$result.Confidence; alternatives=$alternatives}
    }
    [Console]::Out.Write((@{engine=$engine.RecognizerInfo.Id; segments=$segments} | ConvertTo-Json -Compress -Depth 6))
} finally {
    if ($null -ne $engine) { $engine.Dispose() }
    $pcm.Dispose()
}
"""


def _aligned(words, start, end, origin, prefix, end_recorded):
    tokens = []
    previous = -1
    for word in words:
        a, b = word.get("start"), word.get("end")
        if (not all(type(n) in (int, float) and isfinite(n) for n in (a, b))
                or a < 0 or a >= b or a < previous - .001 or not isinstance(word.get("word"), str)):
            raise ValueError("Invalid local word timing")
        previous = a
        # Remove synthetic quiet from a word range before aligning its midpoint to the primary word.
        left = max(origin, origin - prefix + a)
        right = min(end_recorded, origin - prefix + b)
        if left < right and start <= (left + right) / 2 <= end:
            tokens.extend(word["word"].casefold().split("-"))
    return tokens


def _calendar(tokens):
    if tokens[:1] == ["the"]:
        tokens = tokens[1:]
    if len(tokens) < 3:
        return None
    if tokens[0] in MONTHS:
        month, day, rest = MONTHS[tokens[0]], _day(tokens[1]), tokens[2:]
    else:
        pos = 2 if tokens[1] == "of" else 1
        month, day, rest = MONTHS.get(tokens[pos]), _day(tokens[0]), tokens[pos + 1:]
    year = _year(rest)
    return (month, day, year) if month and day and year else None


def grounded_local_date(token, observation):
    """Require an unprompted month in the top reading and a concordant full date in the same audio."""
    origin, end_recorded, prefix = (observation.get(k) for k in
                                    ("window_start_seconds", "window_end_seconds", "secondary_prefix_seconds"))
    if (not all(type(n) in (int, float) and isfinite(n) for n in (origin, end_recorded, prefix))
            or not 0 <= origin < end_recorded or prefix < 0):
        return None
    first, second, year = map(int, token.text.split("/"))
    if not (1 <= first <= 12 and 1 <= second <= 12 and first != second):
        return None
    try:
        phrases = [(s, _aligned(s["words"], token.start, token.end, origin, prefix, end_recorded))
                   for s in observation.get("segments", [])]
        relevant = [(s, words) for s, words in phrases if words]
        if len(relevant) != 1:
            return None
        segment, top = relevant[0]
        months = {MONTHS[w] for w in top if w in MONTHS}
        if (len(months) != 1 or not months <= {first, second}
                or set(top) & {"not", "never", "wrong", "either", "or", "maybe", "instead", "slash"}
                or not any(_year(top[i:j]) == year for i in range(len(top)) for j in range(i + 1, min(i + 6, len(top)) + 1))):
            return None
        month, = months
        day = second if month == first else first
        expected = (month, day, year)
        # Alternatives may resolve a homophone such as "for"/"four". They cannot introduce a missing
        # month, reverse the top reading, replace a conflicting date, or use words outside this token.
        found = False
        readings = [top] + [_aligned(a["words"], token.start, token.end, origin, prefix, end_recorded)
                            for a in segment.get("alternatives", [])[:5]]
        for words in readings:
            if any(w in MONTHS and MONTHS[w] != month for w in words):
                return None
            calendar = _calendar(words)
            if calendar is not None and calendar != expected:
                return None
            found |= calendar == expected
        return f"{day} {MONTH_NAMES[month - 1]} {year:04d}" if found else None
    except (KeyError, TypeError, ValueError):
        return None


async def recognize(pcm):
    """No microphone, remote service or output files. Cancellation also stops the child recognizer."""
    unavailable = {"segments": [], "outcome": "local_recognizer_unavailable"}
    if os.name != "nt":
        return unavailable
    shell = shutil.which("powershell.exe") or shutil.which("pwsh.exe")
    if not shell:
        return unavailable
    proc = None
    try:
        async with asyncio.timeout(4):
            proc = await asyncio.create_subprocess_exec(
                shell, "-NoProfile", "-NonInteractive", "-Command", _DICTATION,
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                creationflags=subprocess.CREATE_NO_WINDOW)
            output, _ = await proc.communicate(pcm)
        if proc.returncode:
            return unavailable
        result = json.loads(output)
        if not result.get("engine") or not result.get("segments"):
            return {"segments": [], "outcome": "no_transcript"}
        return {**result, "outcome": "recognized"}
    except TimeoutError:
        return {"segments": [], "outcome": "local_recognizer_timeout"}
    except (OSError, ValueError):
        return unavailable
    finally:
        if proc is not None and proc.returncode is None:
            try:
                proc.kill()
            except ProcessLookupError:
                pass
            await proc.wait()
