"""Pre-render the caller cache under the same durable batch reservation as the study."""

from collections import OrderedDict
from pathlib import Path

from battery.audio.cache import NUSD_PER_CHARACTER, OpenAICallerSpeech, SpeechCache, SpeechError, SpeechRequest
from battery.scenario import audio_nodes
from runner.budget import Bound
from runner.journal import run_batch


class CachedOpenAIVoice:
    name, model = "openai", "tts-1"

    def synthesize(self, request):
        raise SpeechError("Missing cached WAV. Complete prepare-audio before the measured run")


def request_for(scenario, node):
    # Voice assignment is independent of version, outcomes and repeat. These voices support tts-1.
    voices = ("alloy", "echo", "fable", "onyx", "nova", "shimmer")
    n = int(scenario["subject"][1:])
    return SpeechRequest(text=node["say"], voice=voices[(n - 1) % len(voices)])


def assets_needed(pack):
    assets = OrderedDict()
    for scenario in pack:
        for node in audio_nodes(scenario).values():
            req = request_for(scenario, node)
            identity = req.identity(CachedOpenAIVoice())
            assets.setdefault((identity["voice"], identity["input"]), req)
    return list(assets.values())


def require_assets(pack, cache_dir):
    cache = SpeechCache(cache_dir, CachedOpenAIVoice())
    if any(cache.find(req) is None for req in assets_needed(pack)):
        raise ValueError("Complete prepare-audio for this split before starting live audio")


class JobReservation:
    """A single synthesis inside a journaled attempt can consume only its already-reserved units."""

    def __init__(self, limit):
        self.limit = limit
        self.accepted = False
        self.spent = Bound()

    def reserve(self, batch, tickets):
        if self.accepted or len(tickets) != 1 or tickets[0][1] != self.limit:
            raise ValueError("Unexpected synthesis inside one reserved attempt")
        self.accepted = True

    def settle(self, ticket, actual):
        if not self.accepted or actual != self.limit:
            raise ValueError("Synthesis receipt differs from plan")
        self.spent = actual

    def export(self):
        pass  # The enclosing batch owns the durable ledger.


def prepare(pack, directory, ledger, *, key=None, workers=1):
    requests = assets_needed(pack)
    jobs, lookup, bounds = [], {}, {}
    for i, req in enumerate(requests):
        identity = req.identity(CachedOpenAIVoice())
        # The integer job position and input are part of the private journal's plan for safe resume.
        job_id = f"asset-{i}"
        jobs.append(({"id": job_id, "type": "asset", "subject": "cache", "split": pack[0]["split"],
                      "voice":req.voice, "input":req.text}, job_id, 1))
        lookup[job_id] = req
        bounds[job_id] = Bound(caller_tts=len(identity["input"]) * NUSD_PER_CHARACTER) if key else Bound()
    if sum(b.caller_tts for b in bounds.values()) > 300_000 * NUSD_PER_CHARACTER:
        raise ValueError("Cache plan exceeds the 300,000-character study envelope")
    def generate(s, meta):
        reservation = JobReservation(bounds[s["id"]])
        provider = OpenAICallerSpeech(api_key=key, ledger=reservation) if key else None
        asset = SpeechCache(directory, provider).get_or_create(lookup[s["id"]])
        return {**meta, "key":asset.key, "wav_sha256":asset.manifest["wav_sha256"],
                "grade":{"passed":True}}, reservation.spent
    mode = "live" if key else "fixture"
    out = Path(directory) / f".prepare-{mode}-{pack[0]['split']}"
    run_batch(out, jobs, {"origin":"asset", "purpose": "cache", "agent_version":mode}, ledger,
              generate, bounds.__getitem__, workers=workers)
    if key:
        require_assets(pack, directory)
    return len(jobs)
