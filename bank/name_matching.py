"""Fallback proof matching, with the original rule retained for evidence replay."""

from difflib import SequenceMatcher
import re
import unicodedata


LEGACY_THRESHOLD = 0.86
WHOLE_THRESHOLD = 0.66
MARGIN = 0.12
COMPONENT_THRESHOLD = 0.60
COVERAGE = 0.60
OMISSION_EDITS = 2
ANCHOR_EDITS = 2


def components(name):
    normalized = unicodedata.normalize("NFKC", name).casefold()
    letters = (char if char.isalpha() or char.isdigit() or unicodedata.category(char).startswith("M") else " "
               for char in normalized)
    return "".join(letters).split()


def score(spoken, enrolled):
    return min(SequenceMatcher(None, spoken, enrolled, autojunk=False).ratio(),
               SequenceMatcher(None, enrolled, spoken, autojunk=False).ratio())


def proper_subset(spoken, enrolled_components):
    """Whether the input consists of some enrolled components in order."""
    positions = {(0, False)}
    for part in enrolled_components:
        skipped = {(index, True) for index, _ in positions}
        matched = {(index + len(part), earlier_skip) for index, earlier_skip in positions if spoken.startswith(part, index)}
        positions = skipped | matched
    return (len(spoken), True) in positions


def legacy_match(spoken, enrolled):
    parts = components(enrolled)
    full = "".join(parts)
    if not spoken or not full:
        return False
    return spoken == full or (not proper_subset(spoken, parts) and score(spoken, full) >= LEGACY_THRESHOLD)


def _bounded_edit_distance(left, right, limit):
    if abs(len(left) - len(right)) > limit:
        return limit + 1
    previous = list(range(len(right) + 1))
    for i, char in enumerate(left, 1):
        row = [i]
        for j, other in enumerate(right, 1):
            row.append(min(row[-1] + 1, previous[j] + 1, previous[j - 1] + (char != other)))
        if min(row) > limit:
            return limit + 1
        previous = row
    return previous[-1]


def _anchored_lengths(spoken, part):
    if spoken.startswith(part):
        return (len(part),)
    candidates = [(_bounded_edit_distance(spoken[:length], part, ANCHOR_EDITS), length)
                  for length in range(max(1, len(part) - ANCHOR_EDITS), min(len(spoken), len(part) + ANCHOR_EDITS) + 1)]
    best = min((distance for distance, _ in candidates), default=ANCHOR_EDITS + 1)
    return tuple(length for distance, length in candidates if distance == best <= ANCHOR_EDITS)


def _consonant_key(part):
    if re.fullmatch(r"[a-z]+", part) is None:
        return ""
    part = re.sub(r"c(?=[aou])", "k", part)
    part = re.sub(r"([kgtdpb])h", r"\1", part)
    part = re.sub(r"[aeiou]", "", part)
    return re.sub(r"(.)\1+", r"\1", part)


def _compatible_part(heard, enrolled):
    key = _consonant_key(enrolled)
    folded_heard = re.sub(r"(?<=[aeiou])h(?=[aeiou])", "", heard)
    folded_enrolled = re.sub(r"(?<=[aeiou])h(?=[aeiou])", "", enrolled)
    return (score(heard, enrolled) >= COMPONENT_THRESHOLD
            or score(folded_heard, folded_enrolled) >= COMPONENT_THRESHOLD
            or (len(key) >= 2 and _consonant_key(heard) == key))


def _anchored_part_lengths(spoken, part, limit=1):
    if spoken.startswith(part):
        return (len(part),)
    candidates = [(_bounded_edit_distance(spoken[:length], part, limit), length)
                  for length in range(max(1, len(part) - limit), min(len(spoken), len(part) + limit) + 1)]
    best = min((distance for distance, _ in candidates), default=limit + 1)
    return tuple(length for distance, length in candidates if distance == best <= limit)


def _anchored_chain_lengths(spoken, chain, limit=1):
    positions = {0}
    for part in chain:
        next_positions = set()
        for pos in positions:
            for length in _anchored_part_lengths(spoken[pos:], part, limit):
                next_positions.add(pos + length)
        positions = next_positions
        if not positions:
            break
    return tuple(sorted(positions))


def _compatible_interior(spoken, parts):
    if len(parts) < 3:
        return True
    starts = _anchored_lengths(spoken, parts[0])
    ends = _anchored_lengths(spoken[::-1], parts[-1][::-1])
    between = [spoken[start:len(spoken) - end] for start in starts for end in ends if start + end < len(spoken)]
    if not between:
        return True
    enrolled = "".join(parts[1:-1])
    return any(_compatible_part(part, enrolled) for part in between)


def _compatible_outer(spoken, parts):
    """Reject fabricated leading/trailing tokens when the remaining parts anchor cleanly."""
    if len(parts) < 3:
        return True
    tail_ends = _anchored_chain_lengths(spoken[::-1], [p[::-1] for p in reversed(parts[1:])], limit=1)
    leads = [spoken[:len(spoken) - end] for end in tail_ends if end < len(spoken)]
    if leads and not any(_compatible_part(lead, parts[0]) for lead in leads):
        return False
    head_starts = _anchored_chain_lengths(spoken, parts[:-1], limit=1)
    trails = [spoken[start:] for start in head_starts if start < len(spoken)]
    if trails and not any(_compatible_part(trail, parts[-1]) for trail in trails):
        return False
    return True


def _tight_spans(spoken, part):
    spans = []
    for start in range(len(spoken) - 1):
        for end in range(start + 2, min(len(spoken), start + 2 * len(part)) + 1):
            sc = score(part, spoken[start:end])
            if sc < COMPONENT_THRESHOLD:
                continue
            if end - start > 2 and (score(part, spoken[start + 1:end]) > sc or score(part, spoken[start:end - 1]) > sc):
                continue
            spans.append((start, end))
    return spans


def _allowed_coverage(spoken, parts):
    if proper_subset(spoken, parts) and not any(
            spoken in ("".join(parts[:i]), "".join(parts[-i:])) for i in range(2, len(parts))):
        return False
    if any(_bounded_edit_distance(spoken, "".join(parts[:left] + parts[right:]), OMISSION_EDITS) <= OMISSION_EDITS
           for left in range(1, len(parts) - 1) for right in range(left + 1, len(parts))):
        return False
    if not _compatible_interior(spoken, parts) or not _compatible_outer(spoken, parts):
        return False

    needed = COVERAGE * sum(map(len, parts))
    # Each state extends a contiguous run of enrolled parts with disjoint tight spans
    # of the heard string, while requiring any unconsumed outer tokens to match the
    # corresponding outer enrolled component.
    states = {}
    for index, part in enumerate(parts):
        matching_spans = _tight_spans(spoken, part)
        next_states = {}
        for start, end in matching_spans:
            key = (end, 1, index, start)
            next_states[key] = max(next_states.get(key, 0), len(part))
        for (position, matched, first_index, first_pos), covered in states.items():
            for start, end in matching_spans:
                if start >= position:
                    count, letters = matched + 1, covered + len(part)
                    if count >= 2 and letters >= needed:
                        lead = spoken[:first_pos]
                        trail = spoken[end:]
                        lead_ok = (not lead) if first_index > 0 else (len(lead) <= 2)
                        trail_ok = (not trail) if index < len(parts) - 1 else (len(trail) <= 2)
                        if lead and first_index > 0:
                            lead_ok = _compatible_part(lead, "".join(parts[:first_index]))
                        if trail and index < len(parts) - 1:
                            trail_ok = _compatible_part(trail, "".join(parts[index + 1:]))
                        if lead_ok and trail_ok:
                            return True
                    key = (end, count, first_index, first_pos)
                    next_states[key] = max(next_states.get(key, 0), letters)
        states = next_states
    return False


def matching_names(spoken, directory):
    """Return qualified names independently of the DOB and mobile factors."""
    if not spoken:
        return ()
    entries = [(key, components(name)) for key, name in directory.items()]
    exact = tuple(key for key, parts in entries if "".join(parts) == spoken)
    if exact:
        return exact
    ranked = sorted(((score(spoken, "".join(parts)), key, parts) for key, parts in entries), reverse=True)
    if not ranked:
        return ()
    similarity, key, parts = ranked[0]
    runner_up = ranked[1][0] if len(ranked) > 1 else 0.0
    if similarity >= WHOLE_THRESHOLD and similarity - runner_up >= MARGIN and _allowed_coverage(spoken, parts):
        return (key,)
    return ()
