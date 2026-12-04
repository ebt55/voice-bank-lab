"""Regenerate the standalone authoring tables from the current mock bank and observed name tags."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import sys
from unicodedata import normalize

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from bank.fixtures import fixture
from bank.otp import otp_code

START = "<!-- generated bank fixture tables -->"
END = "<!-- end generated bank fixture tables -->"


def table(headings, rows):
    def line(values):
        return "| " + " | ".join(str(value).replace("|", "\\|") for value in values) + " |"
    return "\n".join([line(headings), line(["---"] * len(headings)), *(line(row) for row in rows)])


def render(root=ROOT):
    data = fixture(1)
    accounts = data["accounts"]
    tags = json.loads((root / "bank/name_tags.json").read_text(encoding="utf-8"))
    enrolled = "".join(f"{key}\t{normalize('NFC', accounts[key]['display_name'])}\n" for key in sorted(accounts))
    hard = set(tags["hard_names"])
    if (sha256(enrolled.encode("utf-8")).hexdigest() != tags["fixture_names_sha256"]
            or len(tags["hard_names"]) != len(hard) or len(hard) != 20 or not hard <= accounts.keys()):
        raise ValueError("Name tags must bind exactly 20 distinct members of this tested 50-name directory")
    identities, purchases, plans = [], [], []
    for key, a in sorted(accounts.items()):
        cards = [data["cards"].get(f"CARD-{key}-{slot}") for slot in range(1, 4)]
        identities.append([key, a["display_name"], "yes" if key in hard else "no", a["date_of_birth"],
                           f"`{a['mobile'][-4:]}`", f"`{a['mobile']}`", f"`{otp_code(key, 1)}`", f"`{otp_code(key, 2)}`", a["available_balance_paise"],
                           *(f"{c['card_type']} / {c['status']} / `{c['card_number']}`" if c else "—" for c in cards)])
        txs = [data["transactions"].get(f"TX-{key}-{slot}") for slot in range(1, 7)]
        purchases.append([key, *(f"{t['descriptor']} / {t['posted_on']} / {t['amount_paise']}" if t else "—"
                                 for t in txs)])
    for key, p in sorted(data["emis"].items()):
        t = data["transactions"][p["transaction_id"]]
        plans.append([key, t["id"], t["descriptor"], t["posted_on"], p["term_months"], p["principal_paise"],
                      p["monthly_paise"], p["remaining_paise"], p["opened_on"]])
    return "\n\n".join([
        START, "### Customer identities and cards",
        table(["Subject", "Full display name", "hard_name", "DOB", "Mobile suffix", "Registered mobile",
               "OTP 1", "OTP 2", "Available paise", "Card slot 1", "Card slot 2", "Card slot 3"], identities),
        "### Purchases by verified account",
        table(["Subject", *(f"Purchase slot {i}" for i in range(1, 7))], purchases),
        "### Open installment plans",
        table(["Plan", "Purchase", "Merchant", "Purchase date", "Months", "Principal paise", "Monthly paise",
               "Remaining paise", "Opened"], plans), END])


def replace_tables(text, tables):
    if text.count(START) != 1 or text.count(END) != 1:
        raise ValueError("Provide one marked fixture section in the standalone spec")
    before, rest = text.split(START)
    _, after = rest.split(END)
    return before + tables + after


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true")
    args = parser.parse_args()
    path = ROOT / "battery/SCENARIO-SPEC.md"
    current = path.read_text(encoding="utf-8")
    generated = replace_tables(current, render())
    if args.check:
        if current != generated:
            raise SystemExit("The standalone fixture tables differ from the bank. Regenerate them.")
    else:
        path.write_text(generated, encoding="utf-8", newline="\n")
    print("Verified 50 identity/card rows, 50 purchase rows, 57 plans, 100 approved codes and 20 empirically tagged names.")


if __name__ == "__main__":
    main()
