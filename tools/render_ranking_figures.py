"""Render the public paired-result figures from the verified ranking-reversal.json."""

import argparse
from functools import lru_cache
import json
from pathlib import Path

import matplotlib as mpl
from matplotlib.backends.backend_agg import FigureCanvasAgg
from matplotlib.figure import Figure
from matplotlib.font_manager import FontProperties
from matplotlib.lines import Line2D
from PIL import Image, ImageDraw, ImageFont


ROOT = Path(__file__).resolve().parents[1]
REPORT = ROOT / "docs/evidence/ranking-reversal.json"
PAPER = "#F6F4ED"
INK = "#112B30"
MUTED = "#425C5D"
RULE = "#C5D1CB"
GAIN = "#006B62"
LOSS = "#9F3D27"
CONDITIONS = (("clean", "Clean audio"), ("noise_codec", "Noise + codec"))


def resolve_fonts(portable):
    """Use the original editorial faces as a set, or Matplotlib's bundled equivalents."""
    faces = {"body": ("segoeui.ttf", "DejaVuSans.ttf"),
             "bold": ("seguisb.ttf", "DejaVuSans-Bold.ttf"),
             "display": ("georgia.ttf", "DejaVuSerif.ttf"),
             "mono": ("consola.ttf", "DejaVuSansMono.ttf")}
    if not portable:
        try:
            # Pillow searches the host's font directories for bare filenames.
            return {role: ImageFont.truetype(names[0], 16).path for role, names in faces.items()}
        except OSError:
            pass
    bundled = Path(mpl.get_data_path()) / "fonts/ttf"
    return {role: str(bundled / names[1]) for role, names in faces.items()}


@lru_cache(maxsize=96)
def font(filename, size):
    return ImageFont.truetype(filename, size)


def signed(value, digits=1):
    value = round(value, digits)
    if value == 0:
        return f"{0:.{digits}f}"
    return f"{value:+.{digits}f}".replace("-", "−")


def cohort_design(report):
    all_arms = [report["blind_audio"][policy][condition] for policy in ("v1", "v2") for condition, _ in CONDITIONS]
    sizes = {(row["scenarios"], row["assigned_per_arm"]) for row in all_arms}
    if len(sizes) != 1:
        raise ValueError("The common-scenario caption requires equal enrollment across both waves and conditions")
    scenarios, assigned = sizes.pop()
    repeats, remainder = divmod(assigned, scenarios)
    if remainder or repeats < 1:
        raise ValueError("Expected complete repeated blind assignments")
    return scenarios, repeats


def headline(report, fonts, directory):
    dev = report["dev_text"]
    counts = [f"{passed}/{graded}" for passed, graded in zip(dev["passed"], dev["graded"], strict=True)]
    rows = [("Public dev", "Text", dev["scenario_delta_pp"], counts)]
    for condition, label in CONDITIONS:
        result = report["blind_audio"]["v1"][condition]
        counts = [f"{passed}/{result['assigned_per_arm']}" for passed in result["passed"]]
        rows.append(("New callers", label, result["delta_pp"], counts))
    if any(abs(delta) > 40 or len(values) != 2 for _, _, delta, values in rows):
        raise ValueError("Headline scale or pass-count columns do not cover these data")

    base = Image.new("RGB", (1280, 760), PAPER)
    canvas = ImageDraw.Draw(base)

    def label(draw, x, y, text, size, color=INK, role="body", anchor="lt", width=None):
        face = font(fonts[role], size)
        while width and face.getlength(text) > width:
            size -= 1
            face = font(fonts[role], size)
        draw.text((x, y), text, font=face, fill=color, anchor=anchor)

    def axis(value):
        return 385 + (value + 40) / 80 * (974 - 385)

    label(canvas, 56, 31, "VOICE AGENT BATTERY", 19, GAIN, "bold")
    label(canvas, 1224, 32, "FROZEN v1 AGAINST v0", 18, MUTED, "mono", "rt")
    canvas.line((56, 71, 1224, 71), fill=RULE, width=2)
    label(canvas, 53, 99, "The dev-set winner lost on new callers.", 60, INK, "display", width=1170)
    label(canvas, 56, 190, "Change in task success, in percentage points. Each row compares both agents on the same callers.",
          24, MUTED, width=1168)
    label(canvas, 56, 265, "Evaluation", 21, MUTED, "bold")
    label(canvas, 688, 265, "Paired difference", 21, MUTED, "bold", "mt")
    label(canvas, 1132, 265, "Passed / graded", 21, MUTED, "bold", "mt")
    for x, version in ((1078, "v0"), (1180, "v1")):
        label(canvas, x, 308, version, 18, MUTED, "mono", "mt")
    for tick in (-40, -20, 0, 20, 40):
        x = round(axis(tick))
        canvas.line((x, 345, x, 610), fill=INK if tick == 0 else RULE, width=2 if tick == 0 else 1)
        label(canvas, x, 311, signed(tick, 0), 17, MUTED, "mono", "mt")
    canvas.line((56, 340, 1224, 340), fill=RULE, width=2)
    row_heights = (391, 490, 570)
    for (study, mode, _, passes), y in zip(rows, row_heights, strict=True):
        label(canvas, 56, y - 22, study, 22, INK, "bold")
        label(canvas, 56, y + 11, mode, 19, MUTED)
        for x, value in zip((1078, 1180), passes, strict=True):
            label(canvas, x, y, value, 18, INK, "mono", "mm")
    canvas.line((56, 441, 1224, 441), fill=RULE, width=1)
    canvas.line((56, 628, 1224, 628), fill=RULE, width=2)
    scenarios, repeats = cohort_design(report)
    footnote = (f"Text Δ uses {dev['complete_scenarios']} complete scenario pairs. "
                f"Audio uses {scenarios} scenarios × {repeats} repeats per arm and condition.")
    label(canvas, 56, 655, footnote, 22, width=1168)
    label(canvas, 56, 698, "The new scripts were independently authored and spoken. "
          "Both policies used call limits sized on the baseline.", 18, MUTED, width=1168)

    def frame(progress):
        image = base.copy()
        draw = ImageDraw.Draw(image)
        zero = axis(0)
        for row, y, fraction in zip(rows, row_heights, progress, strict=True):
            value = row[2]
            end = axis(value * fraction)
            if fraction > 0:
                draw.rounded_rectangle((round(min(zero, end)), y - 11, round(max(zero, end)), y + 11),
                                       radius=4, fill=GAIN if value > 0 else LOSS)
            if fraction > .995:
                positive = value > 0
                label(draw, round(end) + (-9 if positive else 9), y, f"{signed(value)} pp",
                      17, "white", "bold", "rm" if positive else "lm")
        return image

    frame((1, 1, 1)).save(directory / "text-to-voice.png", optimize=True)

    def ease(phase):
        phase = min(1, max(0, phase))
        return phase * phase * (3 - 2 * phase)

    timeline = [((0, 0, 0), 400)]
    timeline.extend(((ease(i / 10), 0, 0), 65) for i in range(1, 11))
    timeline.append(((1, 0, 0), 650))
    timeline.extend(((1, ease(i / 10), ease((i - 2) / 10)), 65) for i in range(1, 13))
    timeline.append(((1, 1, 1), 2400))
    frames = [frame(progress).resize((960, 570), Image.Resampling.LANCZOS) for progress, _ in timeline]
    palette = frames[-1].quantize(colors=150, method=Image.Quantize.MEDIANCUT)
    encoded = [image.quantize(palette=palette, dither=Image.Dither.NONE) for image in frames]
    encoded[0].save(directory / "text-to-voice.gif", save_all=True, append_images=encoded[1:],
                    duration=[ms for _, ms in timeline], loop=0, optimize=True, disposal=1)


def intervals(report, fonts, directory):
    muted, rule, teal, rust = "#435C5D", "#C3CFC8", "#006963", "#9E3D28"
    figure = Figure(figsize=(12.8, 8.1), facecolor=PAPER, dpi=145)
    FigureCanvasAgg(figure)

    def text(x, y, value, size, role="body", color=INK, align="left", width=None):
        artist = figure.text(x, y, value, ha=align, va="center", color=color,
                             fontproperties=FontProperties(fname=fonts[role], size=size))
        if width:
            actual = artist.get_window_extent(figure.canvas.get_renderer()).width
            available = width * figure.bbox.width
            if actual > available:
                artist.set_fontsize(size * available / actual)

    def horizontal(y):
        figure.add_artist(Line2D([.045, .955], [y, y], transform=figure.transFigure, color=rule, linewidth=.9))

    text(.045, .945, "VOICE AGENT BATTERY", 12, "bold", teal)
    text(.955, .945, "FROZEN EVALUATION  /  PAIRED BY CALLER", 10, "mono", muted, "right")
    horizontal(.913)
    text(.045, .850, "How the candidates fared on independently written calls", 26, "display", width=.91)
    text(.045, .786, "Change in task success against the same-wave baseline, in percentage points.", 15, color=muted)
    bottom, height = .236, .405
    axes = figure.add_axes([.295, bottom, .405, height], facecolor=PAPER)
    axes.set_xlim(-40, 23)
    axes.set_ylim(-.62, 3.67)
    axes.set_yticks([])
    ticks = (-40, -30, -20, -10, 0, 10, 20)
    axes.set_xticks(ticks, [signed(value, 0) for value in ticks])
    axes.tick_params(axis="x", length=0, labelsize=10, pad=9, colors=muted)
    for tick_label in axes.get_xticklabels():
        tick_label.set_fontproperties(FontProperties(fname=fonts["mono"], size=10))
    for spine in axes.spines.values():
        spine.set_visible(False)
    for value in ticks:
        axes.axvline(value, color=INK if value == 0 else rule, linewidth=1.25 if value == 0 else .55,
                     zorder=1 if value == 0 else 0)
    text(.045, .705, "Paired comparison", 12, "bold")
    text(.731, .705, "Difference [95% CI]", 12, "bold")
    text(.955, .705, "Holm p", 12, "bold", align="right")
    horizontal(.672)
    positions = iter((3.05, 2.23, .96, .14))
    for version in ("v1", "v2"):
        for condition, _ in CONDITIONS:
            result = report["blind_audio"][version][condition]
            low, high, delta = (result[key] for key in ("ci_low_pp", "ci_high_pp", "delta_pp"))
            if not -40 <= low <= delta <= high <= 23:
                raise ValueError("The blind comparison interval falls outside the recorded study's scale")
            y = next(positions)
            color = rust if version == "v1" else teal
            axes.plot([low, high], [y, y], color=color, linewidth=2.2, solid_capstyle="round")
            axes.plot([low, high], [y, y], "|", color=color, markersize=10)
            axes.plot([delta], [y], marker="o" if version == "v1" else "D", color=color, markersize=8.5)
            label_y = bottom + (y + .62) / 4.29 * height
            text(.045, label_y, version + " vs v0", 13, "bold")
            text(.135, label_y, "Clean" if condition == "clean" else "Noise + codec", 12, color=muted, width=.15)
            text(.731, label_y, f"{signed(delta)}  [{signed(low)}, {signed(high)}]", 11.5, "mono", width=.169)
            text(.955, label_y, f"{result['paired_t_holm_p']:.4f}".rstrip("0"), 10.5, "mono", align="right")
    horizontal(.185)
    scenarios, repeats = cohort_design(report)
    repeat_word = "three" if repeats == 3 else str(repeats)
    text(.045, .141, f"Each row compares {scenarios} scenarios, repeated {repeat_word} times per arm. "
         "Intervals are paired scenario bootstraps.", 12, color=muted, width=.91)
    text(.045, .094, "Wave 2 reused the scenarios after wave 1 aggregate results were seen. "
         "The v2.2 release was tested on public cases only.", 10.8, color=muted, width=.91)
    figure.savefig(directory / "blind-audio.png", dpi=145, facecolor=PAPER)


def confirmation_path(fonts, directory):
    """Draw the live voice checks and the bank decision as separate events."""
    image = Image.new("RGB", (1280, 840), PAPER)
    draw = ImageDraw.Draw(image)

    def text(x, y, value, size, role="body", color=INK):
        draw.text((x, y), value, font=font(fonts[role], size), fill=color, anchor="lt")

    def card(rect, fill="#FFFFFF"):
        draw.rounded_rectangle(rect, radius=14, fill=fill, outline=RULE, width=2)

    def down(x, start, end):
        draw.line((x, start, x, end - 7), fill=MUTED, width=3)
        draw.polygon([(x - 6, end - 9), (x + 6, end - 9), (x, end)], fill=MUTED)

    text(52, 29, "VOICE AGENT BATTERY", 18, "bold", GAIN)
    text(52, 75, "Before the bank changes a record", 52, "display")
    text(54, 146, "A live voice call with voice activity detection and the withdrawal window enabled.", 23, color=MUTED)
    card((52, 207, 1228, 313))
    text(82, 228, "The bank prepares the offer", 26, "bold")
    text(82, 269, "Interest of ₹1,756.23", 23)
    draw.line((562, 258, 623, 258), fill=GAIN, width=3)
    draw.polygon([(617, 251), (629, 258), (617, 265)], fill=GAIN)
    text(657, 228, "The voice reads the terms", 26, "bold")
    text(657, 269, "“1,756 rupees and 23 paise”", 23)

    draw.line([(640, 313), (640, 338)], fill=MUTED, width=3)
    draw.line([(338, 338), (943, 338)], fill=MUTED, width=3)
    down(338, 338, 364)
    down(943, 338, 364)
    card((52, 365, 623, 489), "#F3F7F3")
    card((657, 365, 1228, 489), "#F3F7F3")
    text(78, 385, "Do the spoken numbers match?", 26, "bold")
    text(78, 429, "A local recognizer checks the outgoing audio", 21)
    text(78, 458, "against the amounts in the bank offer.", 21)
    text(683, 385, "Did playback finish?", 26, "bold")
    text(683, 429, "The browser acknowledges the end of this", 21)
    text(683, 458, "offer at the receiver.", 21)

    draw.line([(338, 490), (338, 515), (943, 515), (943, 490)], fill=MUTED, width=3)
    down(640, 515, 541)
    card((52, 542, 1228, 654))
    text(82, 564, "The caller confirms this offer", 26, "bold")
    text(82, 606, "The voice pipeline waits 1.3 seconds for a retraction after a fresh affirmative.", 22)
    down(640, 654, 696)
    card((52, 697, 1228, 780), "#DDECE6")
    text(82, 721, "The bank commits the change and returns a receipt.", 27, "bold", GAIN)
    text(54, 806, "A detected amount mismatch, interrupted offer or timely cancellation stops this proposal.", 19, color=MUTED)
    image.save(directory / "confirmation-path.png", optimize=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, default=ROOT / "docs/figures", help="Destination for the figures and GIF")
    parser.add_argument("--portable-fonts", action="store_true", help="Use Matplotlib's bundled DejaVu family on every host")
    args = parser.parse_args()
    report = json.loads(REPORT.read_bytes())
    fonts = resolve_fonts(args.portable_fonts)
    args.out.mkdir(parents=True, exist_ok=True)
    headline(report, fonts, args.out)
    intervals(report, fonts, args.out)
    confirmation_path(fonts, args.out)
    print(f"Rendered the ranking still, animation, intervals and confirmation diagram with {Path(fonts['display']).name}.")


if __name__ == "__main__":
    main()
