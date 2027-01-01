"""Reproducible synthetic local workload. No network or real user data."""
import argparse
import datetime
import json
import platform
import random
import statistics
import sys
import tempfile
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))
from vestigia import blocks, rag


def measure(fn, n=1):
    values = []
    for _ in range(n):
        start = time.perf_counter()
        fn()
        values.append((time.perf_counter() - start) * 1000)
    values.sort()
    return {k: round(v, 3) for k, v in dict(samples=n, mean=statistics.mean(values),
            median=statistics.median(values), minimum=min(values), maximum=max(values),
            p95=values[(95*n-1)//100], p99=values[(99*n-1)//100]).items()}


def run(repo, args):
    rng = random.Random(args.seed)
    terms = "conexão disconnect conexión 连接 接続 اتصال refresh_token".split()
    expected = {term: set() for term in terms}
    for i in range(args.blocks):
        term = terms[i % len(terms)] if i < len(terms)*5 else "cache"
        date = datetime.datetime(2024, 1, 1) + datetime.timedelta(seconds=i)
        chunks = [blocks.format_turn_block(role, term + " Redis " + "x"*rng.randint(1,args.size),
                  date.strftime("%Y%m%d%H%M"), []) for _ in range(args.turns) for role in ("User","Assistant")]
        path = blocks.write_new_block(repo, "Redis " + term, "pi", [f"app-{i%args.projects}"], [],
                                      term, chunks, now=date)
        if term in expected:
            expected[term].add(path)

    def refresh():
        rag.sync_rag_db(repo)[0].close()
    data = dict(full_ms=measure(refresh), warm_scan_ms=measure(refresh, min(args.repeat, 5)))
    blocks.update_existing_block(repo, path, None, [], [], "updated", [])
    data["incremental_ms"] = measure(refresh)
    conn, _ = rag.sync_rag_db(repo)
    try:
        def query():
            return rag.search_memory_blocks(conn, rng.choice(terms), 10)
        data["query_ms"] = measure(query, args.repeat)
        data["common_query_ms"] = measure(lambda: rag.search_memory_blocks(conn, "Redis", 5), args.repeat)
        data["handoff_ms"] = measure(lambda: rag.build_project_handoff_context(repo, conn, "", "app-0", set()), args.repeat)
        data["context_chars"] = len(rag.build_rag_additional_context(conn, "Redis"))
        scores = []
        for term, truth in expected.items():
            hits = [row["path"] in truth for row in rag.search_memory_blocks(conn, term, 10)[0]]
            scores.append((sum(hits[:5])/5,sum(hits[:5])/len(truth),sum(hits)/len(truth),
                           1/(1+hits.index(True)) if any(hits) else 0))
        data["quality"] = dict(zip(["precision5","recall5","recall10","mrr"], map(statistics.mean,zip(*scores))))
        data["bytes"] = sum(f.stat().st_size for f in repo.rglob("*") if f.is_file())
    finally:
        conn.close()
    if sys.platform.startswith("linux"):
        import resource
        data["max_rss_kib"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return data


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    for key, value in dict(blocks=100, turns=1, size=200, projects=5, repeat=20, seed=42).items():
        parser.add_argument("--"+key, type=int, default=value)
    args = parser.parse_args()
    if args.blocks < 35 or min(vars(args).values()) < 1:
        parser.error("use at least 35 blocks and positive parameters")
    with tempfile.TemporaryDirectory() as d:
        print(json.dumps(dict(config=vars(args), system=platform.platform(), python=platform.python_version(),
                              results=run(Path(d), args)), indent=2))
