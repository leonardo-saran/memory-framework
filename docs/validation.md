# Release validation

## Plan and acceptance criteria

1. Simulate successful, missing, interrupted and repeated final events in disposable repositories. Check transcript order, handoff, review counters, redaction and recovery after storage failures.
2. Exercise real local Git remotes, guarded branches, failed pulls, conflicting writes, interrupted sync, attachment recovery, upgrades and malformed harness inputs.
3. Measure Python statements and branch destinations separately, including CLI subprocesses. Run targeted mutation tests. Run the standard suite on Linux, macOS and Windows with Python 3.9, 3.12 and 3.14.
4. Before a production rollout, run each enabled harness against a temporary memory checkout. Verify one visible answer per user request, correct Stop delivery, review of a pending batch on the next request, preservation of previous decisions and no unrelated content in the answer. Repeat with recording disabled. Record harness and model versions.

The last step needs a configured live harness. The automated suite exercises synthetic payloads, real hook subprocesses and Node plugin adapters. It cannot certify a model's judgment or guarantee when it will accept a review.

## Reproduce the CI checks

Use an isolated Python 3.12 environment with Git, Node 22 and SQLite FTS5. The runtime still uses the Python standard library. The following commands run from the project root.

```sh
python -m pip install coverage==7.18.1
python -m coverage erase
python -m coverage run -m unittest discover -s tests
python -m coverage combine
python -m coverage report -m --precision=2
python -m coverage json -o coverage.json
python .github/check_coverage.py coverage.json
python .github/mutations.py
```

The coverage job measures Python under `src/vestigia` on Linux. External CLIs, TypeScript code, templates and OS behavior are outside that percentage. Coverage.py counts executable statements and possible branch destinations. Combined coverage is the number of covered statements and destinations divided by their total.

The mutation runner changes one behavior at a time in a temporary copy. Each named test must fail with an assertion. A surviving change, missing mutation target, import error or timeout fails the job. The selected faults cover privacy, replay, conflict handling, attachment links, review fairness, snapshot freshness, invalid trimming, Git errors and stale search results. This is a fixed regression set, not an exhaustive mutation score.

## Operations

`memory doctor --json` reports two distinct kinds of pending work. The outbox holds final turns awaiting storage or attachment linking. The review-index entry shows accepted and pending turns in the last indexed snapshot. It can lag behind Markdown until the next index refresh. A successful Git sync does not imply that a model has reviewed the content.

See [capture recovery](reliability.md) for retry behavior and stress tests. Back up private repositories and their local journals together before upgrading.

## Coverage gates

The build requires every measured statement and branch in attachments, blocks, hooks, outbox, review, security, session and transcript. Git sync and RAG each require at least 95% line coverage. Other modules must reach 90% individually. Overall floors are 99.5% for statements, 98% for branch destinations and 99% combined. Checks use raw counts before rounding and reject missing modules.

The original 27 tests covered 74.07% of statements and 59.24% of branch destinations. With 80 tests, local Linux measurements reached 3,902 of 3,948 statements and 1,794 of 1,852 destinations. Remaining gaps include Windows process handling on Linux, installer fallbacks and optional SQLite features. CI publishes the full JSON and XML reports for each run.

The 91-test hardening run covered 4,045 of 4,057 statements and 1,871 of 1,894 branch destinations on Linux. All 30 targeted mutations were detected. This includes simulated OS errors, a seeded sequence of 40 index operations, concurrent rebuilds and offline attachment recovery after metadata changes.

The doctor reports indexed review progress and age buckets in days. The oldest known age uses recorded assistant timestamps in pending turns. Missing, inconsistent or future timestamps count as unknown. Last success is recorded from this version onward. Attachment retries are separate from capture retries. Pending links can remain while the attachment repository is unavailable.
