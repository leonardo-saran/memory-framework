"""Concurrent hook subprocesses against an isolated, locked repository."""
import argparse
import contextlib
import io
import json
import statistics
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from test_reliability import turn, blocks, git_sync, outbox, _init_memory_repo, _run_cli


def run(base, workers):
    with contextlib.redirect_stdout(io.StringIO()):
        repo, _ = _init_memory_repo(base)

    def capture(i):
        start = time.monotonic()
        turn(repo, "session-%d" % i, "%04d" % i)
        return round(1000 * (time.monotonic() - start), 2)

    with git_sync.RepoSyncLock(repo) as locked:
        if not locked:
            raise RuntimeError("lock failed")
        with ThreadPoolExecutor(max_workers=workers) as pool:
            times = sorted(pool.map(capture, range(workers)))
        queued = outbox.stats(repo)[0]
    start = time.monotonic()
    result = _run_cli(["sync", str(repo), "--wait"])
    rows = blocks.iter_block_files(repo)
    texts = [r[1].read_text(encoding="utf8") for r in rows]
    for i in range(workers):
        matching = [t for t in texts if "question-%04d" % i in t]
        if len(matching) != 1 or "response-%04d" % i not in matching[0]:
            raise RuntimeError("incorrect pairing for %d" % i)
    if (result.returncode or len(rows) != queued or queued != workers or outbox.stats(repo)[0]
            or any(blocks.load_block(*r)["turns"] != 1 for r in rows)):
        raise RuntimeError((result.stderr, queued, len(rows)))
    print(json.dumps(dict(workers=workers, recovered=len(rows), median_ms=statistics.median(times),
                          p95_ms=times[int(.95*workers-.00001)], max_ms=max(times),
                          recovery_check_ms=round(1000*(time.monotonic()-start), 2))), flush=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--workers", nargs="+", type=int, default=[2, 5, 10, 25, 50])
    for n in parser.parse_args().workers:
        with tempfile.TemporaryDirectory() as d:
            run(Path(d).resolve(), n)
