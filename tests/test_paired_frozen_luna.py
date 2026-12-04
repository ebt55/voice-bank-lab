from collections import ChainMap
from contextlib import closing, redirect_stdout
from dataclasses import asdict
import io
from importlib.util import find_spec
import json
import os
from pathlib import Path
import shutil
import subprocess
from tempfile import TemporaryDirectory
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from agent.model import openai_model
from battery.scenario import load_pack
from runner.budget import Bound, Caps, Ledger, ceiling, dollars, prepaid_ticket
from runner.cap_policy import for_type
from runner.paired_caps import proposal as cap_proposal, validate as validate_luna_caps
from runner.paired_frozen import compatible_checkout, job_config, perform, policy_inputs, slot_config, verify_record
from runner.paired_profile import ROOT, model_contract
from runner.paired_qualification import FIELDS, PIN, frozen_profile, model_amount, shared_runtime, stage_plan
from runner.postfreeze import run_queues
from runner.type_caps import worst
from runner.waves import POLICY, WaveRun
from tests.test_owner_waves import Reader
from tests.test_responses_model import Stream, message, terminal
from tools.live_receipt_funding import plan_sha256


def git(root, *args):
    return subprocess.check_output(["git", "-C", str(root), "-c", "user.name=Public fixture",
                                    "-c", "user.email=fixture@example.invalid", "-c", "core.autocrlf=false",
                                    *args], text=True, stderr=subprocess.PIPE).strip()


def public_caps():
    observations = []
    for i, (kind, mode, inputs) in enumerate((("single", "text", 53000), ("policy", "text", 22000), ("policy", "audio", 11000))):
        observations.append({"id": f"public-measure-{i}", "type": kind, "mode": mode, "termination": "completed",
                             "input_tokens": inputs, "output_tokens": 2000, "request_output": 800,
                             "audio_seconds": 60 if mode == "audio" else 0, "wall_seconds": 60, "agent_chars": 700,
                             "input_preflight": 35000})
    return cap_proposal(observations, "public-fixture", "a" * 64)


class FrozenLunaTest(unittest.TestCase):
    def test_stages_are_exact_public_original_cases_and_historical_profile_is_ineligible(self):
        short, c1 = stage_plan(ROOT, "long-text")
        audio, c2 = stage_plan(ROOT, "acoustic")
        self.assertEqual(len(short), 3)
        self.assertTrue(all(s["split"] == "dev" and c == "text" for s, c, _ in short))
        self.assertEqual(len(audio), 13)
        self.assertEqual(sum(s["split"] == "smoke" for s, _, _ in audio), 10)
        self.assertEqual({s["id"] for s, _, _ in short}, {s["id"] for s, _, _ in audio if s["split"] == "dev"})
        self.assertEqual(c1["shared_runtime_sha256"], c2["shared_runtime_sha256"])
        self.assertNotEqual(c1["stage_sha256"], c2["stage_sha256"])
        with TemporaryDirectory() as scratch, self.assertRaisesRegex(ValueError, "Pin"):
            frozen_profile(Path(scratch))

    def test_seven_on_model_rows_reproduce_cap_and_pooled_fallback(self):
        caps = public_caps()
        validate_luna_caps(caps)
        single = caps["estimates"]["single"]
        self.assertIn("audio/audio_seconds", single["pooled_fallback"])
        self.assertEqual(single["caps"]["input_tokens"], 106000)
        self.assertEqual(caps["estimates"]["policy"]["caps"]["input_tokens"], 44000)
        self.assertTrue(caps["estimates"]["hinglish"]["pooled_fallback"])
        self.assertEqual(caps["estimates"]["policy"]["pooled_fallback"], [])
        bad = {**caps, "table_sha256": "0" * 64}
        with self.assertRaisesRegex(ValueError, "reproduce"):
            validate_luna_caps(bad)
        with self.assertRaisesRegex(ValueError, "only"):
            for_type({"model_id": "retired-model", "type_cap_policy": caps}, "policy")

    def test_no_private_inputs_in_status_and_both_splits_preserve_v0_wave_history(self):
        from runner.paired_frozen import main
        output = io.StringIO()
        with redirect_stdout(output), patch("runner.packaudit.inspect_folder", side_effect=AssertionError), \
                patch("runner.__main__.key_from_local", side_effect=AssertionError):
            self.assertEqual(main(["status"]), 0)
        self.assertEqual(set(json.loads(output.getvalue())), {"owner_freeze_tags", "local_model_qualification_pinned",
                                                              "owner_registered_both_corpus_digests"})
        table = public_caps()
        config = {"paired_model_profile": "paired-luna-responses-v1", "model_id": "gpt-6-luna", "agent_version": "v0",
                  "purpose": "battery", "profile_sha256": "current-luna", "type_cap_policy": table,
                  "paired_luna_acoustic_pilot": "public-fixture"}
        with TemporaryDirectory() as scratch:
            ledger = Ledger(Path(scratch), openai_cap=dollars(72), dg_source_cap=dollars(190))
            prior = Bound(llm=12345, deepgram=67890)
            ledger.reserve("earlier-cohort", [("permanent-prior-hold", prior)])
            reader = Reader(ledger)
            with closing(ledger._db()) as db:
                db.execute("""INSERT INTO owner_windows(id,batch,profile,lane,opening,precision,slots,state,opening_evidence)
                              VALUES('prior','older','original-model','dev-v0',1000,1,'[[0,"clean"]]','posted','{}')""")
            dev = WaveRun(ledger, config, reader)
            kinds = ("policy", "single")
            jobs = [({"type": kinds[i % 2]}, "noise_codec" if i < 420 else "clean", 1) for i in range(700)]
            ready = [(i, 0) for i in range(len(jobs))]
            def price(i):
                return ceiling(True, caps=for_type(config, jobs[i][0]["type"]), model_id="gpt-6-luna")
            for target in (150, 500, 50):
                slots = dev.choose("frozen-dev", ready, jobs, price)
                self.assertEqual(len(slots), target)
                with closing(ledger._db()) as db:
                    amounts = db.execute("""SELECT SUM(s.reserved_llm), SUM(s.reserved_dg) FROM spend s
                                           JOIN owner_tickets t USING(ticket) WHERE t.window_id=?""", (dev.id,)).fetchone()
                    self.assertEqual(amounts, (sum(price(i).llm for i, _ in slots), sum(price(i).deepgram for i, _ in slots)))
                    db.execute("UPDATE owner_windows SET state='posted' WHERE id=?", (dev.id,))
                selected = set(slots)
                ready = [r for r in ready if r not in selected]
            paired = WaveRun(ledger, {**config, "protocol": "heldout-interleave-v1"}, reader)
            # Four anonymous public scratch slots, with real prices. Only the first two fit.
            pair_jobs = [({"type": kind}, "noise_codec", 1) for kind in ("policy", "policy", "single", "single")]
            quotes = [ceiling(True, caps=for_type(config, s["type"]), model_id="gpt-6-luna") for s, _, _ in pair_jobs]
            reader.balance = quotes[0].deepgram + quotes[1].deepgram + quotes[2].deepgram
            self.assertEqual(paired.choose("paired-diagnostic", list(enumerate([0] * 4)), pair_jobs, quotes.__getitem__),
                             [(0, 0), (1, 0)])
            with closing(ledger._db()) as db:
                self.assertEqual(db.execute("SELECT state,llm,dg FROM spend WHERE ticket='permanent-prior-hold'").fetchone(),
                                 ("reserved", prior.llm, prior.deepgram))
                self.assertEqual(db.execute("SELECT state FROM owner_windows WHERE id='prior'").fetchone(), ("posted",))

    def test_supported_postfreeze_queues_do_not_dispatch_an_old_model(self):
        args = SimpleNamespace(live=True, workers=1, v0_checkout="v0-tree", v1_checkout="v1-tree",
                               cache="sealed-audio", out="paired-output", pack="owner-input", stop_at=None,
                               luna=True, dev_cache="public-audio")
        invocations = []
        self.assertEqual(run_queues(args, run=lambda args: invocations.append(args) or 0), 0)
        self.assertEqual(len(invocations), 3)
        paired, audio, text = invocations
        self.assertIn("--luna", paired)
        self.assertEqual(audio[2:4], ["runner.paired_frozen", "dev"])
        self.assertEqual(text[2:4], ["runner.paired_frozen", "dev"])
        self.assertIn("public-audio", audio)
        self.assertIn("text", text)

    def test_profile_requires_current_transport_exact_sample_and_twice_observed_caps(self):
        common = model_contract(ROOT)
        runtime = shared_runtime(ROOT, common)
        table = public_caps()
        profile = {**{k: common[k] for k in FIELDS}, "schema": 1, "caps": worst(table["caps_by_type"].values()),
                   "type_cap_policy": table, "sizing_rows_sha256": table["sizing_rows_sha256"],
                   "shared_runtime_sha256": runtime, "paired_luna_acoustic_pilot": "public-fixture",
                   "forecast": {"owner_read_forecast_fits": True}, "speech_policy": POLICY,
                   "posted_pilot": {"status": "posted", "batch": "public-fixture"},
                   "observations": {"v0_smokes": 10, "long_dev_text": 3, "clean_audio": 13}}
        with TemporaryDirectory() as scratch, patch("runner.paired_qualification.model_contract", return_value=common), \
                patch("runner.paired_qualification.shared_runtime", return_value=runtime):
            root = Path(scratch)
            path = root / PIN
            path.parent.mkdir()
            def write(p):
                path.write_text(json.dumps({**p, "profile_sha256": plan_sha256(p)}))
            write(profile)
            self.assertEqual(frozen_profile(root)["model_id"], "gpt-6-luna")
            for changed in ({"provider_api": "chat_completions"}, {"model_id": "retired"},
                            {"shared_runtime_sha256": "other"}, {"observations": {"v0_smokes": 10}},
                            {"posted_pilot": {"status": "decision_required", "batch": "public-fixture"}},
                            {"caps": {**profile["caps"], "output_tokens": 1}}):
                write({**profile, **changed})
                with self.assertRaises(ValueError):
                    frozen_profile(root)

    def test_historical_checkout_with_no_runner_uses_qualified_host_and_both_real_agent_classes(self):
        smoke = next(s for s in load_pack(ROOT / "battery/scenarios/smoke", "smoke") if s["type"] == "policy")
        common = model_contract(ROOT)
        table = public_caps()
        profile = {**{k: common[k] for k in FIELDS}, "caps": worst(table["caps_by_type"].values()),
                   "type_cap_policy": table, "profile_sha256": "public-fixture",
                   "shared_runtime_sha256": "public-runtime", "speech_policy": "public-test",
                   "paired_luna_acoustic_pilot": "public-qualification", "reservation_wave_size": None}
        packets = []
        def transport(request, **_):
            packets.append((request.full_url, json.loads(request.data)))
            i = len(packets)
            return Stream([terminal([message("You can ask about an early payoff.")], response_id=f"resp_fixture_{i}")],
                          f"req_fixture_{i}")

        with TemporaryDirectory() as scratch:
            checkout = Path(scratch) / "old"
            checkout.mkdir()
            git(checkout, "init", "-q")
            sources = policy_inputs(ROOT, "v1")
            for name in sources:
                if name == "agent/v1.py":
                    continue
                dest = checkout / name
                dest.parent.mkdir(exist_ok=True, parents=True)
                shutil.copyfile(ROOT / name, dest)
            git(checkout, "add", ".")
            git(checkout, "commit", "-qm", "public baseline policy fixture")
            git(checkout, "tag", "v0-frozen")
            shutil.copyfile(ROOT / "agent/v1.py", checkout / "agent/v1.py")
            git(checkout, "add", "agent/v1.py")
            git(checkout, "commit", "-qm", "public revised policy fixture")
            git(checkout, "tag", "v1-frozen")
            self.assertFalse((checkout / "runner").exists())
            ledger = Ledger(Path(scratch) / "ledger", openai_cap=1_000_000_000)
            seen = set()
            for n, version in enumerate(("v0", "v1"), 1):
                git(checkout, "checkout", "-q", "--detach", version + "-frozen")
                meta = {**slot_config(profile, smoke["type"]), "agent_version": version, "frozen_commit": git(checkout, "rev-parse", "HEAD"),
                        "condition": "text", "attempt": 1, "call_id": f"public-fixture-{n}", "repeat": 1}
                bound = ceiling(False, caps=Caps(**meta["caps"]), model_id=profile["model_id"])
                ledger.reserve("public-fixture", [(prepaid_ticket(meta), bound)])
                with patch("runner.paired_frozen.committed_profile", return_value=profile), \
                        patch("runner.paired_profile.openai_model", side_effect=lambda **kw: openai_model(**kw, transport=transport)), \
                        patch("os.environ", ChainMap({"OPENAI_API_KEY": "offline-public-fixture"}, os.environ)):
                    record, receipt = perform({"scenario": smoke, "meta": meta, "ledger": ledger.path,
                                               "policy_checkout": checkout})
                self.assertIsNotNone(receipt)
                self.assertGreater(receipt.llm, 0)
                self.assertEqual(verify_record(smoke, record, seen), receipt.llm)
                self.assertIsNone(model_amount(record, seen))
            self.assertTrue(all(url.endswith("/responses") and p["model"] == "gpt-6-luna" for url, p in packets))
            (checkout / "bank/RULES.md").write_text("public changed rule", encoding="utf8")
            with self.assertRaisesRegex(ValueError, "differ"):
                compatible_checkout(ROOT, checkout, "v1")

    @unittest.skipUnless(find_spec("pipecat"), "requires pinned direct-PCM voice dependencies")
    def test_direct_pcm_entry_selects_paired_model_before_speech_provider_is_constructed(self):
        from agent.voice.battery import _audio_call
        smoke = load_pack(ROOT / "battery/scenarios/smoke", "smoke")[0]
        profile = model_contract(ROOT)
        marker = RuntimeError("offline provider dispatch reached")
        with patch("runner.paired_profile.paired_meter", side_effect=marker) as make_model:
            coro = _audio_call(smoke, {**profile, "agent_version": "v0", "condition": "clean"}, live=True,
                               openai_key="offline", deepgram_key=None, output_dir=None, sources={}, pace=True, stt_errors=None)
            try:
                with self.assertRaisesRegex(RuntimeError, "offline provider dispatch"):
                    coro.send(None)
            finally:
                coro.close()
            meta, key, caps = make_model.call_args.args
            self.assertEqual((meta["model_id"], meta["provider_api"], key, asdict(caps)),
                             ("gpt-6-luna", "responses", "offline", profile["caps"]))


if __name__ == "__main__":
    unittest.main()
