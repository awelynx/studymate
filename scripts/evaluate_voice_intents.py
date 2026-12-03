"""Evaluate the local intent classifier on the checked-in English holdout."""

import argparse
import asyncio
import json
from pathlib import Path
from statistics import median, quantiles
from time import perf_counter

from studymate.agent.service_types import ServiceSettings
from studymate.agent.voice_intents import EXAMPLES, IntentClassifier, normalized


async def evaluate(args):
    defaults = ServiceSettings()
    config = ServiceSettings(voice_intent_model_dir=args.model_dir or defaults.voice_intent_model_dir,
                             voice_llm_url=args.ollama_url or defaults.voice_llm_url,
                             voice_llm_model=args.ollama_model or defaults.voice_llm_model)
    classifier = IntentClassifier(config)
    await classifier.prepare()
    if classifier.neighbors is None:
        raise SystemExit("Missing the sentence encoder. See docs/voice.md for installation.")
    truth = json.loads(args.dataset.read_text())
    training = {normalized(text) for examples in EXAMPLES.values() for text in examples}
    seen = set()
    rows = []
    for expected, cases in truth.items():
        for text in cases:
            key = normalized(text)
            if key in training or key in seen:
                raise SystemExit("The test corpus contains a duplicated or training utterance.")
            seen.add(key)
            start = perf_counter()
            actual, method = await classifier.classify(text)
            rows.append(dict(expected=expected, actual=actual, text=text, method=method,
                             ms=round((perf_counter() - start) * 1000, 2)))

    utterance_times = [row["ms"] for row in rows]
    chat = [row for row in rows if row["expected"] == "none"]
    intents = [row for row in rows if row["expected"] != "none"]
    result = {
        "utterances": len(rows), "overall_accuracy": sum(row["expected"] == row["actual"] for row in rows) / len(rows),
        "intent_accuracy": sum(row["expected"] == row["actual"] for row in intents) / len(intents),
        "chat_as_command": sum(row["actual"] != "none" for row in chat) / len(chat),
        "p50_ms": median(utterance_times), "p95_ms": quantiles(utterance_times, n=20)[18],
        "by_method": {method: {"count": len(values), "p50_ms": median(values),
                               "p95_ms": quantiles(values, n=20)[18] if len(values) > 1 else values[0]}
                      for method in {row["method"] for row in rows}
                      if (values := [row["ms"] for row in rows if row["method"] == method])},
        "mistakes": [row for row in rows if row["expected"] != row["actual"]],
    }
    if args.output:
        args.output.write_text(json.dumps({**result, "rows": rows}, indent=2, ensure_ascii=False) + "\n")
    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=Path("tests/data/voice-intent-holdout.json"))
    parser.add_argument("--model-dir")
    parser.add_argument("--ollama-url")
    parser.add_argument("--ollama-model")
    parser.add_argument("--output", type=Path)
    asyncio.run(evaluate(parser.parse_args()))
