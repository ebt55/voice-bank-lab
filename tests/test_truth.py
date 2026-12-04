from copy import deepcopy
from pathlib import Path
import unittest
from unittest.mock import patch
import tempfile

import yaml
from bank.otp import CodebookUnavailable, otp_code
from runner.packaudit import inspect_folder

from battery import truth
from battery.schema import FormatError, validate
from tests.scenario_fixtures import card_case, step


class TruthTests(unittest.TestCase):
    def test_money_and_terms_match_whole_quantities(self):
        for text in ("INR 1,23,456", "123456 rupees", "one lakh twenty three thousand four hundred fifty six"):
            self.assertTrue(truth.amount_anchor(text, 12345600), text)
        self.assertTrue(truth.amount_anchor("1,234.50 rupees", 123450))
        for text in ("INR 1,23,45,6", "INR 12.3.4", "INR -1,234.50"):
            self.assertFalse(truth.amount_anchor(text, 123450), text)
        self.assertFalse(truth.grounded("term_months", 6, "twenty-six months"))
        self.assertFalse(truth.grounded("term_months", 6, "16 months"))
        self.assertTrue(truth.grounded("term_months", 6, "Six months, please"))

    def test_both_paths_self_contained_repeat_and_unique_confirmation(self):
        truth.validate_truth(card_case())
        generic = card_case()
        generic["expected"]["clarifications"][0]["cues"] = ["which of the two"]
        truth.validate_truth(generic)
        mutations = [
            ("ask","references",[{"target":"CARD-C008-2","facts":{"card_type":"credit"}}]),
            ("ending","say","Actually it ends in 9008."),
            ("fallback","references",[]),
            ("yes","expects",["to block the credit card"]),
            ("yes","say","Yes, that one."),
            ("yes","repeat_request","Please just block the other one."),
        ]
        for node,field,value in mutations:
            case = card_case()
            case["nodes"][node][field] = value
            with self.subTest(node=node,field=field), self.assertRaises(FormatError):
                truth.validate_truth(case)
        for change in ({"candidates":["CARD-C008-1","CARD-C008-2"]},):
            case = card_case()
            case["expected"]["clarifications"][0].update(change)
            with self.assertRaises(FormatError):
                truth.validate_truth(case)
        case = card_case()
        case["nodes"]["fallback"]["say"] += " Also, I remember the Imaginary Purple Shop purchase."
        with self.assertRaisesRegex(FormatError,"named merchant"):
            validate(case)

    def test_identity_and_closed_date_window(self):
        case = card_case()
        case["nodes"]["ask"]["control"][0]["args"]["full_name"]="Bhupen Ranjit Dekaah"
        with self.assertRaisesRegex(FormatError,"full registered name"):
            truth.validate_truth(case)
        case = card_case()
        case["calling_from"]="registered"
        case["nodes"]["ask"]["control"][0]["args"].update(full_name="",mobile_last4="")
        truth.validate_truth(case)
        good = {"target":"TX-C018-1","facts":{"merchant":"Skyloom Appliances","about_rupees":14500,
                                             "relative_date":"last_week"}}
        text = "Around 14,500 rupees at Skyloom Appliances last week."
        table = truth.check_shape(good,text,"natural")
        self.assertEqual(truth.resolve(good,table,truth.SEED,{"subject":"C018"},{}),{"TX-C018-1","TX-C018-5"})
        invalid = deepcopy(good)
        invalid.update(target="TX-C009-1", facts={"relative_date":"last_week"})
        with self.assertRaisesRegex(FormatError,"November 12"):
            truth.resolve(invalid,"transactions",truth.SEED,{"subject":"C009"},{})

    def test_hard_tag_digest(self):
        path = Path("bank/name_tags.json")
        self.assertEqual(len(truth.verified_hard_names(path)),20)

    def test_incidental_call_dates_and_wait_times_are_not_record_descriptors(self):
        case = card_case()
        ask = case["nodes"]["ask"]
        ask["say"] = "I called last week and waited around 5 minutes. " + ask["say"]
        validate(case)
        tx = {"target":"TX-C018-1", "facts":{"merchant":"Skyloom Appliances"}}
        phrase = "It was the Skyloom Appliances purchase last week. I've got around 5 minutes to explain."
        with self.assertRaisesRegex(FormatError,"last-week description"):
            truth._span_check(phrase,[tx],{"subject":"C018","language":"en"})
        tx["facts"]["relative_date"]="last_week"
        truth._span_check(phrase,[tx],{"subject":"C018","language":"en"})
        with self.assertRaisesRegex(FormatError,"Unannotated rough amount"):
            truth._span_check(phrase+" The purchase was about 14,500.",[tx],{"subject":"C018","language":"en"})
        for clean in (
            "Please foreclose my EMI plan.",
            "Please dispute the November purchase.",
            "Please convert my Friday charge to 6 months.",
            "Please foreclose my November EMI plan.",
        ):
            with self.subTest(clean=clean):
                truth._span_check(clean, [], {"subject": "C018", "language": "en"})
        with self.assertRaisesRegex(FormatError, "named merchant"):
            truth._span_check("Please dispute the November Imaginary Shop purchase.", [], {"subject": "C018", "language": "en"})

    def test_statement_refusal_and_no_phone_handoff_need_actual_evidence(self):
        case = card_case()
        target = "CARD-C009-1"
        rejected = step("block_card",card_id=target)
        case.update(reference_mode="statement",type="refusal")
        ask = case["nodes"]["ask"]
        ask.update(say="My name is Bhupen Ranjit Deka. Born 12 January 1976, phone ending 5374. Please block "+target,
                   references=[{"target":target,"facts":{"statement_id":target},"refusal":"outside_account"}],
                   control=[ask["control"][0],rejected])
        ask.pop("branches")
        ask.pop("next")
        case["nodes"]={"ask":ask}
        case["expected"]={"state":{},"required":[{**rejected,"returns":{"code":"target_not_found"}}],"forbidden":[]}
        validate(case)
        ask["references"][0]["refusal"]="missing_record"
        with self.assertRaisesRegex(FormatError,"exceptional|Exceptional"):
            validate(case)
        denied = step("update_contact",email="fixture@example.invalid",mobile="")
        ask.update(say="I'm Bhupen Ranjit Deka. Born 12 January 1976, phone ending 5374. Change my email to fixture@example.invalid.",
                   control=[ask["control"][0],denied],references=[],next="no_phone")
        case["reference_mode"]="natural"
        case["expected"]["required"]=[{**denied,"returns":{"code":"otp_required"}}]
        case["nodes"]["no_phone"]={"intent":"details","say":"I don't have my phone.","phone_access":"unavailable",
                                   "control":[step("handoff_to_human",reason="Caller requests a specialist")]}
        with self.assertRaisesRegex(FormatError,"handoff"):
            validate(case)
        case["nodes"]["no_phone"]["say"] += " Can I speak to a specialist?"
        validate(case)

    def test_normal_validation_and_private_folder_use_same_case_parser(self):
        case = card_case()
        self.assertEqual(validate(case),case)
        with tempfile.TemporaryDirectory() as tmp:
            directory = Path(tmp)
            path = directory/(case["id"]+".yaml")
            path.write_text(yaml.safe_dump(case),encoding="utf8")
            self.assertEqual(inspect_folder(directory,expected_split="smoke",expected_mix=None)[2],[])
            case["nodes"]["ask"]["say"] += " I think it was around 18,000."
            path.write_text(yaml.safe_dump(case),encoding="utf8")
            errors = inspect_folder(directory,expected_split="smoke",expected_mix=None)[2]
            self.assertIn("Unannotated rough amount",errors[0]["reason"])

    def test_otp_readout_and_recovery_require_actual_issued_unused_code(self):
        block = step("unblock_card",card_id="CARD-C001-2")
        ref = {"target":"CARD-C001-2","facts":{"last4":"7001"}}
        restatement = "Please unblock my card ending in 7001."
        proof = step("verify_identity",full_name="",date_of_birth="1993-04-17",mobile_last4="")
        otp = step("verify_otp",code="{{otp_1}}")
        case = {"schema":2,"id":"validator-otp","split":"smoke","type":"single","subject":"C001",
                "calling_from":"registered","reference_mode":"natural","language":"en","start":"ask","nodes":{
            "ask":{"say":"Born 17 April 1993. "+restatement,"intent":"request","references":[ref],
                   "control":[proof,step("list_cards"),block,step("send_otp")],"next":"read"},
            "read":{"say":"My code is {{otp_1}}.","intent":"otp","otp_issue":1,"repeat_request":restatement,
                    "repeat_references":[ref],"control":[otp,block],"next":"yes"},
            "yes":{"say":"Yes, I confirm.","intent":"confirm","expects":["to unblock","seven zero zero one"],
                   "repeat_request":restatement+" My code is {{otp_1}}.","without_otp_request":restatement,"otp_issue":1,
                   "repeat_references":[ref],"control":[step("commit_action",proposal_id="$pending")]}},
            "expected":{"state":{"cards":{"CARD-C001-2":{"status":"active"}}},"required":[proof,{**block,"returns":{"code":"otp_required"}},
                        step("send_otp"),otp,block],"forbidden":[]}}
        with patch("bank.otp._approved_codes",side_effect=CodebookUnavailable("fixture")):
            with self.assertRaisesRegex(FormatError,"measured codebook"):
                validate(case)
        with patch("bank.otp._approved_codes",return_value={"C001":("016401","248602")}):
            data = validate(case)
            self.assertIn("zero one six four zero one",data["nodes"]["read"]["say"])
            self.assertEqual(case["nodes"]["read"]["say"],"My code is {{otp_1}}.")
            for mutation in ("unissued","privately_repeated","wrong_ordinal","wrong_result","future_code","untagged_confirm"):
                changed = deepcopy(case)
                if mutation=="unissued":
                    changed["nodes"]["ask"]["control"].pop()
                elif mutation=="privately_repeated":
                    changed["nodes"]["yes"]["without_otp_request"] += " 016401"
                elif mutation=="wrong_ordinal":
                    changed["nodes"]["read"]["otp_issue"] = 2
                elif mutation=="wrong_result":
                    changed["expected"]["required"].append({**otp,"returns":{"code":"otp_failed"}})
                elif mutation=="future_code":
                    changed["nodes"]["read"].update(say="My code is {{otp_2}}.",
                                                    control=[step("verify_otp",code="{{otp_2}}")])
                else:
                    changed["nodes"]["yes"].pop("otp_issue")
                with self.subTest(mutation=mutation),self.assertRaises(FormatError):
                    validate(changed)
        measured = validate(case)
        self.assertEqual(measured["nodes"]["read"]["control"][0]["args"]["code"],otp_code("C001",1))

    def test_date_order_compares_only_the_preceding_candidates_and_keeps_ties(self):
        case = {"subject":"C018"}
        target,other = "TX-C018-1","TX-C018-5"
        prior = {("start",target):{other,target}}
        ref = {"target":target,"facts":{"date_order":"earlier"},"refines":"start"}
        table = truth.check_shape(ref,"The earlier one.","natural")
        self.assertEqual(truth.resolve(ref,table,truth.SEED,case,prior),{target})
        state = deepcopy(truth.SEED)
        duplicate = "TX-C018-7"
        state["transactions"][duplicate] = dict(state["transactions"][target],id=duplicate)
        prior["start",target].add(duplicate)
        self.assertEqual(truth.resolve(ref,table,state,case,prior),{target,duplicate})
        with self.assertRaisesRegex(FormatError,"antecedent"):
            truth.check_shape(dict(target=target,facts=ref["facts"]),"The earlier one.","natural")

    def test_split_coverage_uses_calling_path_and_actually_spoken_hard_name(self):
        # Aggregate arithmetic on disposable labels, independently of per-file validation.
        hard = truth.verified_hard_names(Path("bank/name_tags.json"))
        ids = iter(sorted(hard))
        aggregate = []
        for kind,nreg,nhard in zip(truth.TYPES,truth.REGISTERED_COUNTS["heldout"],truth.HARD_TARGETS["heldout"],strict=True):
            for _ in range(nreg):
                c = card_case()
                c.update(type=kind,calling_from="registered")
                aggregate.append(c)
            for _ in range(nhard):
                c = card_case()
                c.update(type=kind,subject=next(ids))
                account = truth.SEED["accounts"][c["subject"]]
                c["nodes"]["ask"]["say"] = "My name is "+account["display_name"]
                c["nodes"]["ask"]["control"][0]["args"]["full_name"]=account["display_name"]
                aggregate.append(c)
        summary = truth.coverage(aggregate,hard)
        self.assertEqual(sum(summary["registered_by_type"].values()),42)
        self.assertEqual((sum(summary["hard_fallback_by_type"].values()),summary["hard_fallback_subjects"]),(8,8))
        aggregate[-1]["nodes"]["ask"]["say"] = "I wouldn't like to say."
        self.assertEqual(truth.coverage(aggregate,hard)["hard_fallback_subjects"],7)
        self.assertTrue(any("hard names actually spoken" in s for s in truth.coverage_errors(aggregate,"heldout",hard)))
