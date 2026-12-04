import asyncio
from importlib.util import find_spec
from pathlib import Path
from tempfile import TemporaryDirectory
import unittest


@unittest.skipUnless(find_spec("pipecat") and find_spec("numpy"), "Install requirements-voice.txt")
class DOBFormatTests(unittest.TestCase):
    def test_observer_captures_raw_and_punctuated_words_with_format_switch(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock, Mock, patch
        from pipecat.frames.frames import TranscriptionFrame
        from agent.voice import dob_probe as p

        async def check(smart):
            stt=Mock(uncertain=False,samples_per_connection={"socket":40000})
            stt._connection._websocket.response.headers={"dg-request-id":"offline-receipt"}
            handlers={}
            def register(kind):
                def attach(callback):
                    handlers[kind]=callback
                    return callback
                return attach
            stt.event_handler=register
            sample=p.PCM(b"\1\0"*8000,p.INPUT_RATE)
            voice=Mock(start=AsyncMock(), close=AsyncMock(), events=asyncio.Queue())
            voice.elapsed.return_value=123
            async def listen(_, service, waveform, label):
                self.assertEqual(waveform.data,p.QUIET+sample.data)
                raw=SimpleNamespace(word="december",punctuated_word="12/04/1988",start=0.,end=.4,confidence=.98,language="en")
                top=SimpleNamespace(transcript="12/04/1988",words=[raw])
                result=SimpleNamespace(is_final=True,from_finalize=True,channel=SimpleNamespace(alternatives=[top]))
                frame=TranscriptionFrame(top.transcript,"fixture","",result=result,finalized=True)
                await handlers["on_before_push_frame"](service,frame)
                return {"outcome":"caller_final"}
            with patch.object(p,"deepgram_services",return_value=(stt,None)) as services, \
                 patch.object(p,"VoicePipeline",return_value=voice), patch.object(p,"_listen",listen), \
                 patch.object(p.asyncio,"sleep",AsyncMock()):
                result=await p.observe(sample,6,"offline",smart)
            self.assertEqual(services.call_args.kwargs,{"smart_format":smart})
            segment,=result["segments"]
            self.assertEqual(segment["display"],"12/04/1988")
            self.assertEqual(segment["words"][0]["word"],"december")
            self.assertEqual(segment["words"][0]["punctuated_word"],"12/04/1988")
            self.assertEqual(result["stt_request_id"],"offline-receipt")
            voice.close.assert_awaited_once()
        for smart in (True,False):
            asyncio.run(check(smart))

    def test_four_pairs_same_bytes_without_rebilling_or_date_inference(self):
        from agent.voice import dob_probe as p
        from battery.audio.cache import FakeCallerSpeech
        from runner.budget import Ledger

        class Controls(FakeCallerSpeech):
            calls = 0
            def __init__(self, **_):
                pass
            def synthesize(self, request):
                Controls.calls += 1
                return super().synthesize(request)

        async def check(out):
            spec = {"batch":"dob-fixture"}
            bounds = {label:p.Bound(caller_tts=1000) for label in p.CONTROLS}
            for label, cap in p.CAPS.items():
                for setting in ("on","off"):
                    bounds[f"{label}-{setting}"] = p.Bound(deepgram=p.speech_cost_nusd(cap,0,margin=True))
            waves = {label:p.PCM(b"\0\0"*16000,p.INPUT_RATE) for label in p.CAPS if label not in p.CONTROLS}
            ledger=Ledger(out/"ledger",calibration=True)
            requests=[]
            async def recognize(wave, seconds, key, smart):
                requests.append((wave.digest,seconds,smart))
                return {"outcome":"caller_final","segments":[{"display":"12/04/1988","words":[]}],
                        "stt_connection_samples":[wave.samples+32000],"meter_uncertain":False}
            rows=await p.run(out,spec,waves,bounds,ledger,None,None,recognize=recognize,provider=Controls)
            self.assertEqual(len(rows),8)
            for i in range(0,8,2):
                a,b=requests[i:i+2]
                self.assertEqual(a[:2],b[:2])
                self.assertEqual((a[2],b[2]),(True,False))
                self.assertEqual(rows[i]["submitted_pcm_sha256"],rows[i+1]["submitted_pcm_sha256"])
                self.assertEqual(rows[i]["segments"],[{"display":"12/04/1988","words":[]}])
            self.assertEqual(await p.run(out,spec,waves,bounds,ledger,None,None,recognize=recognize,provider=Controls),rows)
            self.assertEqual((len(requests),Controls.calls),(8,2))
            self.assertEqual(len(p._rows(out/"attempts.jsonl")),10)
            self.assertEqual(sum(s["deepgram_nusd"] for s in ledger.exposure()),17_633_336)
        with TemporaryDirectory() as temp:
            asyncio.run(check(Path(temp)))
