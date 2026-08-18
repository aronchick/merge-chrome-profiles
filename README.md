# merge-chrome-profiles

There does not appear to be a maintained open-source tool that safely merges whole Chrome profiles. This repo provides a local Python CLI for the parts that are practical to merge offline.

Supported data types:

- `bookmarks`
- `history`
- `cookies`

Not supported:

- saved passwords
- payment methods
- installed extensions and extension state
- tabs, sessions, and windows
- profile preferences

## Why the scope is limited

Chrome profiles contain a mix of JSON files, SQLite databases, OS-encrypted secrets, and extension-specific storage. A "merge everything" tool is not realistic without taking on a lot of data-loss and account-security risk. This tool stays on the safer side:

- it works on offline profile directories
- it creates backups before writing
- it supports `--dry-run`
- it uses the target profile as the source of truth and only merges supported artifacts

## Usage

No install step is required. `uv` runs the local module directly from disk, so this stays offline.

Close Chrome first, then run:

```bash
uv run --module merge_chrome_profiles.cli \
  --source "~/Library/Application Support/Google/Chrome/Profile 1" \
  --source "~/Library/Application Support/Google/Chrome/Profile 2" \
  --target "~/Library/Application Support/Google/Chrome/Default" \
  --include bookmarks history cookies
```

Dry run:

```bash
uv run --module merge_chrome_profiles.cli \
  --source "~/Library/Application Support/Google/Chrome/Profile 1" \
  --target "~/Library/Application Support/Google/Chrome/Default" \
  --dry-run
```

Custom backup directory:

```bash
uv run --module merge_chrome_profiles.cli \
  --source "~/Library/Application Support/Google/Chrome/Profile 1" \
  --target "~/Library/Application Support/Google/Chrome/Default" \
  --backup-dir ./backups
```

## Notes

- Cookies are copied as stored in Chrome's `Cookies` database. In practice, that is most useful when the source and target profiles belong to the same OS user account on the same machine.
- History merging preserves visits and updates URL metadata. In the CLI summary, `history.added` is inserted visits and `history.updated` is URL rows inserted or refreshed. Exact visit counters may still vary slightly from what Chrome would have generated natively.
- Bookmarks are deduplicated within a folder by `(name, url)` and folders are merged by name.

## Tests

```bash
uv run --module unittest discover -s tests
```
