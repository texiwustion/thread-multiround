---
name: thread-multiround
description: Run a thread in repeated single-round codex exec sessions with pre-flight checks, auto-gitignore, and version-safe flag detection. Use when you want to advance a thread continuously without manual round-by-round intervention.
---

# Thread Multiround Runner

Use this skill to run a thread for many rounds automatically, with safety guards against common failure modes.

## Core Rule

Before launching rounds, run pre-flight checks to ensure a clean environment. Then invoke `scripts/thread_multiround.py` from the repo root. Stop gracefully on any blocker.

## Pre-flight Checklist

1. **Locate the repo root** — the directory containing `.git/` and `threads/`
2. **Verify the thread exists** — `threads/<thread-id>/memory.md` and `interrupt.md` must be present
3. **Ensure `runs/` is gitignored** — if not, append `runs/` to `.gitignore` (create if absent) and commit
4. **Reset dirty interrupt.md** — if the worktree is dirty only because of a failed bootstrap round that never committed, run `git checkout -- threads/<thread-id>/interrupt.md` before starting
5. **Detect codex version** — run `codex --version` to determine if `--search` is supported

## Invocation

```bash
python3 scripts/thread_multiround.py \
  <thread-id> \
  --workdir <repo-root> \
  --max-rounds <N> \
  --max-contract-number <M> \
  --model <model-id> \
  [--search]          # only if codex version supports it
  [--config key=val]  # extra codex -c overrides, repeatable
```

## Stop Reason Reference

| stop_reason | Meaning | Action |
|-------------|---------|--------|
| `advanced` | round succeeded, continuing | — |
| `codex_exec_failed` | codex returned non-zero | check output.jsonl for error |
| `dirty_worktree_after_round` | uncommitted files after round | check for missing gitignore |
| `interrupt_run_id_unchanged` | agent didn't update RunId | agent blocked itself, read interrupt.md |
| `no_new_commit` | agent ran but made no commit | check last-message.txt |
| `contract_number_ceiling_exceeded` | contract crept past max | intended stop |
| `blocked` | agent reported Outcome=blocked | read EscalateToHuman in interrupt.md |
| `done` | agent reported Outcome=done | thread complete |
| `human_escalation` | agent wrote EscalateToHuman | read interrupt.md and resolve |

## When To Load Reference

Read `scripts/thread_multiround.py --help` for all available flags.
