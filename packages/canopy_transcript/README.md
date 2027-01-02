# canopy_transcript

The Claude Code transcript core, shared by canopy-web's server and both runners.

A Claude Code session — whether wrapped by emdash or run headless as
`claude -p` — writes the same JSONL transcript under `~/.claude/projects/`.
Everything downstream of "who supervises the process" is therefore the same
work, and this package is that work, in one place:

| module | what it owns |
|---|---|
| `paths` | resolving a transcript file, by either convention |
| `records` | reading JSONL records, best-effort |
| `tail` | incremental byte-offset reading of an append-only transcript |
| `rows` | block → chat row, composite ordinals, payload caps, NUL scrubbing |
| `batching` | byte-bounded batching for the retained-transcript endpoint |
| `contract` | the CLI-neutral transcript row contract: shapes, ordinal rule, the server's and a producer's validators |

The rest read one thing each off a transcript or a hook (a usage limit, a
signed-out login, what a turn ended on, a session's subagents); each module's
docstring says what.

It exists for the reason `canopy_cron` exists: one implementation, so the laptop
runner, the cloud runner and the server cannot disagree about a transcript.

**Django-free and dependency-free by design.** The server imports it
(`BLOCK_STRIDE` and the row `contract`, `apps/canopy_sessions/transcript_ingest.py`),
and the cloud runner carries it on an EC2 box.
