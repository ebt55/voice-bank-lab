import asyncio
from copy import deepcopy
from hashlib import sha256
from importlib.util import find_spec
import json
from pathlib import Path
from types import SimpleNamespace
from unittest import TestCase, skipUnless
from zipfile import ZipFile

ROOT = Path(__file__).resolve().parents[1]


def provider_frame(segment):
    from pipecat.frames.frames import TranscriptionFrame
    alt = SimpleNamespace(transcript=segment["display"],words=[SimpleNamespace(**w) for w in segment["words"]])
    raw = SimpleNamespace(is_final=True,channel=SimpleNamespace(alternatives=[alt]))
    return TranscriptionFrame(alt.transcript,"fixture","",result=raw,finalized=True)


def paired_evidence():
    archive=ROOT/"docs/evidence/natural-callers/dob-format-ab/dob-format-ab-01.zip"
    with ZipFile(archive) as z:
        rows=list(map(json.loads,z.read("checks.jsonl").splitlines()))
        for r in rows:
            if sha256(z.read(r["wav"])).hexdigest()!=r["wav_sha256"]:
                raise AssertionError("Archived source WAV changed")
    return list(zip(rows[::2],rows[1::2],strict=True))


@skipUnless(find_spec("pipecat"),"Install voice dependencies")
class DOBWordTests(TestCase):
    def test_actual_original_wavs_and_observations_only_change_the_named_dates(self):
        from agent.voice.dob_words import grounded_date, locate
        from agent.voice.dob_recovery import DOBRecovery, PREFIX, RATE, TAIL
        from battery.audio.pcm import PCM
        for a,b in paired_evidence():
            self.assertEqual(a["submitted_pcm_sha256"],b["submitted_pcm_sha256"])
            tokens=[t for s in a["segments"] if (t:=locate(provider_frame(s)))]
            if a["input"].startswith("numeric"):
                self.assertEqual(tokens,[])
                continue
            token,=tokens
            obs={"segments":b["segments"],"window_start_seconds":0}
            self.assertEqual(grounded_date(token,obs),"4 December 1988")
            # Replay the saved input through the production sample ring. Rebase
            # the actual paired lexical timestamps to that slice's socket clock.
            # This verifies wiring, without pretending to recognize new audio.
            with ZipFile(ROOT/"docs/evidence/natural-callers/dob-format-ab/dob-format-ab-01.zip") as z:
                data=bytes(RATE*2)+PCM.from_wav(z.read(a["wav"])).data+bytes(RATE*2)
            self.assertEqual(sha256(data).hexdigest(),a["submitted_pcm_sha256"])
            ring=DOBRecovery(None,{},150)
            source=object()
            ring.capture(source,0,data)
            left,right,submitted=ring._window(source,round(token.start*RATE),round(token.end*RATE))
            self.assertEqual(submitted,bytes(2*PREFIX)+data[left*2:right*2]+bytes(2*TAIL))
            sub=deepcopy(obs)
            sub.update(window_start_seconds=left/RATE,secondary_prefix_seconds=PREFIX/RATE)
            for seg in sub["segments"]:
                seg["words"]=[w for w in seg["words"] if w["start"]>=left/RATE and w["end"]<=right/RATE]
                for w in seg["words"]:
                    for edge in ("start","end"):
                        w[edge]+=(PREFIX-left)/RATE
            self.assertEqual(grounded_date(token,sub),"4 December 1988")
            for old,new in (("december","january"),("nineteen","twenty"),("four","five"),("december","twelve")):
                bad=deepcopy(obs)
                for seg in bad["segments"]:
                    for w in seg["words"]:
                        if w["word"]==old or (old=="four" and w["word"]=="fourth"):
                            w["word"]=new
                self.assertIsNone(grounded_date(token,bad))
            self.assertIsNone(grounded_date(token,{**obs,"window_start_seconds":10}))

    def test_primary_requires_a_personal_dob_and_an_exact_unique_timestamped_word(self):
        from agent.voice.dob_words import locate
        def frame(text,digit="12/04/1988"):
            return provider_frame({"display":text,"words":[{"word":digit,"start":1.2,"end":3.4}]})
        self.assertIsNone(locate(frame("I bought the card on 12/04/1988.")))
        self.assertIsNone(locate(frame("My father was born on 12/04/1988.")))
        self.assertIsNone(locate(frame("My birthday is 12/04/1988 and my purchase was 12/04/1988.")))
        self.assertIsNone(locate(frame("My birthday is 12/04/1988.","12")))
        self.assertIsNone(locate(frame("My birthday is 04/04/1988.","04/04/1988")))
        self.assertIsNone(locate(frame("My birthday is 04/17/1993.","04/17/1993")))
        self.assertIsNone(locate(frame("12/04/1988")))
        self.assertIsNotNone(locate(frame("12/04/1988"),date_only=True))
        self.assertIsNotNone(locate(frame("It's 12/04/1988."),date_only=True))
        self.assertIsNone(locate(frame("It's 12/04/1988.")))
        self.assertIsNone(locate(frame("It's 12/04/1988 for the purchase."),date_only=True))
        self.assertIsNotNone(locate(frame("I'm Bhupen Ranjit Deka, born on the 12/04/1988.")))

    def test_grounded_day_of_month_preserves_the_exact_three_date_factors(self):
        from agent.voice.dob_words import grounded_date, locate

        token = locate(provider_frame({"display": "I was born on 01/12/1976.",
                                       "words": [{"word": "01/12/1976", "start": 1.0, "end": 2.5}]}))

        def observation(words, origin=1.0):
            return {"window_start_seconds": origin,
                    "segments": [{"words": [{"word": word, "start": index * .2, "end": index * .2 + .2}
                                             for index, word in enumerate(words.split())]}]}

        self.assertEqual(grounded_date(token, observation("12th of january nineteen seventy six")), "12 January 1976")
        for phrase in ("11th of january nineteen seventy six", "12th of february nineteen seventy six",
                       "12th of january nineteen seventy five", "12th and january nineteen seventy six",
                       "12th of 01 nineteen seventy six", "january 12th of nineteen seventy six"):
            with self.subTest(phrase=phrase):
                self.assertIsNone(grounded_date(token, observation(phrase)))
        self.assertIsNone(grounded_date(token, observation("12th of january nineteen seventy six", origin=2.0)))

    def test_slow_secondary_cannot_dispatch_a_stale_turn(self):
        from pipecat.frames.frames import TranscriptionFrame, VADUserStartedSpeakingFrame, VADUserStoppedSpeakingFrame
        from pipecat.processors.frame_processor import FrameDirection
        from agent import Agent, ModelReply, ScriptedModel
        from agent.voice.core import VoicePipeline
        from agent.voice.providers import FakeSTT, FakeTTS
        from bank import Bank

        async def check(cancel,verified):
            a,b=paired_evidence()[1]
            frame=provider_frame(a["segments"][-1])
            # Other numbers in this actual sentence must survive byte-for-byte.
            entered,release=asyncio.Event(),asyncio.Event()
            stt=FakeSTT()
            async def recover(primary,start,end):
                self.assertIs(primary,frame)
                entered.set()
                await release.wait()
                return {"outcome":"recognized","window_start_seconds":0,"segments":b["segments"]}
            stt.recover_dob=recover
            bank=Bank()
            if verified:
                acc=bank.snapshot()["accounts"]["C001"]
                self.assertTrue(bank.invoke("verify_identity",{"full_name":acc["display_name"],"date_of_birth":acc["date_of_birth"],
                                                             "mobile_last4":acc["mobile"][-4:]})["ok"])
            voice=VoicePipeline(Agent(ScriptedModel([ModelReply("Okay.")]),bank),stt,FakeTTS())
            async def receive(frame):
                await voice._conversation.process_frame(frame,FrameDirection.DOWNSTREAM)
            try:
                await voice.start()
                await receive(VADUserStoppedSpeakingFrame(stop_secs=.7))
                await receive(frame)
                if not verified:
                    await asyncio.wait_for(entered.wait(),2)
                if cancel:
                    await receive(VADUserStartedSpeakingFrame(start_secs=.3))
                    await receive(VADUserStoppedSpeakingFrame(stop_secs=.7))
                    await receive(TranscriptionFrame("Stop.","fixture","",finalized=True))
                release.set()
                async with asyncio.timeout(3):
                    while (await voice.events.get()).kind!="audio_end":
                        pass
                seen=[e.text for e in voice.caller_finals]
                want="Stop." if cancel else frame.text if verified else frame.text.replace("12/04/1988","4 December 1988")
                self.assertEqual(seen,[want])
                self.assertEqual([e["text"] for e in bank.audit if e["kind"]=="caller"],[want])
                if verified:
                    self.assertEqual(voice.dob_diagnostics,[])
                else:
                    evidence,=voice.dob_diagnostics
                    self.assertEqual(evidence["outcome"],"superseded" if cancel else "grounded_month")
            finally:
                release.set()
                await voice.close()
                bank.close()
        for cancel,verified in [(False,False),(True,False),(False,True)]:
            asyncio.run(check(cancel,verified))
