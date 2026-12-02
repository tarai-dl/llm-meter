# Continuous and resumable ingestion

LLM Meter supports three file-ingestion modes:

| Mode | Intended use | Duplicate protection |
| --- | --- | --- |
| `ingest LOG --db DB` | One-off import | None: every run imports the whole input again |
| `ingest LOG --db DB --follow` | A long-running service reading appended lines | Tracks its in-memory position only while running |
| `ingest LOG --db DB --resume` | Repeated cron jobs or batch imports | Persists a per-file byte offset in SQLite |

## Resumable batch imports

Run the same command whenever you want to consume newly appended log lines:

```bash
python3 -m llm_meter ingest /var/log/nginx/llm-gateway-access.log \
  --db /var/lib/llm-meter/llm-meter.db \
  --resume
```

The first run reads from the beginning. Later runs start at the saved byte offset. A run with no new complete lines is a successful no-op and exits with status 0.

Use `--json` for automation. In addition to `parsed`, `failed`, and `inserted`, the result includes:

- `source`: absolute source path used as the checkpoint key
- `start_offset`: byte offset at which this run started
- `offset`: new committed byte offset
- `reset`: whether file rotation or truncation caused a restart from zero

## Cron example

Prevent overlapping imports of the same file with `flock`:

```cron
*/5 * * * * /usr/bin/flock -n /tmp/llm-meter-ingest.lock /usr/local/bin/llm-meter ingest /var/log/nginx/llm-gateway-access.log --db /var/lib/llm-meter/llm-meter.db --resume --json
```

Adjust the executable paths for your installation. Do not run concurrent `--resume` imports for the same source file and database.

## Checkpoint behavior

- Each batch inserts its log entries and advances the checkpoint in the **same SQLite transaction**. If a batch fails, that batch is retried on the next run; already committed batches are not repeated.
- Checkpoints are keyed by the absolute source path, so one database can track multiple gateway logs.
- Only newline-terminated lines are consumed. A partial final line remains unconsumed until the writer completes it.
- Invalid and overlong complete lines count as `failed` and are skipped. Use `--max-line-length` to change the 1 MiB per-line limit.
- A changed inode/device (normal rename-style log rotation) or a file smaller than its saved offset (truncation) resets reading to byte zero. Existing database history is preserved.
- Moving or deleting the database also removes its checkpoints. Reusing a fresh database can therefore import the file again.

## Known limitations

Resumable ingestion is **best-effort**, not lossless audit-grade shipping:

- **`copytruncate` rotation can lose lines.** If a rotation tool copies the file and truncates it in place (same inode), and the file regrows past the old saved offset before the next `--resume` run, the regrowth is indistinguishable from normal appends and the beginning of the fresh file is skipped. Prefer rename-style rotation (the common `logrotate` default), or run `--resume` frequently (e.g. every minute) so truncation is detected while the file is still small.
- **The rotated-away tail is not read.** Lines appended to the old file after the last run but before rotation are only readable from the rotated file, which `--resume` does not scan. A long-running `--follow` service is the better choice when near-real-time, minimal-loss ingestion matters.
- **Concurrent importers are unsupported.** Use `flock` (see the cron example) so two processes cannot race on the same source and database.

These limitations apply to `--resume` only; `--follow` tracks a live file descriptor and is unaffected while it stays running.

`--resume` requires a regular file and cannot be combined with stdin or `--follow`. Avoid mixing one-off, `--follow`, and `--resume` imports of the same content unless duplicate historical entries are intended; one-off and follow modes do not update resumable checkpoints.

For a continuously running deployment, see the [systemd examples](systemd.md).
