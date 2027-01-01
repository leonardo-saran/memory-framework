# Capture recovery and performance

## What survives a busy repository?

A successful Stop puts a completed input and output in a local SQLite journal before trying the Git lock. A prompt alone never publishes a block. Each input gets a random ID so a replay of the same Stop can be distinguished from another identical conversation. The journal keeps the latest receipt per session. Capture runs locally without another model call or reply.

The journal lives under `.git/memory-hooks/outbox.sqlite`. It contains redacted conversation data while pending. Treat it as private. Redaction is best effort, not encryption. Git does not back up this file. Do not remove the journal when rebuilding the disposable search index.

Only the writer holding the repository lock on edge applies events. Before replacing Markdown it records the old and proposed content hashes. After a crash the writer recognizes an already applied replacement, retries an unchanged file or leaves an unexpected edit alone. After saving session state, the writer atomically transfers unfinished attachment work to a separate table in the same journal. Git commit and remote publication are separate stages. A clean queue does not prove a successful push.

## Recovery

1. Run `memory doctor` and check the outbox counts. Failed events are a subset of pending events.
2. Resolve any merge or rebase and make sure the memory checkout is on edge. Run `memory sync --wait` to retry all events without waiting for backoff.
3. If the command fails, inspect the local hook log and compare the affected file with your backup before resolving the conflict. Preserve the journal and working tree together. Never reset the checkout to clear a queue.

Normal hooks process up to 32 entries per pass. Failures delay retries for that session by 1 to 300 seconds. A later prompt, session start, Stop or sync can resume recovery. There is no always-on service. Mute, forget and rollback check pending writes before modifying history. Unavailable attachments alone do not block them. Storage failure, a missing Stop, a full journal (10,000 events) or termination before SQLite commits can prevent capture. Hooks log errors locally so the agent can still respond. Use one ordered event stream per session.

Semantic review is separate. Subsequent requests offer older pending blocks even if unrelated to the current search. A model may skip a review. The counters advance only after successful acceptance.

## Reproduce

From the repository root run the following in an isolated checkout.

```sh
python3 -m unittest discover -s tests -v
python3 benchmarks/stress.py --workers 2 5 10 25 50
for n in 100 1000 10000 100000; do
  python3 benchmarks/run.py --blocks "$n" --seed 42
done
```

The stress test holds the repository lock across concurrent hook subprocesses and verifies pairing, block counts and queue drainage. The index benchmark creates temporary Markdown files with one turn each. Adjust --turns, --size, --projects and --repeat for other workloads. Full and single-edit refresh are single measurements. Warm scan uses five runs. Queries use twenty runs against an open index and exclude directory scanning. Timing is hardware and load dependent.

### Linux x86_64, Python 3.12.14

Times in milliseconds on a shared runner. The baseline used the same driver against the previous code. New files now skip a full scan to delete a nonexistent FTS row.

| Blocks | Initial index before | Initial index after | Warm scan median | One edit | Rare query median | Common query median |
| ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| 100 | 16.3 | 13.7 | 1.4 | 3.1 | 0.16 | 1.6 |
| 1,000 | 201.4 | 81.6 | 11.3 | 13.1 | 0.14 | 8.1 |
| 10,000 | 11,186.2 | 765.8 | 127.2 | 136.3 | 0.15 | 59.6 |
| 100,000 | stopped after 5 min total | 7,284.1 | 1,994.1 | 2,076.4 | 0.21 | 587.7 |

The largest run used about 163 MiB peak RSS. Directory scans and high-frequency terms still scale with corpus size. The seven exact-term probes each found all five labeled documents in the first five matches. These synthetic cases test lexical retrieval across scripts. They do not measure semantic quality, translation or model acceptance. The stress test recovered 92 of 92 synthetic turns across five runs. This tests the adapters with simulated events, not live model sessions.

## Attachment retries and recovery

Each pending link stores a block path, a fingerprint of the complete formatted turn and the attachment paths. Retries read the transcript again. Summary, tags and handoff edits leave the fingerprint unchanged. A removed block or an edited or removed turn cancels its old pending link. Link retries never recreate Markdown. Missing assets in the manifest and unavailable attachment repositories leave work pending for the next retry after 30 seconds. Restore the attachment repository and run `memory sync --wait`, then check the link count in `memory doctor`. Successful memory sync can coexist with pending links.

## Rebuilding the search cache

Refreshes in a Git checkout serialize through a local SQLite lock under `.git/memory-hooks`. An incompatible schema triggers reindexing. Recognized SQLite corruption triggers a temporary build before replacement of the derived database. Permission errors, disk exhaustion and lock contention should be resolved before retrying. Never remove the capture journal to fix a search issue.

For manual recovery stop all writers, back up the checkout and local journal, move only `.memory.db` and its SQLite sidecars together to a private backup directory, then run `memory query` and check `memory doctor`. Cache rebuilds reset review rotation. Timestamp and size comparisons cannot detect an edit that preserves both attributes. Use a rebuild for such changes. An existing search connection may retain the previous snapshot until closed.

## Hardening measurements

Same synthetic workload, shared Linux runner. Values below are milliseconds. Full index and one edit are individual runs. Other columns report medians. Scans still enumerate all candidate files so external edits remain visible. Neither high-frequency queries nor full directory scans meet a 200 ms budget at 100,000 blocks.

| Blocks | Version | Build | Scan | One edit | Rare query | Common query | Handoff |
| ---: | --- | ---: | ---: | ---: | ---: | ---: | ---: |
| 100 | pre | 21.39 | 2.13 | 3.71 | 0.21 | 2.48 | 0.27 |
| 100 | post | 11.78 | 0.86 | 2.4 | 0.14 | 1.51 | 0.23 |
| 1000 | pre | 99.5 | 14.76 | 18.28 | 0.24 | 8.27 | 0.62 |
| 1000 | post | 70.83 | 3.9 | 5.36 | 0.14 | 7.73 | 0.4 |
| 10000 | pre | 3080.09 | 177.15 | 167.53 | 0.2 | 57.9 | 1.91 |
| 10000 | post | 752.97 | 51.69 | 53.66 | 0.14 | 61.06 | 1.97 |
| 100000 | pre | 8743.49 | 2138.66 | 2417.33 | 0.19 | 568.7 | 22.04 |
| 100000 | post | 8198.21 | 614.56 | 616.43 | 0.2 | 572.03 | 20.01 |

Run `python benchmarks/hooks.py` for combined user-prompt and Stop latency in a fresh checkout. [Raw measurements](benchmark-results.json) include sample counts, distributions, storage, Linux RSS, lexical probes, stress and hook timings. Timing samples are descriptive. Concurrent workloads on the runner can affect tail latency.
