"""Score SemIf's answer slots with FreeToken. Runs under the FreeToken venv.

    python ft_scorer.py MODEL.gguf JOB.json [--config JSON] [ft serve flags...]

pipeline.py writes JOB.json and runs this by path: the FreeToken venv has its
own torch, which the detector venv's (faster-whisper, SemIf, llama.cpp) can't
share. All the prompt building stays over there; this only takes token ids:

    [{"prefix": [ids], "suffixes": [[ids], ...], "slots": [[ids], ...]}, ...]

one entry per transcript block, every suffix asked behind that block's prefix.
Prints a JSON line per block on stdout, as it finishes:

    {"logits": [[logit per slot], ...]}

The engine is freetoken_scoring.Scorer, from our FreeToken fork's
contrib/scoring (`install.sh ai`).
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("model")
    parser.add_argument("job", type=Path)
    parser.add_argument("--config", type=json.loads, default={},
                        help="SchedulerConfig fields ft serve has no flag for")
    args, serve_args = parser.parse_known_args()

    # FreeToken logs to stdout. Keep the real stdout for results and send
    # everything else written to fd 1, by Python or by C, to stderr.
    results = os.fdopen(os.dup(1), "w")
    os.dup2(2, 1)
    sys.stdout = sys.stderr

    from freetoken_scoring import Scorer

    job = json.loads(args.job.read_text())
    scorer = Scorer(args.model, *serve_args, **args.config)
    for block in job:
        scores = scorer.score_shared(block["prefix"], block["suffixes"], block["slots"])
        results.write(json.dumps({"logits": [s.logits for s in scores]}) + "\n")
        results.flush()


if __name__ == "__main__":
    main()
