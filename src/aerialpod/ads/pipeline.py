"""Find the ads in one audio file. Runs under the detector venv, not the app's.

    python pipeline.py --audio EP.mp3 --podcast "Show" --episode "Title" \
        [--model qwen4-35b-a3b-freetoken] [--transcript CACHE.json]

Prints one JSON object on stdout:
    {"duration_ms": int, "spans": [[start_ms, end_ms, confidence], ...],
     "anchors": [{"pre": [...], "post": [...]}, ...],
     "audio": {"bytes": int, "sha256": str}, "model": str}
(anchors.py explains the anchors: they carry the spans to other copies.)
and "PROGRESS <0..1> <phase>" lines on stderr for whoever is watching.

Two models, run one after the other so they never share the GPU: Whisper for a
timed transcript, then SemIf for one ad/content decision per transcript line,
asked of Qwen4 35B-A3B through FreeToken (ft_scorer.py, in a venv of its own)
or, failing that, through llama.cpp.
The transcript is cached when --transcript is given, because it is the slow,
model-independent half and a re-run with another detector model can reuse it.

Imports nothing from aerialpod: this venv has torch and SemIf but not PySide6.
spans.py, next to this file, is stdlib-only for exactly that reason.
"""

from __future__ import annotations

import argparse
import ctypes
import gc
import hashlib
import json
import os
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import anchors
import spans

WHISPER_MODEL = "large-v3-turbo"
_quiet_llama = None  # see load_detector()
MAX_TOKENS = 4096


_last_progress = -1.0


def progress(fraction: float, phase: str) -> None:
    global _last_progress
    if fraction - _last_progress < 0.01 and fraction < 1:
        return
    _last_progress = fraction
    print(f"PROGRESS {fraction:.3f} {phase}", file=sys.stderr, flush=True)


def _ensure_cuda_libs() -> None:
    """faster-whisper's CTranslate2 dlopens cuBLAS and cuDNN by soname, and
    finds them only on LD_LIBRARY_PATH. The pip wheels torch already pulled in
    carry both, so point at those rather than requiring a system CUDA. The
    loader reads the variable once at startup, hence the re-exec."""
    if os.environ.get("AERIALPOD_ADS_LIBS"):
        return
    import site

    dirs = [
        str(lib)
        for base in site.getsitepackages()
        for lib in sorted(Path(base, "nvidia").glob("*/lib"))
    ]
    env = dict(os.environ, AERIALPOD_ADS_LIBS="1")
    env["LD_LIBRARY_PATH"] = os.pathsep.join(
        dirs + [p for p in os.environ.get("LD_LIBRARY_PATH", "").split(os.pathsep) if p]
    )
    os.execve(sys.executable, [sys.executable, *sys.argv], env)


# ---------------------------------------------------------------- transcribe


def transcribe(audio: str, cache: Path | None) -> tuple[list, int]:
    """[(start_s, end_s, text, words)], duration_ms — from the cache when it has them.

    A cache from before word timing was recorded is redone when there is real
    audio to redo it from: the word times are what let an ad's edge land
    inside a long Whisper segment rather than at one of its ends. One from
    before gaps were filled gets just that pass, which takes seconds.
    """
    cached = None
    if cache is not None and cache.exists():
        data = json.loads(cache.read_text())
        segments, duration_ms = [tuple(s) for s in data["segments"]], int(data["duration_ms"])
        has_words = any(len(s) > 3 for s in segments)
        if (has_words and data.get("gaps_filled")) or not _playable(audio):
            return segments, duration_ms
        if has_words:
            cached = segments, duration_ms

    # The GPU is shared with whatever else the user is doing — a game, another
    # CUDA app — so it can run out partway, not only at load. Either way the
    # CPU still gets there, just slower.
    try:
        segments, duration_ms = _whisper(audio, "cuda", "int8_float16", cached)
    except Exception as exc:  # noqa: BLE001 — CTranslate2 raises plain RuntimeErrors
        print(f"whisper on CUDA failed ({exc}); using CPU", file=sys.stderr)
        gc.collect()
        segments, duration_ms = _whisper(audio, "cpu", "int8", cached)

    if cache is not None:
        cache.parent.mkdir(parents=True, exist_ok=True)
        tmp = cache.with_suffix(".part")
        tmp.write_text(json.dumps({"duration_ms": duration_ms, "segments": segments,
                                   "gaps_filled": True}))
        tmp.replace(cache)
    return segments, duration_ms


def _playable(audio: str) -> bool:
    return Path(audio).is_file() and Path(audio).stat().st_size > 0


def _whisper(audio: str, device: str, compute_type: str,
             cached: tuple[list, int] | None = None) -> tuple[list, int]:
    """Transcribe `audio` — or take `cached`, a transcript of it — then fill its gaps."""
    from faster_whisper import WhisperModel, decode_audio

    model = WhisperModel(WHISPER_MODEL, device=device, compute_type=compute_type)
    samples = decode_audio(audio)  # once, for both passes
    if cached is not None:
        segments, duration_ms = cached
    else:
        segments, duration_ms = _transcribe(model, samples)
    segments = _fill_gaps(model, samples, segments)
    del model
    gc.collect()
    return segments, duration_ms


def _segment(seg, offset: float = 0.0) -> tuple:
    """(start_s, end_s, text, words) out of one faster-whisper segment."""
    words = [[round(offset + w.start, 2), round(offset + w.end, 2), w.word]
             for w in seg.words or []]
    return round(offset + seg.start, 2), round(offset + seg.end, 2), seg.text, words


def _transcribe(model, samples) -> tuple[list, int]:
    # VAD drops music beds and silence, which otherwise come back as
    # hallucinated text ("Thank you for watching") that the detector then has
    # to have an opinion about.
    pieces, info = model.transcribe(samples, vad_filter=True, condition_on_previous_text=False,
                                    word_timestamps=True)
    segments = []
    for seg in pieces:  # the transcription runs as this is consumed
        segments.append(_segment(seg))
        progress(0.5 * seg.end / max(info.duration, 1), "transcribing")
    return segments, int(info.duration * 1000)


SAMPLE_RATE = 16_000   # what decode_audio() resamples to
GAP_SPEECH_MIN_S = 1.0  # shorter VAD speech in a gap is the tail of a word either side


def _fill_gaps(model, samples, segments: list) -> list:
    """Transcribe each run of speech VAD hears where Whisper wrote nothing
    (spans.untranscribed), one run at a time, so each picks its own language.
    Silence and music, which VAD hears no speech in, cost one VAD pass."""
    from faster_whisper.vad import VadOptions, get_speech_timestamps

    added = []
    for gap_start, gap_end in spans.untranscribed(segments, len(samples) / SAMPLE_RATE):
        lo = int(gap_start * SAMPLE_RATE)
        speech = get_speech_timestamps(samples[lo:int(gap_end * SAMPLE_RATE)], VadOptions())
        for run in speech:
            if (run["end"] - run["start"]) / SAMPLE_RATE < GAP_SPEECH_MIN_S:
                continue
            offset = (lo + run["start"]) / SAMPLE_RATE
            pieces, info = model.transcribe(
                samples[lo + run["start"]:lo + run["end"]], vad_filter=True,
                condition_on_previous_text=False, word_timestamps=True)
            found = [_segment(seg, offset) for seg in pieces]
            if found:
                print(f"gap at {offset:.0f}s: {len(found)} segment(s) of {info.language}",
                      file=sys.stderr, flush=True)
            added += found
    return sorted(segments + added, key=lambda s: s[0])


# ---------------------------------------------------------------- detect


def load_detector(key: str):
    """(model, tokenizer, metadata, score_shared) for one entry of spans.MODELS."""
    spec = spans.MODELS[key]
    if spec["backend"] == "llamacpp":
        import llama_cpp
        from semif_phase1 import llamacpp_backend

        # llama.cpp logs a line per branch restore — thousands an episode, all
        # of it landing in the daemon's journal. Keep the callback referenced:
        # it is called from C, and a collected one crashes the process.
        global _quiet_llama
        _quiet_llama = llama_cpp.llama_log_callback(lambda _level, _text, _data: None)
        llama_cpp.llama_log_set(_quiet_llama, None)

        gguf = _gguf(spec)
        _offload(llamacpp_backend, llama_cpp, spec.get("gpu_layers", 0),
                 spec.get("cpu_experts", False))
        model, tokenizer, metadata = llamacpp_backend.load_model(
            _tokenizer_source(spec), spec["revision"], gguf, context_tokens=MAX_TOKENS,
        )
        metadata["source"] = spec["source"]
        return model, tokenizer, metadata, llamacpp_backend.score_shared
    raise ValueError(f"{key} is not a llama.cpp model")


def _gguf(spec: dict) -> str:
    """The local path of a spec's GGUF, downloaded at its pinned revision."""
    from huggingface_hub import hf_hub_download

    for extra in spec.get("gguf_extra", ()):  # later shards of a split GGUF
        hf_hub_download(spec["gguf_repo"], extra, revision=spec["gguf_revision"])
    return hf_hub_download(spec["gguf_repo"], spec["gguf_file"], revision=spec["gguf_revision"])


def _tokenizer_source(spec: dict) -> str:
    """The repo id SemIf loads the reference tokenizer from, or — for a model
    whose tokenizer sits in a subfolder — that folder, downloaded at the pinned
    revision. SemIf takes a local folder plus the revision as its label."""
    sub = spec.get("tokenizer_subfolder")
    if not sub:
        return spec["source"]
    from huggingface_hub import snapshot_download

    root = snapshot_download(spec["source"], revision=spec["revision"],
                             allow_patterns=[f"{sub}/*"])
    return str(Path(root) / sub)


def _offload(backend, llama_cpp, layers: int, cpu_experts: bool = False) -> None:
    """Put `layers` of a GGUF model on the GPU, when llama.cpp was built with CUDA.

    SemIf's llama.cpp backend is CPU-only by design (it pins n_gpu_layers to 0).
    A CUDA build does far more than hold those layers, though: it runs every
    multi-token batch on the GPU, streaming the CPU-resident weights over PCIe
    as it goes — and every SemIf decision is a ~100-token batch. For the 27B
    that is the difference between a night and a week.

    `cpu_experts` is for a mixture of experts: every layer goes to the GPU but
    the expert weights, the bulk of the model, stay in RAM (llama.cpp's
    `-ot exps=CPU`). Attention and the shared weights then fit the card.
    """
    # Patched afresh per load, from the original: a process may load more than one.
    original = backend.__dict__.setdefault("_semif_cpu_model_params",
                                           backend._cpu_model_params)
    backend._cpu_model_params = original
    if not layers or not llama_cpp.llama_supports_gpu_offload():
        return
    overrides = _expert_overrides(llama_cpp) if cpu_experts else None

    def with_gpu(library):
        params = original(library)
        params.n_gpu_layers = layers
        if overrides is not None:
            params.tensor_buft_overrides = ctypes.addressof(overrides)
        return params

    backend._cpu_model_params = with_gpu


class _BuftOverride(ctypes.Structure):
    # struct llama_model_tensor_buft_override (llama.h); the bindings declare
    # the field as a bare pointer and offer no way to fill it.
    _fields_ = [("pattern", ctypes.c_char_p), ("buft", ctypes.c_void_p)]


_kept_alive: list = []  # llama.cpp reads the override list after we return


def _expert_overrides(llama_cpp):
    """A NULL-terminated override list sending expert tensors to CPU memory."""
    lib_dir = Path(llama_cpp.__file__).resolve().parent / "lib"
    ggml_cpu = ctypes.CDLL(str(next(lib_dir.glob("libggml-cpu.so*"))))
    ggml_cpu.ggml_backend_cpu_buffer_type.restype = ctypes.c_void_p
    cpu = ggml_cpu.ggml_backend_cpu_buffer_type()
    pattern = ctypes.c_char_p(rb"\.ffn_(up|down|gate|gate_up)_exps")
    table = (_BuftOverride * 2)(_BuftOverride(pattern.value, cpu), _BuftOverride(None, None))
    _kept_alive.extend([ggml_cpu, pattern, table])
    return table


def _usable(key: str) -> str:
    """The GPU model, or the CPU one where there is no CUDA device to run it."""
    if spans.MODELS[key]["backend"] != "freetoken":
        return key
    import torch

    if torch.cuda.is_available():
        return key
    print(f"no CUDA device; using {spans.CPU_MODEL} instead of {key}", file=sys.stderr)
    return spans.CPU_MODEL


def detect(lines: list, podcast: str, episode: str, key: str) -> list[float]:
    return score_lines(load_detector(key), key, lines, podcast, episode)


def freetoken_python() -> Path | None:
    """The FreeToken venv's interpreter, if `install.sh ai` set one up."""
    venv = Path(os.environ.get("AERIALPOD_FREETOKEN_VENV")
                or Path.home() / ".local/opt/aerialpod-freetoken")
    python = venv / "bin/python"
    return python if python.exists() else None


def freetoken(lines: list, podcast: str, episode: str, spec: dict) -> list[float]:
    """P(ad) for every line from one pass of FreeToken (ft_scorer.py), or from
    the same model on llama.cpp where FreeToken is missing or fails: same
    weights, same scores, about five times slower."""
    python = freetoken_python()
    if python is None:
        print(f"no FreeToken venv; using {spec['fallback']} on llama.cpp",
              file=sys.stderr, flush=True)
        return detect(lines, podcast, episode, spec["fallback"])
    try:
        return _freetoken_pass(python, lines, podcast, episode, spec)
    except Exception as exc:  # noqa: BLE001 — out of GPU memory, mostly
        print(f"FreeToken failed ({exc}); using {spec['fallback']} on llama.cpp",
              file=sys.stderr, flush=True)
        return detect(lines, podcast, episode, spec["fallback"])


def _freetoken_pass(python: Path, lines: list, podcast: str, episode: str,
                    spec: dict) -> list[float]:
    import subprocess
    import tempfile

    from semif_phase1.core import softmax
    from semif_phase1.direct import encode_prompt
    from semif_phase1.shared import _state_prefix
    from transformers import AutoTokenizer

    weights = spans.MODELS[spec["weights"]]
    tokenizer = AutoTokenizer.from_pretrained(_tokenizer_source(weights),
                                              revision=weights["revision"])
    gguf = _gguf(weights)

    # The prompts are built here, exactly as llama.cpp's path builds them;
    # FreeToken only sees token ids.
    job, rows_per_block = [], []
    for block in spans.blocks(lines):
        rows = spans.decisions(lines, block, podcast, episode)
        encoded = [encode_prompt(tokenizer, row, MAX_TOKENS) for row in rows]
        prefix = _state_prefix(tokenizer, rows[0]["state"])
        if any(ids[:len(prefix)] != prefix for ids, _, _ in encoded):
            raise ValueError("a block's prompts do not share its prefix")
        job.append({"prefix": prefix,
                    "suffixes": [ids[len(prefix):] for ids, _, _ in encoded],
                    "slots": [slots for _, slots, _ in encoded]})
        rows_per_block.append(rows)

    probs: list[float] = [0.0] * len(lines)
    with tempfile.NamedTemporaryFile("w", suffix=".json") as f:
        json.dump(job, f)
        f.flush()
        command = [str(python), str(Path(__file__).with_name("ft_scorer.py")), gguf, f.name,
                   "--config", json.dumps(spec.get("config", {})), *spec["serve_args"]]
        # Its log goes to our stderr, which the daemon keeps the tail of.
        proc = subprocess.Popen(command, stdout=subprocess.PIPE, text=True,
                                env=dict(os.environ, PYTHONWARNINGS="ignore"))
        assert proc.stdout is not None
        done = 0
        try:
            for line in proc.stdout:
                logits = json.loads(line)["logits"]
                for row, row_logits in zip(rows_per_block[done], logits, strict=True):
                    option_ids = [o["id"] for o in row["options"]]
                    probs[int(row["id"])] = softmax(row_logits)[option_ids.index("ad")]
                done += 1
                progress(0.5 + 0.5 * done / len(job), "detecting")
            proc.wait()
        finally:
            # Whatever went wrong here, the GPU must be free again before
            # the caller falls back to llama.cpp.
            if proc.poll() is None:
                proc.kill()
                proc.wait()
        if proc.returncode != 0 or done != len(job):
            raise RuntimeError(f"ft_scorer exited with {proc.returncode} after "
                               f"{done} of {len(job)} blocks")
    return probs


def score_lines(detector, key: str, lines: list, podcast: str, episode: str,
                span: tuple[float, float] = (0.5, 1.0),
                phase: str = "detecting") -> list[float]:
    """P(ad) for every line, with an already-loaded detector."""
    model, tokenizer, metadata, score_shared = detector
    probs: list[float] = [0.0] * len(lines)
    todo = spans.blocks(lines)
    for i, block in enumerate(todo):
        rows = spans.decisions(lines, block, podcast, episode)
        started = time.monotonic()
        # llama.cpp restores the block's state once per question, one at a
        # time, so a whole block goes in at once.
        results, _timing = score_shared(model, tokenizer, rows, metadata, MAX_TOKENS)
        for result in results:
            probs[int(result["id"])] = spans.ad_probability(result)
        print(f"block {i + 1}/{len(todo)}: {len(rows)} lines, "
              f"{time.monotonic() - started:.1f}s", file=sys.stderr, flush=True)
        progress(span[0] + (span[1] - span[0]) * (i + 1) / len(todo), phase)
    return probs


def _free_gpu() -> None:
    import torch

    gc.collect()
    torch.cuda.empty_cache()


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--audio", required=True)
    parser.add_argument("--podcast", default="")
    parser.add_argument("--episode", default="")
    parser.add_argument("--model", default=spans.DEFAULT_MODEL, choices=sorted(spans.MODELS))
    parser.add_argument("--transcript", type=Path, help="cache file for the transcript")
    parser.add_argument("--dump-lines", action="store_true",
                        help="also print every line with its P(ad), for tuning")
    parser.add_argument("--dump-probs", type=Path,
                        help="write every line's P(ad) as JSON, for ads/evaluate.py")
    args = parser.parse_args()
    _ensure_cuda_libs()

    started = time.monotonic()
    progress(0.0, "transcribing")
    segments, duration_ms = transcribe(args.audio, args.transcript)
    lines = spans.lines_from_segments(segments)
    print(f"transcript: {len(segments)} segments, {len(lines)} lines, "
          f"{time.monotonic() - started:.0f}s", file=sys.stderr, flush=True)

    model = _usable(args.model)
    spec = spans.MODELS[model]
    try:
        if not lines:
            probs = []
        elif spec["backend"] == "freetoken":
            probs = freetoken(lines, args.podcast, args.episode, spec)
        else:
            probs = detect(lines, args.podcast, args.episode, model)
    except Exception as exc:  # torch's OutOfMemoryError at load, among others
        if model == spans.CPU_MODEL or "out of memory" not in str(exc).lower():
            raise
        print(f"{model} does not fit the GPU right now; using {spans.CPU_MODEL}",
              file=sys.stderr)
        _free_gpu()
        model = spans.CPU_MODEL
        lines = spans.lines_from_segments(segments)
        probs = detect(lines, args.podcast, args.episode, model)
    found = spans.spans_from_probabilities(lines, probs)
    if args.dump_probs:
        args.dump_probs.parent.mkdir(parents=True, exist_ok=True)
        args.dump_probs.write_text(json.dumps({
            "model": model,
            "lines": [[ln.start_ms, ln.end_ms, round(p, 4)] for ln, p in zip(lines, probs)],
        }))
    if args.dump_lines:
        for line, p in zip(lines, probs):
            print(f"{p:.2f} {line.start_ms / 1000:7.1f} {line.text[:100]}", file=sys.stderr)
    print(f"done: {len(found)} span(s) in {time.monotonic() - started:.0f}s",
          file=sys.stderr, flush=True)
    marks = anchors.make_anchors(anchors.Audio(args.audio, duration_ms), found, duration_ms)
    print(json.dumps({"duration_ms": duration_ms, "spans": found, "anchors": marks,
                      "audio": file_identity(args.audio),
                      # Stamped with what was asked for, not a fallback that ran
                      # instead: the daemon redoes results whose stamp differs
                      # from its setting, and would redo this one every pass.
                      "model": spans.model_tag(args.model)}))


def file_identity(path: str) -> dict:
    """Size and SHA-256 of the analysed file, which a peer that is handed this
    exact file checks it against (lan/files.py)."""
    digest, size = hashlib.sha256(), 0
    with open(path, "rb") as f:
        for block in iter(lambda: f.read(1 << 20), b""):
            digest.update(block)
            size += len(block)
    return {"bytes": size, "sha256": digest.hexdigest()}


if __name__ == "__main__":
    main()
