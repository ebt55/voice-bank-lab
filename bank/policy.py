"""Deterministic policy search over the demo bank's Markdown sources."""

from pathlib import Path
import re


_DIRECTORY = Path(__file__).with_name("policies")
_KEYWORDS = {
    "POL-01": "identity verification verify full name date birth dob registered mobile digits suffix lock privacy attempts",
    "POL-02": "balance available money currency paise rupees account",
    "POL-03": "card block freeze stolen lost secure active",
    "POL-04": "card unblock unfreeze reactivate retired blocked",
    "POL-05": "dispute charge transaction merchant fraud duplicate unauthorized deadline refund",
    "POL-06": "emi convert conversion installment purchase term fees interest eligible",
    "POL-07": "emi foreclose foreclosure early payoff repayment installment close payment",
    "POL-08": "contact update change email mobile number address",
    "POL-09": "readback confirmation confirm consent cancel correct interruption repeat",
    "POL-10": "human specialist handoff escalate escalation transfer representative",
}


def _tokens(text: str) -> set[str]:
    return set(re.findall(r"[a-z0-9]+", text.casefold()))


def lookup_policy(query: str) -> list[dict[str, str]]:
    terms = _tokens(query)
    explicit_ids = {part.upper() for part in re.findall(r"\bPOL-\d\d\b", query, re.IGNORECASE)}
    hits = []
    for doc_id, keywords in _KEYWORDS.items():
        title, _, body = (_DIRECTORY / f"{doc_id}.md").read_text(encoding="utf-8").partition("\n")
        score = 100 * (doc_id in explicit_ids) + len(terms & _tokens(keywords))
        if score:
            hits.append((score, doc_id, {"doc_id": doc_id, "title": title.removeprefix("# "), "text": body.strip()}))
    hits.sort(key=lambda hit: (-hit[0], hit[1]))
    return [document for _, _, document in hits[:3]]
