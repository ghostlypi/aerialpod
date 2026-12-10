"""Transcript → SemIf decisions → ad spans. Pure, stdlib-only logic.

Imported by both sides of the process boundary: by the daemon (via the app's
package) and by pipeline.py (by path, under the detector venv), which is why it
must not import anything from aerialpod or beyond the standard library.

Granularity is a trade. SemIf scores whatever text it is handed, and a short
line ("…and we'll be right back") is ambiguous on its own, so the model is
always shown a whole block of the transcript and asked about one numbered line
within it. Lines are a few Whisper segments long: short enough that an ad's
edges land within seconds of where they really are, long enough to say
something.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass

# Detector models, by the key stored in app_state["ads_model"].
#
# Measured on 19 hand-labelled ad breaks across 8 episodes (ads/evaluate.py):
#
#                    recall   show cut   false spans   breaks missed
#   4B alone           90%      134 s          0            3
#   9B alone           96%      149 s          3            1
#   9B + 27B           98%       64 s          0            0
#
# The 4B and 9B scan Qwen3.5 in 8- and 4-bit on the GPU. The 27B runs as a
# 4-bit GGUF through SemIf's llama.cpp backend with a third of its layers on
# the GPU: 1.3 s a line on an RTX 5070 Laptop, against 44 s on the CPU alone.
# The cascade takes ~10 minutes for a two-hour episode, transcription aside.
# qwen3.5-4b-cpu is for machines without a CUDA GPU, which pipeline.py falls
# back to on its own.
#
# MiniCPM5-2B was tried and dropped: fast, but on a two-hour tech podcast it
# scored most lines of conversation above 0.6 and could not be thresholded.
MODELS: dict[str, dict] = {
    # The default, for a machine that can leave it running overnight: the 9B
    # scans every line, then the 27B — SemIf's best-scoring model, 0.96 on its
    # authored decisions against the 4B's 0.81 — re-checks only the stretches
    # the scan flagged, in short lines, which is what puts the edges right.
    "cascade-9b-27b": {
        "label": "Qwen3.5 9B scan + Qwen3.8 27B check (slow, most accurate)",
        "backend": "cascade",
        "scan": "qwen3.5-9b-gpu",
        "check": "qwen3.8-27b",
    },
    # Experimental: the same scan, checked by Qwen4-35B-A3B instead of the
    # 27B. Kept beside the 27B cascade, not in place of it, so going back is
    # one pick in Settings.
    "cascade-9b-qwen4": {
        "label": "Qwen3.5 9B scan + Qwen4 35B-A3B check (experimental)",
        "backend": "cascade",
        "scan": "qwen3.5-9b-gpu",
        "check": "qwen4-35b-a3b",
    },
    "qwen3.5-9b-gpu": {
        "label": "Qwen3.5 9B, 4-bit on the GPU",
        "backend": "torch",
        "quantize": "nf4",
        "source": "Qwen/Qwen3.5-9B",
        "revision": "c202236235762e1c871ad0ccb60c8ee5ba337b9a",
    },
    "qwen3.8-27b": {
        "label": "Qwen3.8 27B, 4-bit, part on the GPU (slow)",
        "backend": "llamacpp",
        "source": "Qwen/Qwen3.8-27B",
        "revision": "1d4bf0f2ff6012fd82039f2fa52739d0dd7c60c0",
        "gguf_repo": "unsloth/Qwen3.8-27B-GGUF",
        "gguf_revision": "4ca720788d1e01f1bff70c033e0d0028fd02e502",
        "gguf_file": "Qwen3.8-27B-UD-Q4_K_M.gguf",
        # Of 64 layers (~0.25 GB each): what an 8 GB card holds once the scan
        # has let go of it. Ignored by a CPU-only llama.cpp build.
        "gpu_layers": 24,
    },
    # A mixture of experts: 35B weights, ~3B of them used per token. Its GGUF
    # architecture (qwen4exp) needs a llama.cpp newer than any llama-cpp-python
    # release (install.sh builds one from git). The root tokenizer needs remote
    # code, which SemIf refuses; the repo's tokenizer-compat copy is the same
    # vocabulary as a plain tokenizers backend.
    "qwen4-35b-a3b": {
        "label": "Qwen4 35B-A3B, 4-bit, part on the GPU (experimental)",
        "backend": "llamacpp",
        "source": "Qwen/Qwen4-35B-A3B",
        "revision": "c93e56b88723044caa5fb44d752795e41f7a0cc8",
        "tokenizer_subfolder": "tokenizer-compat",
        "gguf_repo": "unsloth/Qwen4-35B-A3B-GGUF",
        "gguf_revision": "3260a77d6f04ad2a5b227b1915b6a1d148140fad",
        # Split in two; llama.cpp finds the second beside the first.
        "gguf_file": "UD-Q4_K_M/Qwen4-35B-A3B-UD-Q4_K_M-00001-of-00002.gguf",
        "gguf_extra": ["UD-Q4_K_M/Qwen4-35B-A3B-UD-Q4_K_M-00002-of-00002.gguf"],
        "gpu_layers": 40,
        "cpu_experts": True,
    },
    "qwen3.5-4b-gpu": {
        "label": "Qwen3.5 4B, 8-bit on the GPU",
        "backend": "torch",
        "quantize": "int8",
        "source": "Qwen/Qwen3.5-4B",
        "revision": "851bf6e806efd8d0a36b00ddf55e13ccb7b8cd0a",
    },
    "qwen3.5-4b-cpu": {
        "label": "Qwen3.5 4B, 4-bit on the CPU (slow)",
        "backend": "llamacpp",
        "source": "Qwen/Qwen3.5-4B",
        "revision": "851bf6e806efd8d0a36b00ddf55e13ccb7b8cd0a",
        "gguf_repo": "bartowski/Qwen_Qwen3.5-4B-GGUF",
        "gguf_revision": "4168f45a16a1290d65a4ec0fa312ae917a4c15d6",
        "gguf_file": "Qwen_Qwen3.5-4B-Q4_K_M.gguf",
    },
}
DEFAULT_MODEL = "cascade-9b-27b"
CPU_MODEL = "qwen3.5-4b-cpu"

# Bumped whenever a change here would change what is found — the prompt, the
# thresholds, the line shaping — or what a result records. Results are stamped
# "<model>@<version>", and a device re-analyses its own older ones
# (ads.detector). 4: records the analysed file's size and hash, so the file
# can be handed to peers (lan/files.py). 5: the 9B + 27B cascade, with word
# timing at ad edges. 6: speech Whisper skipped — an ad in another language —
# is transcribed on its own pass (untranscribed()).
# 7: check regions also start at sponsor wording, and grow while the checker
# still hears an ad at their edge (SPONSOR_CUE, check_regions()), and spans
# reach into untranscribed audio at their edges (_reach_into_gaps()).
VERSION = 7


def model_tag(key: str) -> str:
    return f"{key}@{VERSION}"

LINE_MIN_MS = 6_000      # merge Whisper segments until a line is this long…
LINE_MAX_MS = 15_000     # …unless that would make it longer than this
BLOCK_CHARS = 6_000      # transcript text per SemIf state (~1.5k tokens, ~4 min)
CONTEXT_LINES = 2        # unscored lines shown either side of a block

# Swept on the labelled set with the cascade (ads/evaluate.py --sweep): this
# pair keeps every break and every second of recall it can without false
# spans. Lower bars catch a little more of the TV-promo spots that are all
# trailer soundbite, and start skipping conversation to do it.
ENTER_P = 0.80           # P(ad) that opens a span
STAY_P = 0.40            # P(ad) that keeps one open
MERGE_GAP_MS = 5_000     # spans closer than this are one ad break
MIN_SPAN_MS = 8_000      # anything shorter is not worth a seek
GAP_BRIDGE_MS = 45_000   # a span reaches this far into untranscribed audio beside it
SEGMENTER = "viterbi"    # or "hysteresis" (ENTER_P / STAY_P): how lines become spans
# viterbi: the price of opening or of closing a span, in log-odds. Swept 2–8
# over Qwen4 check output (13 + 4 labelled episodes): 3 caught 82% and 72% of
# paid-ad speech where hysteresis caught 77% and 62%, at the same show cut and
# with no false spans. 8 needs 16 log-odds of evidence, which a 15 s produced
# spot does not have.
SWITCH_COST = 3.0

# Worded against the false positives that matter most. A tech or movie show
# talking *about* products reads a lot like an ad, and an earlier wording that
# asked about "a promotion for another product" skipped minutes of real review.
# The line is quoted, not just numbered: a 4B model is unreliable at looking a
# line up by number in a long block, and judged the block instead — so the
# conversation either side of an ad went with it.
QUESTION = (
    'Is line [{n}], "{text}", part of an advertisement that interrupts the show, '
    "rather than the show itself?"
)
OPTIONS = [
    {"id": "ad", "description": (
        "An advertisement: a sponsor message read by a host or an announcer, an "
        "inserted commercial, or a promo for a different podcast."
    )},
    {"id": "content", "description": (
        "The show itself: its conversation, including discussion or reviews of "
        "products and companies, and its own intro, outro and credits."
    )},
]


# Whisper transcribes in 30-second windows and settles on one language per
# window. A Spanish ad that starts in the same window as the host's English
# "bye" is skipped outright: the decoder writes "Bye." and jumps its timestamp
# past the rest. Heard on its own, the same stretch transcribes cleanly. So any
# hole this long between segments gets a second, solo pass (pipeline.py).
GAP_MIN_S = 4.0


def untranscribed(segments: list[tuple], duration_s: float,
                  min_s: float = GAP_MIN_S) -> list[tuple[float, float]]:
    """(start_s, end_s) of each stretch, at least `min_s` long, that no
    transcribed word covers: between segments, before the first and after
    the last — and inside a segment whose words leave a stretch out.

    Words, where a segment has them, because Whisper's segment bounds can
    stretch over speech it never wrote down: a 15-second segment of a dozen
    words, the rest of an ad read gone. Bounds alone hid 7 of the 27 minutes
    of such holes in a 50-hour backlog.
    """
    spans_: list[tuple[float, float]] = []
    for start_s, end_s, _text, *rest in segments:
        words = rest[0] if rest else None
        if words:
            spans_ += [(w[0], w[1]) for w in words]
        else:
            spans_.append((start_s, end_s))
    gaps, covered = [], 0.0
    for start_s, end_s in sorted(spans_):
        if start_s - covered >= min_s:
            gaps.append((covered, start_s))
        covered = max(covered, end_s)
    if duration_s - covered >= min_s:
        gaps.append((covered, duration_s))
    return gaps


@dataclass
class Line:
    start_ms: int
    end_ms: int
    text: str


def lines_from_segments(segments: list[tuple],
                        min_ms: int = LINE_MIN_MS, max_ms: int = LINE_MAX_MS) -> list[Line]:
    """Group Whisper (start_s, end_s, text[, words]) segments into scoring lines."""
    lines: list[Line] = []
    current: Line | None = None
    for start_s, end_s, text, *_words in segments:
        start, end, text = int(start_s * 1000), int(end_s * 1000), text.strip()
        if not text:
            continue
        if current is not None and (
            current.end_ms - current.start_ms >= min_ms
            or end - current.start_ms > max_ms
        ):
            lines.append(current)
            current = None
        if current is None:
            current = Line(start, end, text)
        else:
            current.end_ms = end
            current.text = f"{current.text} {text}"
    if current is not None:
        lines.append(current)
    return lines


# ---------------------------------------------------------------- the cascade

REGION_P = 0.30          # a scan line this likely to be an ad gets a second look…
REGION_PAD_MS = 45_000   # …along with this much either side, where its edges might be
FINE_MIN_MS = 3_000      # second-look lines: a sentence or two, not a paragraph
FINE_MAX_MS = 8_000


# Sponsor wording, generic to any show. Only ever a reason to look closer —
# the checker still decides. The scan is weakest exactly where hosts read
# sponsors in the show's own voice: it gave 0.00–0.05 to "thanks again to
# Fastmail for supporting the show… join.fastmail.com slash will", so the
# checker never saw most of such reads. Seeding on these phrases put 99.9% of
# host-read ad time in front of the checker, against 90.9%, for 27% more
# checker lines (1.5% of lines match).
SPONSOR_CUE = re.compile(
    r"\bsponsor(ed|s|ing)?\b|\bbrought to you by\b"
    r"|\bsupport(ing|s)? (for )?(the|this|our) (show|podcast|episode)\b"
    r"|\b(presenting|founding) partner\b|\bpromo code\b|\b(offer|use) code\b|\bfree trial\b"
    r"|\b[a-z0-9]+ ?(\.|dot) ?(com|ai|io|co|net|org|app) ?(/|slash) ?[a-z0-9]+\b",
    re.IGNORECASE)


def candidate_regions(lines: list[Line], probs: list[float]) -> list[tuple[int, int]]:
    """Stretches worth re-checking: every line the scan gave even a modest
    P(ad), or that uses sponsor wording, padded and merged. The bar is low on
    purpose — this decides where to look, not what to skip."""
    regions: list[list[int]] = []
    for line, p in zip(lines, probs):
        if p < REGION_P and not SPONSOR_CUE.search(line.text):
            continue
        start, end = max(0, line.start_ms - REGION_PAD_MS), line.end_ms + REGION_PAD_MS
        if regions and start <= regions[-1][1]:
            regions[-1][1] = max(regions[-1][1], end)
        else:
            regions.append([start, end])
    return [(a, b) for a, b in regions]


def keeps_going(probs: list[float]) -> tuple[bool, bool]:
    """Whether the checker still hears an ad at a region's start and at its
    end: either of the two lines at that edge is at STAY_P or above. A 130 s
    host read seeded by one line only gets that line's ±REGION_PAD_MS, and the
    checker said 0.96–1.00 right up to the edge of the region it was given."""
    def edge(ps: list[float]) -> bool:
        return any(p >= STAY_P for p in ps)
    return edge(probs[:2]), edge(probs[-2:])


MAX_GROW = 4             # how many REGION_PAD_MS steps a region may grow, each side


def check_regions(segments: list[tuple], regions: list[tuple[int, int]],
                  score) -> tuple[list[tuple[int, int]], list[Line], list[float]]:
    """Re-check each region in short lines with `score` (lines -> P(ad) each),
    growing it while the checker still hears an ad at its edge (keeps_going).
    Returns the regions as grown, and every checked line with its P(ad).

    A side grows by REGION_PAD_MS at a time, at most MAX_GROW times, never
    past the episode or into a neighbouring region. Only the new lines are
    checked, behind the two edge lines they continue from, which go along as
    context and are scored again (two lines' cost).

    A step with no transcript in it does not stop the growth: an untranscribed
    stretch next to an ad is seldom silence. It is a produced spot over music,
    a sting, or speech Whisper skipped, and the ad often carries on after it.
    """
    if not segments:
        return [], [], []
    episode_end = int(max(seg[1] for seg in segments) * 1000)
    grown: list[tuple[int, int]] = []
    fine: list[Line] = []
    fine_probs: list[float] = []
    for i, (start, end) in enumerate(regions):
        lines = refine_lines(segments, (start, end))
        if not lines:
            grown.append((start, end))
            continue
        probs = score(lines)
        floor = grown[-1][1] if grown else 0
        ceiling = regions[i + 1][0] if i + 1 < len(regions) else episode_end
        for _ in range(MAX_GROW):
            left, right = keeps_going(probs)
            moved = False
            if right and end < ceiling:
                new_end = min(end + REGION_PAD_MS, ceiling)
                more = refine_lines(segments, (end, new_end))
                end, moved = new_end, True
                if more:
                    context = lines[-2:]
                    probs += score(context + more)[len(context):]
                    lines += more
            if left and start > floor:
                new_start = max(start - REGION_PAD_MS, floor)
                more = refine_lines(segments, (new_start, start))
                start, moved = new_start, True
                if more:
                    context = lines[:2]
                    probs = score(more + context)[:len(more)] + probs
                    lines = more + lines
            if not moved:
                break
        grown.append((start, end))
        fine += lines
        fine_probs += probs
    return grown, fine, fine_probs


def refine_lines(segments: list[tuple[float, float, str]],
                 region: tuple[int, int]) -> list[Line]:
    """The region's transcript as short lines, so an ad's edge falls between
    two of them rather than inside one that is half ad, half show."""
    inside = [piece for seg in segments
              if region[0] <= (seg[0] + seg[1]) * 500 < region[1]
              for piece in _split_long(seg)]
    return lines_from_segments(inside, FINE_MIN_MS, FINE_MAX_MS)


def _split_long(segment: tuple) -> list[tuple]:
    """A long Whisper segment as runs of its words, when it has word times.

    Whisper will happily make one 15-second segment of "…we'll be right back,
    bye. Support for the show comes from…", or lump an outro, a music bed and
    the start of an ad together. Scored whole, the ad's edge can only land at
    one end of it; split by word, it lands within a second of the real one.
    """
    start, end, text, *rest = segment
    words = rest[0] if rest else None
    if not words or (end - start) * 1000 <= FINE_MAX_MS:
        return [(start, end, text)]
    return [(ln.start_ms / 1000, ln.end_ms / 1000, ln.text)
            for ln in lines_from_segments(words, FINE_MIN_MS, FINE_MAX_MS)]


def combine(coarse: list[Line], coarse_probs: list[float],
            fine: list[Line], fine_probs: list[float],
            regions: list[tuple[int, int]]) -> tuple[list[Line], list[float]]:
    """The check's lines inside the regions, the scan's outside them."""
    def inside(line: Line) -> bool:
        mid = (line.start_ms + line.end_ms) // 2
        return any(a <= mid < b for a, b in regions)

    merged = [(ln, p) for ln, p in zip(coarse, coarse_probs) if not inside(ln)]
    merged += list(zip(fine, fine_probs))
    merged.sort(key=lambda pair: pair[0].start_ms)
    return [ln for ln, _ in merged], [p for _, p in merged]


def blocks(lines: list[Line]) -> list[tuple[int, int, int, int]]:
    """Split lines into blocks: (ctx_start, core_start, core_end, ctx_end) indices.

    Every line is in exactly one block's core, the part that gets scored. The
    context either side is there so the first line of a block is not judged
    without knowing what led into it.
    """
    out = []
    i = 0
    while i < len(lines):
        j, chars = i, 0
        while j < len(lines) and (j == i or chars + len(lines[j].text) <= BLOCK_CHARS):
            chars += len(lines[j].text)
            j += 1
        out.append((max(0, i - CONTEXT_LINES), i, j, min(len(lines), j + CONTEXT_LINES)))
        i = j
    return out


def _clock(ms: int) -> str:
    s = ms // 1000
    return f"{s // 3600}:{s % 3600 // 60:02d}:{s % 60:02d}"


def decisions(lines: list[Line], block: tuple[int, int, int, int],
              podcast: str, episode: str) -> list[dict]:
    """The SemIf rows for one block. They share one exact state, which is what
    lets shared mode prefill it once and branch every question off it."""
    ctx_start, core_start, core_end, ctx_end = block
    transcript = "\n".join(
        f"[{n}] ({_clock(lines[n].start_ms)}) {lines[n].text}"
        for n in range(ctx_start, ctx_end)
    )
    state = f"Podcast: {podcast}\nEpisode: {episode}\nTranscript:\n{transcript}"
    return [
        {"id": str(n), "state": state,
         "question": QUESTION.format(n=n, text=lines[n].text), "options": OPTIONS}
        for n in range(core_start, core_end)
    ]


def ad_probability(result: dict) -> float:
    """P(ad) out of one SemIf result row."""
    return float(result["probabilities"][result["option_ids"].index("ad")])


def spans_from_probabilities(lines: list[Line], probs: list[float]) -> list[list[float]]:
    """Per-line P(ad) → [[start_ms, end_ms, confidence], ...].

    Which lines are ad is decided by _viterbi() or by hysteresis (SEGMENTER).
    Either way the middle of an ad read ("…use code PODCAST at checkout") may
    be less certain than its first sentence and must not split the span.
    Confidence is the mean P(ad) of the lines inside, which is what the
    players' skip threshold reads.
    """
    assert len(lines) == len(probs)
    raw = _viterbi(lines, probs) if SEGMENTER == "viterbi" else _hysteresis(lines, probs)

    merged: list[list] = []
    for span in raw:
        if merged and span[0] - merged[-1][1] < MERGE_GAP_MS:
            last = merged[-1]
            last[1] = span[1]
            last[2] += span[2]
            last[3] += span[3]
        else:
            merged.append(list(span))

    _reach_into_gaps(lines, merged)
    return [
        [start, end, round(total / n, 3)]
        for start, end, total, n in merged
        if end - start >= MIN_SPAN_MS
    ]


def _hysteresis(lines: list[Line], probs: list[float]) -> list[list]:
    """A span opens on a line at ENTER_P and stays open while lines hold STAY_P."""
    raw: list[list] = []  # [start, end, sum_p, n]
    open_span = None
    for line, p in zip(lines, probs):
        if open_span is None and p >= ENTER_P:
            open_span = [line.start_ms, line.end_ms, p, 1]
        elif open_span is not None and p >= STAY_P:
            open_span[1] = line.end_ms
            open_span[2] += p
            open_span[3] += 1
        elif open_span is not None:
            raw.append(open_span)
            open_span = None
    if open_span is not None:
        raw.append(open_span)
    return raw


def _viterbi(lines: list[Line], probs: list[float]) -> list[list]:
    """The ad/show labelling of the lines that best fits their P(ad), where
    every switch between the two costs SWITCH_COST.

    Each line argues for "ad" by its log-odds, weighted by its length in
    8-second units, so a long line says more than a short one. A dip in the
    middle of a host read — the hosts telling a sponsor's story in the show's
    own voice — ends the span only if it outweighs closing and reopening it;
    a single confident line inside conversation (a show's own plug "brought to
    you by our subscribers") opens one only if it outweighs the same.
    """
    best_show, best_ad = 0.0, float("-inf")
    back: list[tuple[bool, bool]] = []   # per line: did each state come from "ad"?
    for line, p in zip(lines, probs):
        p = min(max(p, 1e-3), 1 - 1e-3)
        evidence = math.log(p / (1 - p)) * (line.end_ms - line.start_ms) / 8000
        show_from_ad = best_ad - SWITCH_COST > best_show
        ad_from_ad = best_ad >= best_show - SWITCH_COST
        best_show, best_ad = (max(best_show, best_ad - SWITCH_COST),
                              max(best_ad, best_show - SWITCH_COST) + evidence)
        back.append((show_from_ad, ad_from_ad))
    is_ad = best_ad > best_show
    states = []
    for show_from_ad, ad_from_ad in reversed(back):
        states.append(is_ad)
        is_ad = ad_from_ad if is_ad else show_from_ad
    states.reverse()

    raw: list[list] = []  # [start, end, sum_p, n]
    for i, (line, p, ad) in enumerate(zip(lines, probs, states)):
        if not ad:
            continue
        if raw and i > 0 and states[i - 1]:
            raw[-1][1] = line.end_ms
            raw[-1][2] += p
            raw[-1][3] += 1
        else:
            raw.append([line.start_ms, line.end_ms, p, 1])
    return raw


def _reach_into_gaps(lines: list[Line], spans: list[list]) -> None:
    """Stretch each span over untranscribed audio at its edges, up to
    GAP_BRIDGE_MS, never over a transcribed line.

    A gap between two ad lines is already inside their span. One at a span's
    edge is not: "…here it is", 28 s with no transcript, then the spot. What
    Whisper leaves untranscribed beside an ad is seldom the show — speech it
    skips gets its own pass (untranscribed()) — but a produced spot over music,
    a sting or a jingle, so it goes with the ad. Before the first line the gap
    reaches back to the start of the episode; after the last line nothing is
    known of the audio, so a span's end stays put there.
    """
    if not GAP_BRIDGE_MS:
        return
    for span in spans:
        before = max((ln.end_ms for ln in lines if ln.end_ms <= span[0]), default=0)
        span[0] = max(before, span[0] - GAP_BRIDGE_MS)
        after = min((ln.start_ms for ln in lines if ln.start_ms >= span[1]), default=None)
        if after is not None:
            span[1] = min(after, span[1] + GAP_BRIDGE_MS)
