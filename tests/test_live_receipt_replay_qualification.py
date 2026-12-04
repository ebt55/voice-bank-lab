"""The final one-call award and its same-turn cached-PCM proof, exercised without paid adapters."""

from copy import deepcopy
from contextlib import ExitStack
from hashlib import sha256
from importlib.util import find_spec
import json
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
import unittest
from unittest.mock import Mock, patch

from runner.budget import Bound, Ledger, USD
from tools import live_receipt_funding as fund
from tools import live_receipt_replay_qualification as replay
from tests.test_live_receipt_repair import directory_hashes, install_qualified_sources, signature


ROOT = Path(__file__).resolve().parents[1]
AFTER = ROOT / "docs/evidence/live-speech-receipt-after"


class ReplayEvidence(unittest.TestCase):
    def test_all_native_modes_exact_raw_or_git_lf_and_compiled_bundle_must_match(self):
        with TemporaryDirectory() as temp:
            root = Path(temp)
            archive = root / "docs/evidence/live-speech-receipt-after/result.json"
            archive.parent.mkdir(parents=True)
            shutil.copyfile(AFTER / "result.json", archive)
            original = fund.read(archive)["sha256"]
            manifest = root / replay.CONTROL_FILE
            raw = {p:sha256((p+"\r\n").encode()).hexdigest() for p in replay.REPLAY_SOURCES}
            lf = {p:sha256((p+"\n").encode()).hexdigest() for p in replay.REPLAY_SOURCES}
            cases = []
            for browser in ("chrome", "msedge"):
                for mode in ("healthy", "recover", "double", "barge", "hangup"):
                    folder = manifest.parent / browser / mode
                    fund.save(folder / "control.json", {"source_unchanged":True, "source_sha256":raw, "next_build":"tested-client"})
                    for name in ("trace.jsonl", "browser.json", "audio.flac"):
                        (folder / name).write_bytes(name.encode())
                    cases.append({"browser":browser, "mode":mode, "passed":True, "writes":1, "provider_requests":0,
                           "replays":int(mode != "healthy"), "receipt_deliveries":int(mode in ("healthy","recover")),
                           "evidence_sha256":directory_hashes(folder)})
            bundle = {"page-unit.js":"b"*64}
            summary = {"calls":cases, "source_sha256":raw, "source_lf_sha256":lf, "next_build":"tested-client", "compiled_call_chunks":bundle,
                       "original_trace_sha256":original["trace.jsonl"], "original_audio_sha256":original["audio.flac"]}
            def checked(value, installed):
                fund.save(manifest, value)
                with patch.object(replay, "CONTROL_SHA256", sha256(manifest.read_bytes()).hexdigest()):
                    return replay.control_evidence(root, installed)
            self.assertEqual(checked(summary, lf)["compiled_call_chunks"], bundle)
            self.assertEqual(checked(summary, raw)["native_cases"], 10)
            with self.assertRaisesRegex(ValueError, "installed receipt replay"):
                checked(summary, {**raw, replay.REPLAY_SOURCES[0]:"a"*64})
            with self.assertRaisesRegex(ValueError, "Missing required native"):
                checked({**summary, "calls":cases[:-1]}, raw)
            with self.assertRaisesRegex(ValueError, "compiled receipt clients"):
                checked({**summary, "next_build":"unverified"}, raw)
            (manifest.parent / "msedge/double/audio.flac").write_bytes(b"modified")
            with self.assertRaisesRegex(ValueError, "raw evidence differs"):
                checked(summary, raw)

    def test_only_preserved_second_observation_with_a_write_and_rejected_receipt_qualifies(self):
        proof = replay.predecessor(AFTER, fund.REPAIR_BATCH)
        self.assertEqual((proof["trusted_source_occurrences"], proof["committed_writes"], proof["accepted_receipt_acks"]), ([1,2],1,0))
        with TemporaryDirectory() as tmp:
            altered = Path(tmp) / "second"
            shutil.copytree(AFTER, altered)
            bank_log = altered / "trace.jsonl"
            bank_log.write_bytes(bank_log.read_bytes().replace(b'"playout_ack_rejected"', b'"playout_ack"'))
            with self.assertRaisesRegex(ValueError, "recording changed"):
                replay.predecessor(altered, fund.REPAIR_BATCH)

    def test_rtp_evidence_requires_both_directions_in_the_same_connected_measured_sample(self):
        inbound = {"type":"inbound-rtp", "codec":"audio/opus", "packets":4, "bytes":802}
        outbound = {"type":"outbound-rtp", "codec":"audio/opus", "packets":5, "bytes":812}
        shot = {"reason":"interval", "peer_state":"connected", "frame":400, "performance_ms":1834.5, "streams":[inbound,outbound]}
        browser = {"first_frame":50,"end_frame":950,"rtp":[],"rtp_samples":[shot]}
        observed = replay.rtp_observation(browser)
        self.assertEqual((observed["final_rtp_snapshot"], observed["rtp_proof_source"]), ("empty", "connected_observation"))
        for shots in ([{**shot, "streams":[inbound]}, {**shot, "streams":[outbound]}], [{**shot, "peer_state":"closed"}],
                      [{**shot, "frame":12}], [{**shot, "outcome":"stats_unavailable"}],
                      [{**shot, "streams":[inbound, {**outbound,"bytes":0}]}]):
            with self.subTest(shots=shots):
                self.assertIsNone(replay.rtp_observation({**browser, "rtp_samples":shots})["rtp_proof_source"])
        self.assertEqual(replay.rtp_observation({**browser, "rtp":[inbound,outbound]})["rtp_proof_source"], "terminal_snapshot")

    @unittest.skipUnless(find_spec("soundfile"), "requires lossless receiver audio")
    def test_attempt_ids_exact_cached_pcm_and_receiver_evidence_are_required_for_replay_credit(self):
        import numpy as np
        import soundfile as sf
        turn = 2
        receipt = {"proposal_id":"original-proposal"}
        token = "fresh-media-attempt"
        cache = {"turn_id":turn, "proposal_id":receipt["proposal_id"], "samples":14400, "sample_rate":48000, "pcm_sha256":"a"*64}
        attempt = {"turn_id":turn, "render_attempt_id":token, "delivery_attempt":2}
        trace = [{"kind":"tts_stream", "t_ms":20, "turn_id":2,"samples":14400, "sample_rate":48000},
                 {"kind":"receipt_audio_cached", "t_ms":30, **cache},
                 {"kind":"receipt_replay_start", "t_ms":110, "proposal_id":receipt["proposal_id"], **attempt},
                 {"kind":"receipt_replay_media_start", "t_ms":112, **cache, **attempt},
                 {"kind":"assistant_render_reference", "t_ms":130, "proposal_id":receipt["proposal_id"], "proof_sha256":"d"*64, **attempt},
                 {"kind":"playout_ack", "t_ms":140, **attempt}, {"kind":"assistant_played", "t_ms":141, **attempt}]
        bank = [{"kind":"tool_call","name":"commit_action"}, {"kind":"state_delta"}]
        browser = {"first_frame":0, "end_frame":48000, "sample_rate":48000, "events":[
            {"type":"receipt_replay_start", "proposal_id":receipt["proposal_id"], "frame":3000, **attempt},
            {"type":"playout_challenge", "frame":32000, **attempt}, {"type":"assistant_played", "frame":34000, **attempt}]}
        with TemporaryDirectory() as tmp:
            folder = Path(tmp)
            stereo = np.zeros((48000,2), dtype=np.int16)
            stereo[8000:22400,1] = np.rint(8000 * np.sin(np.arange(14400) * .06)).astype(np.int16)
            sf.write(folder / "audio.flac", stereo, 48000, subtype="PCM_16")
            result = replay.receipt_delivery(folder, trace, bank, browser, trace[-1], receipt)
            self.assertEqual((result["receipt_delivery_path"], result["receipt_delivery_attempt"]), ("cached_redelivery", 2))
            for index, changed in ((3,{"pcm_sha256":"b"*64}), (5,{"render_attempt_id":"stale"}), (2,{"proposal_id":"different"})):
                bad = deepcopy(trace)
                bad[index].update(changed)
                with self.subTest(index=index), self.assertRaises(ValueError):
                    replay.receipt_delivery(folder, bad, bank, browser, bad[-1], receipt)
            with self.assertRaisesRegex(ValueError, "another caller, model turn"):
                replay.receipt_delivery(folder, trace, bank + [{"kind":"state_delta"}], browser, trace[-1], receipt)
            with self.assertRaisesRegex(ValueError, "another caller, model turn"):
                replay.receipt_delivery(folder, trace + [{"kind":"llm_done","t_ms":120}], bank, browser, trace[-1], receipt)
            sf.write(folder / "audio.flac", np.zeros_like(stereo), 48000, subtype="PCM_16")
            with self.assertRaisesRegex(ValueError, "no recorded replay speech"):
                replay.receipt_delivery(folder, trace, bank, browser, trace[-1], receipt)

    def test_first_attempt_acceptance_is_reported_as_original(self):
        played = {"kind":"assistant_played", "turn_id":2}
        outcome = replay.receipt_delivery(None, [{"kind":"playout_ack","turn_id":2}], [],
                     {"events":[{"type":"assistant_played","turn_id":2}]}, played, {"proposal_id":"committed"})
        self.assertEqual(outcome, {"receipt_delivery_path":"original", "receipt_delivery_attempt":1})

    @unittest.skipUnless(find_spec("soundfile") and (ROOT / "docs/evidence/receipt-render-recovery/chrome/recover/control.json").is_file(),
                         "requires a captured native recovery control")
    def test_natively_recovered_receipt_passes_the_final_acquisition_assessor(self):
        folder = ROOT / "docs/evidence/receipt-render-recovery/chrome/recover"
        trace = [json.loads(line) for line in (folder / "trace.jsonl").read_bytes().splitlines()]
        audit = replay.one(trace, "bank_audit")["events"]
        actual = replay.one(audit, "tool_result", name="commit_action", ok=True)["result"]["receipt"]
        heard = replay.one(trace, "assistant_played", turn_id=2)
        result = replay.receipt_delivery(folder, trace, audit, fund.read(folder / "browser.json"), heard, actual)
        self.assertEqual((result["receipt_delivery_path"], result["receipt_delivery_attempt"]), ("cached_redelivery", 2))
        self.assertEqual(result["receipt_pcm_sha256"], fund.read(folder / "control.json")["sources"]["receipt"]["pcm_sha256"])


class ReplayAdmission(unittest.TestCase):
    @unittest.skipUnless(find_spec("pipecat") and find_spec("playwright"), "requires the pinned voice environment")
    def test_final_reconcile_addresses_only_the_new_fixed_journal_and_no_second_plan_can_be_selected(self):
        from web import check_live_receipt as probe
        with TemporaryDirectory() as tmp, ExitStack() as stack:
            original = Path(tmp) / fund.BATCH
            final = original.with_name(fund.REPLAY_BATCH)
            fund.save(final / "admission.json", {"batch":fund.REPLAY_BATCH})
            stack.enter_context(patch.object(probe, "JOURNAL", original))
            ledger = Mock()
            stack.enter_context(patch.object(probe, "canonical_ledger", return_value=ledger))
            settle = stack.enter_context(patch.object(probe, "reconcile", return_value={"status":"retained"}))
            for name in ("plan","run_call","key_from_local","_speech_key"):
                stack.enter_context(patch.object(probe, name, side_effect=AssertionError(name)))
            stack.enter_context(patch("builtins.print"))
            stack.enter_context(patch("sys.stderr"))
            self.assertEqual(probe.main(["--reconcile", "--after-receipt-replay"]), 0)
            settle.assert_called_once_with(probe.ROOT, ledger, final, batch=fund.REPLAY_BATCH)
            with self.assertRaises(SystemExit):
                probe.main(["--after-receipt-replay", "--after-source-repair"])
            self.assertFalse(original.exists())

    def test_full_prior_exposure_reconciled_scope_and_qualified_implementation_are_required_on_the_new_ticket(self):
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            previous = root / "results/local" / fund.REPAIR_BATCH
            out = previous.with_name(fund.REPLAY_BATCH)
            shutil.copytree(AFTER, previous)
            old_manifest = directory_hashes(previous)
            config = fund.checked_admission(ROOT / "docs/evidence/live-speech-receipt-final", fund.REPLAY_BATCH)
            config.pop("plan_sha256")
            self.assertEqual(config["predecessor"], replay.predecessor(previous, fund.REPAIR_BATCH))
            scoped = set(fund.REPAIRED_SOURCE_SHA256) | set(replay.REPLAY_SOURCES)
            install_qualified_sources(root, scoped, config["source_sha256"])
            ledger = Ledger(root / "results", calibration=True, dg_source_cap=10*USD, openai_cap=10*USD)
            reader = Mock()
            reader.observe_balance.return_value = fund.read(previous / "opening.json")
            funding = fund.BrowserFunding(root, ledger, out, reader, batch=fund.REPLAY_BATCH)
            with self.assertRaisesRegex(ValueError, "native receipt replay controls"):
                funding.begin(config, signature(config))
            control_dir = Path(replay.CONTROL_FILE).parent
            shutil.copytree(ROOT / control_dir, root / control_dir)
            recorded = root / "docs/evidence/live-speech-receipt-after/result.json"
            recorded.parent.mkdir()
            shutil.copyfile(AFTER / "result.json", recorded)
            self.assertEqual(replay.control_evidence(root, config["source_sha256"]), config["native_replay_controls"])
            with self.assertRaisesRegex(ValueError, "shared ledger"):
                funding.begin(config, signature(config))
            old = fund.read(previous / "settlement.json")
            ledger.reserve(fund.REPAIR_BATCH, [(old["ticket"], fund.BOUND)])
            if old["status"] == "settled":
                ledger.settle(old["ticket"], Bound(llm=old["openai_nusd"], deepgram=old["deepgram_nusd"]))
            for different in ({"subject":"C001"}, {"caller_inputs":[]}, {"g1":True}):
                wrong = {**config, **different}
                with self.assertRaisesRegex(ValueError, "same public ordinary caller"):
                    funding.begin(wrong, signature(wrong))
            funding.begin(config, signature(config))
            ticket = "voice-" + "a"*32
            funding.reserve("interactive-voice-" + "b"*32, [(ticket, fund.BOUND)])
            self.assertEqual(fund.reservation(ledger, batch=fund.REPLAY_BATCH)[:5], (ticket,"reserved",fund.BOUND.llm,fund.BOUND.deepgram,0))
            self.assertEqual(fund.reservation(ledger, batch=fund.REPAIR_BATCH)[0], old["ticket"])
            with self.assertRaisesRegex(ValueError, "already been used"):
                funding.begin(config, signature(config))
            self.assertEqual(directory_hashes(previous), old_manifest)
