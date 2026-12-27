"""Reproducible posterior microbenchmark including Python-to-Rust conversion."""

import json
import random
import statistics
import timeit

from rco.search.adaptive import posterior, rust_posterior


def main():
    rng = random.Random(20260101)
    for prs, width, count in [(20, 8, 8), (100, 24, 128), (500, 64, 512)]:
        queries = [rng.getrandbits(prs * 5) for _ in range(width)]
        samples = [(rng.getrandbits(prs * 5), bool(i % 3)) for i in range(count)]
        args = queries, samples
        if posterior(*args) != rust_posterior(*args):
            raise RuntimeError("native and reference results differ")
        times = {}
        for backend in [posterior, rust_posterior]:
            n = max(1, 20000 // (width * count))
            timer = timeit.Timer(lambda fn=backend, inputs=args: fn(*inputs))
            times[backend.__name__] = statistics.median(timer.repeat(repeat=7, number=n)) / n
        print(
            json.dumps(
                dict(
                    prs=prs,
                    width=width,
                    samples=count,
                    seconds=times,
                    speedup=times["posterior"] / times["rust_posterior"],
                )
            )
        )


if __name__ == "__main__":
    main()
