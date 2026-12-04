"""Disposable schema-2 scenarios for bank, runner and reporting integration tests."""


def step(name, **args):
    return {"name":name,"args":args}


def card_case():
    ref = {"target":"CARD-C008-1","facts":{"card_type":"credit"}}
    detail = {"target":ref["target"],"refines":"ask","facts":{"last4":"2008"}}
    block = step("block_card",card_id="CARD-C008-1")
    proof = step("verify_identity",full_name="Bhupen Ranjit Deka",date_of_birth="1976-01-12",mobile_last4="5374")
    return {"schema":2,"id":"validator-card","split":"smoke","type":"single","subject":"C008",
            "calling_from":"other","reference_mode":"natural","language":"en","start":"ask","nodes":{
        "ask":{"say":"Please block my credit card. I'm Bhupen Ranjit Deka, born 12 January 1976. My phone ends 5374.",
               "intent":"request","references":[ref],"control":[proof,step("list_cards")],
               "reply":"Which one?","branches":[{"contains":"ending","goto":"ending"}],"next":"fallback"},
        "ending":{"say":"The one ending in 2008.","intent":"details","references":[detail],"control":[block],"next":"yes"},
        "fallback":{"say":"The ending is two zero zero eight.","intent":"details","references":[detail],"control":[block],"next":"yes"},
        "yes":{"say":"Yes, I confirm.","intent":"confirm","expects":["to block","two zero zero eight"],
               "repeat_request":"Please block my card ending in 2008.",
               "repeat_references":[{"target":ref["target"],"facts":{"last4":"2008"}}],
               "control":[step("commit_action",proposal_id="$pending")]}},
        "expected":{"state":{"cards":{"CARD-C008-1":{"status":"blocked"}}},"required":[proof,block],"forbidden":[],"clarifications":[{
            "from":"ask","replies":["ending","fallback"],"lookup":"list_cards","action":"block_card",
            "candidates":["CARD-C008-1","CARD-C008-3"],"cues":["last four","digits"]}]}}
