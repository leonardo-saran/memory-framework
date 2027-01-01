# Attachments

Private binary attachment store (`/attachments`, cloned locally at `~/.attachments`) for `<username>/memory`, where `<username>` is the authenticated GitHub login.

## Layout
- `<YYYY>/<MM>/<sha256>.<ext>`: content-addressed binary file organized by year and month (two-digit month `01` to `12`).
- `manifest.json`: index of stored assets.

```json
{
  "version": 1,
  "assets": [
    {
      "sha256": "<sha256>",
      "filename": "<original-filename>",
      "media_type": "<mime-type>",
      "bytes": 0,
      "path": "<YYYY>/<MM>/<sha256>.<ext>",
      "sources": ["<YYYY>/<MM>/<YYYYMMDDHHMMSS>.md"]
    }
  ]
}
```

## Rules
- **Deduplication:** before storing a file, compute its SHA-256 and check `manifest.json`. If the hash already exists, reuse its existing `path` and append the new session block path to `sources`.
- **Immutability:** never overwrite an existing `<YYYY>/<MM>/<sha256>.<ext>` file.
- **Branches:** `edge` is the live source of truth. Never edit `main` directly, and never force-push or delete `edge`.
- **Sync:** run `memory sync ~/.attachments` after adding or updating assets. It pulls remote changes, commits and pushes to `origin edge`, then performs lazy hourly consolidation (`edge` -> `main`, max 24 commits/day on `main`) via `git commit-tree`.
- **References:** reference every stored file from the corresponding turn's `attachments:` header in `~/.memory` using `<YYYY>/<MM>/<sha256>.<ext>`.
