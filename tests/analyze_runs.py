"""Compare cold and warm strategies using independent benchmark rounds."""

import argparse
import bisect
import csv
import json
import random
import statistics
from collections import Counter, defaultdict


def round_summaries(paths):
    samples = defaultdict(lambda: defaultdict(list))
    statuses = defaultdict(Counter)
    for path in paths:
        with open(path, newline="", encoding="utf-8") as stream:
            for row in csv.DictReader(stream):
                cell = row["language"], int(row["clients"]), row.get("rate_limit") or "unspecified", row["strategy"]
                statuses[cell][row["status"]] += 1
                if row["status"] == "200":
                    samples[cell][(str(path), row["repeat"])].append(float(row["latency_ms"]))
    result = {}
    for cell, rounds in samples.items():
        result[cell] = {
            "median": [statistics.median(values) for values in rounds.values()],
            "p95": [statistics.quantiles(values, n=20, method="inclusive")[-1]
                    if len(values) > 1 else values[0] for values in rounds.values()],
        }
    return result, [
        {"language": language, "clients": clients, "rate_limit": rate_limit, "strategy": strategy,
         "requests": sum(counts.values()), "failures": sum(counts.values()) - counts["200"],
         "status_counts": dict(sorted(counts.items()))}
        for (language, clients, rate_limit, strategy), counts in sorted(statuses.items())
    ]


def compare(cold, warm, rng, replicates):
    """Positive improvement is a reduction in latency for the warm group."""
    cold = sorted(cold)
    warm = sorted(warm)
    difference = statistics.median(cold) - statistics.median(warm)
    bootstrap = sorted(
        statistics.median(rng.choices(cold, k=len(cold))) - statistics.median(rng.choices(warm, k=len(warm)))
        for _ in range(replicates)
    )
    delta = sum(bisect.bisect_left(warm, value) - (len(warm) - bisect.bisect_right(warm, value))
                for value in cold) / (len(cold) * len(warm))
    pooled = cold + warm
    extreme = 0
    for _ in range(replicates):
        rng.shuffle(pooled)
        shuffled = statistics.median(pooled[:len(cold)]) - statistics.median(pooled[len(cold):])
        extreme += abs(shuffled) >= abs(difference)
    return {
        "cold_rounds": len(cold), "warm_rounds": len(warm), "improvement_ms": difference,
        "bootstrap_95_ms": [bootstrap[int(0.025 * replicates)], bootstrap[int(0.975 * replicates)]],
        "cliffs_delta": delta, "permutation_p": (extreme + 1) / (replicates + 1),
    }


def analyze(samples, replicates):
    rng = random.Random(2026)
    comparisons = []
    for (language, clients, rate_limit, strategy), measures in sorted(samples.items()):
        baseline = samples.get((language, clients, rate_limit, "cold"))
        if strategy == "cold" or not baseline:
            continue
        for measure, warm in measures.items():
            cold = baseline[measure]
            if len(cold) < 2 or len(warm) < 2:
                continue
            comparisons.append({"language": language, "clients": clients, "rate_limit": rate_limit, "strategy": strategy,
                                "measure": measure, **compare(cold, warm, rng, replicates)})
    previous = 0
    for rank, result in enumerate(sorted(comparisons, key=lambda row: row["permutation_p"])):
        previous = min(1, max(previous, result["permutation_p"] * (len(comparisons) - rank)))
        result["holm_p"] = previous
    return comparisons


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv_files", nargs="+")
    parser.add_argument("--replicates", type=int, default=5000)
    args = parser.parse_args()
    if args.replicates < 100:
        parser.error("At least 100 resamples are required")
    samples, statuses = round_summaries(args.csv_files)
    print(json.dumps({"requests": statuses, "comparisons": analyze(samples, args.replicates)}, indent=2))
