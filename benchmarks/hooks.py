"""End-to-end prompt and Stop times in an isolated Git checkout."""

import contextlib
import io
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "tests"))
from test_memory import _init_memory_repo, _run_cli, blocks
from run import measure


def sample(repo, event, **fields):
    result = _run_cli(
        ["hook", "--agent", "codex", "--repo", str(repo), "--event", event],
        json.dumps(dict(session_id="bench", cwd=str(repo.parent), **fields)),
    )
    result.check_returncode()
    json.loads(result.stdout)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as folder:
        with contextlib.redirect_stdout(io.StringIO()):
            repo, _ = _init_memory_repo(Path(folder).resolve())

        def pair():
            sample(repo, "user-prompt", prompt="Verify cache")
            sample(repo, "stop", last_assistant_message="Cache verified.")

        result = measure(pair, 20)
        (row,) = blocks.iter_block_files(repo)
        if blocks.load_block(*row)["turns"] != 20:
            raise RuntimeError("lost or duplicated turn")
        print(json.dumps({"prompt_and_stop_ms": result}))
