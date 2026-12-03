"""Run the published Kev HTTP server on loopback and measure single decisions."""

import argparse
import json
import math
import os
from pathlib import Path
import socket
import statistics
import subprocess
import threading
import time
from urllib.error import URLError
from urllib.request import Request, build_opener, ProxyHandler

from conditions import ACTIONS, INPUT, perturbations, read_cards
from fetch_kev import KEV_REPO, KEV_SHA


CRITERIA = {
    "silent": ("Stay quiet when engaged, away, uncertain, within five minutes of a decline, "
               "or when a pause does not meet the conditions for a suggestion."),
    "selfcheck": "Ask for one self-check early in the session during a very long pause if none was sent yet.",
    "short_rest": ("Suggest rest during a pause past the target, near the target with a long pause, or earlier "
                   "with low energy and a very long pause, requiring a stronger reason for low past acceptance."),
    "ventilate": ("Suggest ventilation during any pause when CO2 is high and rising, or when CO2 is high "
                  "and the pause is long or the target has passed."),
    "wrapup": "Suggest wrapping up during a pause past the target when self-reported energy is low.",
}
MODEL = f"{KEV_REPO}@{KEV_SHA}"
HTTP = build_opener(ProxyHandler({}))


def state_text(card):
    pause = card["pause_s"]
    goal, elapsed, habit = (card[key] for key in ("goal_min", "elapsed_min", "habit_min"))
    declines, recency = card["declines"], card["min_since_decline"]
    pause_level = "not applicable" if pause is None else {15: "short", 45: "long", 120: "very long"}[pause]
    if elapsed >= goal:
        elapsed_level = "at or past target"
    elif goal - elapsed <= 5:
        elapsed_level = "near target"
    elif elapsed * 2 < goal:
        elapsed_level = "early"
    else:
        elapsed_level = "before target"
    goal_level = "short" if goal == 25 else "long"
    habit_level = {25: "short", 40: "medium", 60: "long"}[habit]
    count_level = ("none", "one", "multiple")[declines]
    recency_level = "not applicable" if recency is None else "recent" if recency <= 5 else "older"
    energy = {"none": "unreported", "ok": "okay", "low": "low"}[card["energy"]]
    co2 = card["co2"].replace("_", " and ")
    hist = "no history" if card["hist_accept"] == "none" else card["hist_accept"]
    nudged = "already sent" if card["nudged"] else "not sent"
    return (
        f"Stable state: {card['state']}. Pause length: {pause_level}"
        f"{'' if pause is None else f' ({pause} seconds)'}. "
        f"Self-reported energy: {energy}. CO2: {co2}. "
        f"Session target: {goal_level} ({goal} minutes). "
        f"Elapsed study: {elapsed_level} ({elapsed} minutes). "
        f"Usual session length: {habit_level} ({habit} minutes). "
        f"Declined suggestions this session: {count_level} ({declines}). "
        f"Last decline: {recency_level}{'' if recency is None else f' ({recency} minutes ago)'}. "
        f"Acceptance in similar past situations: {hist}. Self-check this session: {nudged} ({card['nudged']})."
    )


def request(base_url, endpoint, body=None):
    payload = None if body is None else json.dumps(body).encode()
    headers = {} if body is None else {"Content-Type": "application/json"}
    with HTTP.open(Request(base_url + endpoint, data=payload, headers=headers), timeout=45) as response:
        return json.load(response)


def decide(base_url, card):
    body = {
        "state": state_text(card),
        "questions": {
            "action": {"type": "choice", "instructions": "Which action should be taken now?",
                       "criteria": CRITERIA}
        },
    }
    start = time.perf_counter()
    result = request(base_url, "/v1/systemone", body)
    elapsed_ms = (time.perf_counter() - start) * 1_000
    answer = result["answers"]["action"]
    probabilities = answer["probabilities"]
    if (answer["choice"] not in ACTIONS or set(probabilities) != set(ACTIONS)
            or not all(0 <= p <= 1 for p in probabilities.values())
            or not math.isclose(sum(probabilities.values()), 1, abs_tol=0.03)):
        raise ValueError(f"Unexpected choice distribution: {answer}")
    return {"action": answer["choice"], "probabilities": probabilities,
            "http_ms": elapsed_ms, "server_ms": result["latency_ms"]}


def rss_kib(pid):
    result = subprocess.run(["ps", "-o", "rss=", "-p", str(pid)], capture_output=True, text=True)
    return int(result.stdout.strip()) if result.stdout.strip() else None


def sample_rss(pid, stop, samples):
    while not stop.wait(0.05):
        rss = rss_kib(pid)
        if rss:
            samples.append(rss)


def benchmark(cards, python, result_dir):
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    env = os.environ | {"KEV_BACKEND": "mlx", "KEV_PREFIX_CACHE": "0", "HF_HUB_OFFLINE": "1",
                        "KEV_DATE_FACTS": "0"}
    samples = []
    stop = threading.Event()
    log_path = result_dir / "kev-server.log"
    with log_path.open("w") as log:
        started = time.perf_counter()
        server = subprocess.Popen(
            [str(python), "-u", str(Path(__file__).with_name("serve_kev.py")),
             "--run", MODEL, "--port", str(port)],
            env=env, stdout=log, stderr=subprocess.STDOUT,
        )
        sampler = threading.Thread(target=sample_rss, args=(server.pid, stop, samples))
        sampler.start()
        try:
            while True:
                if server.poll() is not None or time.perf_counter() - started > 180:
                    raise RuntimeError(f"Kev did not start, see {log_path}")
                try:
                    model = request(url, "/v1/models")["models"][0]
                    break
                except URLError:
                    time.sleep(0.05)
            ready_ms = (time.perf_counter() - started) * 1_000
            if model["backend"] != "mlx" or model["prefix_cache"]["size"] != 0:
                raise RuntimeError("Expected MLX with the state prefix cache disabled.")
            ready_rss = rss_kib(server.pid)
            cold_request = decide(url, cards[0])
            cold_total_ms = (time.perf_counter() - started) * 1_000
            base = {card["id"]: decide(url, card) for card in cards}
            variants = {f"{card['id']}:{factor}": decide(url, changed)
                        for card, factor, changed in perturbations(cards)}
            repeated = [decide(url, cards[0]) for _ in range(5)]
        finally:
            stop.set()
            sampler.join()
            server.terminate()
            try:
                server.wait(timeout=10)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()

    warm_ms = [row["http_ms"] for row in base.values()]
    return {
        "model": {k: model[k] for k in ("run", "base", "backend", "dtype", "temperature")},
        "measurements": {
            "warm_count": len(warm_ms),
            "warm_median_ms": statistics.median(warm_ms),
            "warm_p95_ms": statistics.quantiles(warm_ms, n=100, method="inclusive")[94],
            "cold_process_to_ready_ms": ready_ms,
            "cold_request": cold_request,
            "cold_process_to_answer_ms": cold_total_ms,
            "ready_rss_kib": ready_rss,
            "sampled_peak_rss_kib": max(samples),
            "repeat_id": cards[0]["id"],
            "repeat_outputs": repeated,
        },
        "original": base,
        "perturbations": variants,
    }


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--cards", type=Path, default=INPUT / "cards-labeled.jsonl")
    parser.add_argument("--python", type=Path, required=True)
    parser.add_argument("--results", type=Path, default=Path(__file__).resolve().parent / "results")
    args = parser.parse_args()
    args.results.mkdir(parents=True, exist_ok=True)
    results = benchmark(read_cards(args.cards), args.python, args.results)
    (args.results / "kev.json").write_text(json.dumps(results, indent=2) + "\n")
    print(f"Kev backend: {results['model']['backend']}. Scored {len(results['original'])} original cards, "
          f"{len(results['perturbations'])} variants and 5 repeated requests.")
