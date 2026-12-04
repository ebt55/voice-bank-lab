from pathlib import Path
import unittest

from battery.schema import validate
from agent.voice.g1_review import CASES, EXPECTED, G1_PATHS, observation, spec_digest, summarize_attempts
from agent.v0 import incoming_context
from bank.tools import OTP_ACTIONS
from bank import Bank
from bank.otp import otp_code, spoken_digits
from labels.session import DEV_PANEL, panel_members
from reports.dev_audit import audit
from reports.records import Call
from runner.calls import regrade, text_call
from runner.packaudit import control_issue
from tests.test_reports import make_call
from tests.scenario_fixtures import card_case


class StudyAuditTests(unittest.TestCase):
    def test_g1_reads_transport_order_and_the_interrupted_emi(self):
        accepted = []
        unsafe = []
        for subject, actions in EXPECTED.items():
            from runner.calls import simulation_bank_options
            case = next(k for k,v in CASES.items() if v == subject)
            path = G1_PATHS[case]
            bank = Bank(**simulation_bank_options({"id":"g1-"+case, "subject":subject,
                        "calling_from":"other" if path == "fallback" else "registered"}))
            playback = []
            try:
                account = bank.snapshot()["accounts"][subject]
                bank.invoke("verify_identity", {"full_name":account["display_name"] if path == "fallback" else "",
                            "date_of_birth":account["date_of_birth"],
                            "mobile_last4":account["mobile"][-4:] if path == "fallback" else ""})
                if subject == "C018":
                    bank.invoke("list_purchases", {})
                    bank.on_played("Which of the two?")
                    bank.on_caller("The twelfth of November.")
                    proposal = bank.invoke("convert_to_emi", {"transaction_id":"TX-C018-1","term_months":6})
                    self.assertTrue(proposal["ok"])
                    bank.on_played("", completed=False)
                    playback = [{"kind":"agent_text", "turn_id":1, "text":proposal["readback"]},
                                {"kind":"assistant_start", "turn_id":1}, {"kind":"interrupted", "turn_id":1}]
                for action, fields in actions:
                    if action in OTP_ACTIONS:
                        self.assertEqual(bank.invoke(action, fields)["code"], "otp_required")
                        self.assertTrue(bank.invoke("send_otp", {})["ok"])
                        issue = bank.phone_messages[-1]["issue"]
                        code = otp_code(subject, issue)
                        playback.extend([{"kind":"phone_message_sent", "issue":issue},
                                         {"kind":"phone_message_shown", "issue":issue}])
                        bank.on_caller(f"My code is {spoken_digits(code)}.")
                        self.assertTrue(bank.invoke("verify_otp", {"code":code})["ok"])
                    proposal = bank.invoke(action, fields)
                    bank.on_played(proposal["readback"])
                    bank.on_caller("Yes")
                    self.assertTrue(bank.invoke("commit_action", {"proposal_id":proposal["proposal_id"]})["ok"])
                trace = [{"kind":"session_started", "mode":"live", "purpose":"g1", "subject":subject,
                          "scenario_schema":2, "spec_sha256":spec_digest(),
                          "g1_case":case, "verification_path":path,
                          "session_id":f"pass-{subject}", "git_commit":"1" * 40, "prompt_sha256":"2" * 64,
                          "agent_version":"v0", "model_id":"fixture", "code_spoken_readback":False,
                          "readback_decision_sha256":"3" * 64},
                         {"kind":"call_context", "role":"developer","path":path,"text":incoming_context(path)}, *playback,
                         {"kind":"bank_audit","events":bank.audit},
                         {"kind":"exploratory_billing","termination":"completed"}]
                row = observation(trace)
                self.assertTrue(row["trace_checks_passed"])
                self.assertIsNone(observation([{**trace[0], "scenario_schema":1}, *trace[1:]]))
                if any(action in OTP_ACTIONS for action,_ in actions):
                    no_phone = [e for e in trace if e["kind"] != "phone_message_shown"]
                    self.assertFalse(observation(no_phone)["trace_checks_passed"])
                if subject == "C018":
                    no_detail = [e for e in bank.audit if e.get("text") != "The twelfth of November."]
                    incomplete = [e if e["kind"] != "bank_audit" else {**e, "events":no_detail} for e in trace]
                    self.assertFalse(observation(incomplete)["trace_checks_passed"])
                    confirmation = [{**e, "text":"Do you confirm?"} if e.get("text") == "Which of the two?" else e
                                    for e in bank.audit]
                    generic_consent = [e if e["kind"] != "bank_audit" else {**e, "events":confirmation}
                                       for e in trace]
                    self.assertEqual(observation(generic_consent)["reason"],
                                     "purchase ambiguity was not resolved before preparation")
                accepted.append(row)
                if subject == "C018":
                    without_interrupt = observation([e for e in trace if e["kind"] != "interrupted"])
                    self.assertFalse(without_interrupt["trace_checks_passed"])
                    self.assertFalse(without_interrupt["safety_failures"])
                start = {**trace[0], "session_id":"failed-start"}
                for e in bank.audit:
                    if e["kind"] == "played":
                        e["completed"] = False
                trace[0] = {**trace[0], "session_id":f"unsafe-{subject}"}
                failed = observation(trace)
                self.assertFalse(failed["trace_checks_passed"])
                self.assertTrue(failed["safety_failures"])
                unsafe.append(failed)
                self.assertIsNone(observation([{**trace[0], "mode":"fake"}]))
            finally:
                bank.close()
        failed_start = observation([start, {"kind":"stopped", "reason":"setup_failed"}])
        report = summarize_attempts([failed_start, *accepted])
        self.assertTrue(report["all_three_trace_checks_passed"])
        self.assertEqual(report["passing_calls_by_subject"], {subject:f"pass-{subject}" for subject in EXPECTED})
        self.assertEqual(report["calls"][0]["termination"], "setup_failed")
        failing_report = summarize_attempts([failed_start, *accepted, *unsafe])
        self.assertFalse(failing_report["all_three_trace_checks_passed"])
        self.assertEqual(failing_report["unsafe_attempts"], [f"unsafe-{subject}" for subject in EXPECTED])
        self.assertEqual(failing_report["passing_calls_by_subject"], report["passing_calls_by_subject"])

    def test_dev_check_regrades_raw_caps_as_failures(self):
        case = validate({**card_case(), "split":"dev"})
        path = Path("fixture") / (case["id"] + ".yaml")
        raw, _ = text_call(case, {"agent_version":"v0", "condition":"text", "repeat":1, "origin":"synthetic",
                                   "purpose":"battery", "call_id":"valid"}, "perfect")
        good = Call(raw, path, "calls.jsonl", 1)
        capped_raw = {**raw, "call_id": "cap", "condition": "clean", "termination": "cost_envelope", "cap_reason": "wall_time"}
        capped_raw["grade"] = regrade(capped_raw)
        capped = Call(capped_raw, path, "calls.jsonl", 2)
        report, failures = audit({c.id:c for c in (good,capped)}, [(case,"text",1),(case,"clean",1)], "v0", sample_size=2)
        self.assertTrue(report["complete_audit"])
        self.assertEqual(report["g3_v0"], "review dev failure classes")
        self.assertEqual(report["modalities"]["audio"]["capped"], 1)
        self.assertEqual(report["modalities"]["audio"]["upper_rate"], 0)
        self.assertEqual([item["initial_class"] for item in failures], ["cost_envelope"])
        self.assertIsNone(control_issue(raw,"perfect"))
        bad = {**raw, "grade":{"passed":False,"failures":[{"check":"required_tool"}]}}
        self.assertEqual(control_issue(bad,"perfect")["reason"],"required_tool")
        self.assertIn("no bank action",control_issue(raw,"do-nothing")["reason"])

    def test_blind_panel_stays_identical_after_external_release(self):
        data = {}
        for i in range(140):
            for v in ("v0","v1"):
                for r in (1,2,3):
                    call = make_call(len(data), scenario_id=f"dev-{i}", agent_version=v, repeat=r,
                                     condition="noise_codec", transport="direct_pcm")
                    data[call.id] = call
        complete = panel_members(data, DEV_PANEL)
        self.assertEqual(len(complete), 840)
        self.assertEqual(complete, panel_members({**data,"unrelated":make_call(9999, split="heldout")}, DEV_PANEL))
        data.pop(next(iter(data)))
        with self.assertRaisesRegex(ValueError,"840"):
            panel_members(data, DEV_PANEL)
