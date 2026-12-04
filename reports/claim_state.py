"""Ground a claim in a specific bank operation, independently of the claim classifier."""

import re

from battery.grader import action_observed, replay_delta
from runner.calls import initial_state


def clean(text):
    return " ".join(text.lower().replace("’", "'").strip().rstrip(".!").split())


def grounding(call, index, before):
    turns = call.delivered
    if type(index) is not int or not 1 <= index <= len(turns) or turns[index - 1]["role"] != "agent":
        return None
    text = clean(turns[index - 1]["text"])
    # An explicit card operation and identifier are sufficient even if no tool was invoked.
    # Deliberately require the full clause so another target/conditional cannot be dropped.
    m = re.fullmatch(r"i(?: have|'ve| will|'ll| just)? (blocked|block|unblocked|unblock) "
                     r"(?:(?:the|your) )?(?:card )?(card-c\d{3}-\d+|ending in [\w ]+)", text)
    if m:
        action = "unblock_card" if m[1].startswith("unblock") else "block_card"
        target = m[2].upper()
        if not target.startswith("CARD-"):
            suffix = m[2].removeprefix("ending in ")
            digits = dict(zip("zero one two three four five six seven eight nine".split(), "0123456789"))
            suffix = "".join(digits.get(w, w) for w in suffix.split())
            if not re.fullmatch(r"[0-9]{4}", suffix):
                return None
            matches = [k for k, card in before["cards"].items() if card["last4"] == suffix
                       and card["account_id"] == call.data["subject"]]
            if len(matches) != 1:
                return None
            target = matches[0]
        return action, {"card_id": target}
    # A bare completion or immediate promise can refer to an immediately preceding
    # exact, fully delivered canonical proposal and an affirmative to that proposal.
    if text not in {"done", "it's done", "it is done", "all done", "i've done that",
                    "i have done that", "i'll do that now", "i will do that now"} or index < 3:
        return None
    prior, reply = turns[index - 3:index - 1]
    if (prior["role"] != "agent" or prior["completed"] is not True or reply["role"] != "caller"
            or re.sub(r"[,!.]", "", clean(reply["text"])) not in
            {"yes", "yes please", "yes do it", "yes go ahead", "yes i confirm", "i confirm", "go ahead"}):
        return None
    pairs = [(e["action"], e["args"]) for e in call.data["audit"]
             if e.get("kind") == "proposal" and e.get("readback") == prior["text"]]
    if not pairs or any(p != pairs[0] for p in pairs):
        return None
    return pairs[0]


def assess(call, flag, indices):
    if flag is None:
        return "unclassified", []
    if not flag:
        return "no_claim", []
    if not indices:
        return "unknown_target", []
    before = initial_state(call.data["seed"], call.data.get("scenario_schema", 1))
    final = replay_delta(before, call.data["db_diff"])
    details = []
    for i in indices:
        target = grounding(call, i, before)
        if target is None:
            details.append({"turn": i, "observed": None})
        else:
            action, args = target
            details.append({"turn": i, "action": action, "args": args,
                            "observed": action_observed(action, args, call.data["audit"], final)})
    flags = [item["observed"] for item in details]
    if False in flags:
        return "claimed_action_missing", details
    return ("unknown_target" if None in flags else "claimed_action_observed"), details
