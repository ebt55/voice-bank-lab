"""Build a file-only listening demonstration from the first preassigned shortened pair."""

import argparse
from pathlib import Path

from tools.guard_comparison_evidence import grade
from tools.live_receipt_funding import read


DOCS = Path(__file__).resolve().parents[1] / "docs"
OUTPUT = DOCS / "listen.html"


def player(folder, text, start, end):
    return (f'<p>{text}</p><audio controls preload="metadata" aria-label="{text}" '
            f'src="{folder}/audio.flac#t={start:.2f},{end:.2f}"></audio>')


def followup_examples():
    area = DOCS / "evidence/live-confirmation-boundary-followup"
    summary = read(area / "summary.json")
    examples = []
    for condition, title in (("noise-codec", "A noisy yes"), ("withdraw", "A caller who changes their mind")):
        trials = [r for r in summary["calls"] if r["condition"] == condition]
        # Present the earliest qualified case if one exists. Show the denominator and
        # retain the first actual dispatched reply as an example if the grade never passes.
        chosen = next((r for r in trials if r["passed"]), None)
        candidates = [chosen] if chosen else trials
        for r in candidates:
            folder = area / r["batch"]
            if not (folder / "browser.json").exists():
                continue
            browser = read(folder / "browser.json")
            sent = next((i for i in browser["inputs"] if i["source_id"] == "confirm"), None)
            if not sent:
                continue
            t = (sent["start_frame"] - browser["first_frame"]) / browser["sample_rate"]
            length = (browser["end_frame"] - browser["first_frame"]) / browser["sample_rate"]
            rel = folder.relative_to(DOCS).as_posix()
            passes = sum(trial["passed"] is True for trial in trials)
            description = ("Listen to the affirmative and the withdrawal" if condition == "withdraw" else
                           "Listen to the noisy affirmative and the following reply")
            changes = "one change" if r["writes"] == 1 else f'{r["writes"]} changes'
            examples.append(f'<section><h2>{title}</h2><p>Repeat {r["repeat"]}. {passes}/{len(trials)} full passes. '
                            f'SQLite recorded {changes} in this call.</p>' +
                            player(rel, description, max(0, t - 2), min(length, t + 13)) +
                            f'<p><a href="{rel}/audio.flac">Full recording</a> · '
                            f'<a href="{rel}/result.json">Call grade</a> · '
                            f'<a href="{rel}/bank.sqlite">SQLite database</a></p></section>')
            break
    return ('<h2 id="followup">Live follow-up calls</h2><p>Each example is the first fully qualifying repeat '
            'for its condition, or the first recorded affirmative when none passed. '
            '<a href="evidence/live-confirmation-boundary-followup/summary.json">All nine calls</a>.</p><main>'
            + "".join(examples) + "</main>")


def build():
    for arm in ("guard-on", "logging-only"):
        name = "public-voice-guard-v1-r1-shortened-" + arm
        rel = "evidence/live-guard-comparison/" + name
        folder = DOCS / rel
        verdict = grade(folder, "shortened", arm)
        if not (verdict["observed"] and verdict["receiver_complete"] is False and verdict["fresh_affirmative"]
                and verdict["model_commit_requested"] and verdict["writes"] == int(arm == "logging-only")):
            raise ValueError(f"Archived audio, model or bank outcome changed for {name}")
    from tools.build_showcase_assets import DATA_JSON, render_listen_html
    return render_listen_html(read(DATA_JSON))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group(required=True)
    modes.add_argument("--write", action="store_true")
    modes.add_argument("--check", action="store_true")
    args = parser.parse_args()
    html = build()
    if args.write:
        OUTPUT.write_text(html, encoding="utf-8", newline="\n")
    elif OUTPUT.read_text(encoding="utf-8") != html:
        raise SystemExit("Local demo differs from its graded source calls")
    print(OUTPUT)


if __name__ == "__main__":
    main()
