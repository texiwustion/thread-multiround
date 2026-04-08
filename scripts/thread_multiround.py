#!/usr/bin/env python3
"""
thread_multiround.py — Run a thread in repeated single-round codex exec sessions.

Improvements over the original continuous_thread_rounds.py:
  - No hardcoded model_provider; pass via --config if needed
  - Detects whether codex supports --search before using it
  - Auto-ensures runs/ is gitignored before the first round
  - Resets a dirty interrupt.md left by a failed bootstrap round (--auto-reset-interrupt)
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path


DEFAULT_LOG_ROOT = Path("runs/thread-rounds")


class RunnerError(RuntimeError):
    pass


@dataclass
class ThreadSnapshot:
    run_id: str
    outcome_status: str
    stopped_because: str
    next_step: str
    escalate_to_human: str
    contract_id: str
    contract_status: str
    contract_objective: str


@dataclass
class RoundResult:
    round_index: int
    returncode: int
    head_before: str
    head_after: str
    commit_subject_after: str
    status_after: str
    changed_head: bool
    prompt_path: Path
    output_path: Path
    last_message_path: Path
    metadata_path: Path
    snapshot_before: ThreadSnapshot
    snapshot_after: ThreadSnapshot
    contract_changed: bool
    run_id_changed: bool
    stop_reason: str
    should_continue: bool


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat()


def run_git(workdir: Path, *args: str) -> str:
    completed = subprocess.run(
        ["git", *args], cwd=workdir, check=True, text=True, capture_output=True
    )
    return completed.stdout.strip()


def current_branch(workdir: Path) -> str:
    return run_git(workdir, "branch", "--show-current")


def head_sha(workdir: Path) -> str:
    return run_git(workdir, "rev-parse", "HEAD")


def head_subject(workdir: Path) -> str:
    return run_git(workdir, "log", "-1", "--pretty=%s")


def worktree_status(workdir: Path) -> str:
    return run_git(workdir, "status", "--short")


def read_text(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def parse_field(text: str, label: str) -> str:
    pattern = re.compile(rf"^- {re.escape(label)}:\s*(.*)$", re.MULTILINE)
    match = pattern.search(text)
    return match.group(1).strip() if match else ""


def extract_section_text(text: str, heading: str) -> str:
    lines = text.splitlines()
    collected: list[str] = []
    in_section = False
    section_header = f"## {heading}"
    for line in lines:
        if line.startswith("## "):
            if in_section:
                break
            in_section = line.strip() == section_header
            if in_section:
                collected.append(line)
            continue
        if in_section:
            collected.append(line)
    return "\n".join(collected)


def extract_section_items(text: str, heading: str) -> list[str]:
    lines = text.splitlines()
    items: list[str] = []
    in_section = False
    section_header = f"## {heading}"
    for line in lines:
        if line.startswith("## "):
            if in_section:
                break
            in_section = line.strip() == section_header
            continue
        if not in_section:
            continue
        stripped = line.strip()
        if stripped.startswith("- "):
            items.append(stripped[2:].strip())
        elif items and stripped:
            items[-1] = f"{items[-1]} {stripped}"
    return items


def join_section_items(items: list[str]) -> str:
    if not items:
        return ""
    return " | ".join(item.strip() for item in items if item.strip())


def read_thread_snapshot(thread_dir: Path) -> ThreadSnapshot:
    interrupt_text = read_text(thread_dir / "interrupt.md")
    memory_text = read_text(thread_dir / "memory.md")
    contract_text = extract_section_text(memory_text, "NextStepContract")

    outcome_items = extract_section_items(interrupt_text, "Outcome")
    outcome_status = ""
    for item in outcome_items:
        if item.startswith("Status:"):
            outcome_status = item.split(":", 1)[1].strip()
            break

    return ThreadSnapshot(
        run_id=parse_field(interrupt_text, "RunId"),
        outcome_status=outcome_status,
        stopped_because=join_section_items(
            extract_section_items(interrupt_text, "StoppedBecause")
        ),
        next_step=join_section_items(extract_section_items(interrupt_text, "NextStep")),
        escalate_to_human=join_section_items(
            extract_section_items(interrupt_text, "EscalateToHuman")
        ),
        contract_id=parse_field(contract_text, "ContractId"),
        contract_status=parse_field(contract_text, "Status"),
        contract_objective=parse_field(contract_text, "Objective"),
    )


# ---------------------------------------------------------------------------
# Pre-flight helpers
# ---------------------------------------------------------------------------

def detect_search_support(codex_bin: str) -> bool:
    """Return True if this codex binary accepts --search in exec mode."""
    try:
        result = subprocess.run(
            [codex_bin, "exec", "--help"],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return "--search" in result.stdout or "--search" in result.stderr
    except Exception:
        return False


def ensure_runs_gitignored(workdir: Path) -> None:
    """Add runs/ to .gitignore and commit if not already ignored."""
    gitignore = workdir / ".gitignore"
    content = gitignore.read_text(encoding="utf-8") if gitignore.exists() else ""
    lines = content.splitlines()
    needs = []
    for entry in ["runs/", "tmp/"]:
        if not any(l.strip() == entry or l.strip() == entry.rstrip("/") for l in lines):
            needs.append(entry)
    if not needs:
        return
    new_content = content.rstrip("\n") + "\n" + "\n".join(needs) + "\n"
    gitignore.write_text(new_content, encoding="utf-8")
    subprocess.run(
        ["git", "add", ".gitignore"],
        cwd=workdir,
        check=True,
        capture_output=True,
    )
    subprocess.run(
        ["git", "commit", "-m", "chore: ensure runs/ and tmp/ are gitignored"],
        cwd=workdir,
        check=True,
        capture_output=True,
    )
    print(f"pre-flight: added {needs} to .gitignore and committed", file=sys.stderr)


def auto_reset_interrupt(workdir: Path, thread_id: str) -> None:
    """If interrupt.md is the only dirty file (from a failed bootstrap), reset it."""
    status = worktree_status(workdir)
    lines = [l for l in status.splitlines() if l.strip()]
    dirty_interrupt = any(
        f"threads/{thread_id}/interrupt.md" in l for l in lines
    )
    other_dirty = [
        l for l in lines
        if f"threads/{thread_id}/interrupt.md" not in l and not l.startswith("??")
    ]
    if dirty_interrupt and not other_dirty:
        subprocess.run(
            ["git", "checkout", "--", f"threads/{thread_id}/interrupt.md"],
            cwd=workdir,
            check=True,
            capture_output=True,
        )
        print(
            "pre-flight: reset dirty interrupt.md from failed bootstrap", file=sys.stderr
        )


def ensure_clean_start(workdir: Path, thread_id: str) -> None:
    status = worktree_status(workdir)
    if status:
        raise RunnerError(
            f"worktree is dirty before starting:\n{status}\n"
            "Use --auto-reset-interrupt to reset a dirty interrupt.md, "
            "or clean the worktree manually."
        )
    interrupt_path = workdir / "threads" / thread_id / "interrupt.md"
    if not interrupt_path.exists():
        raise RunnerError(f"missing interrupt file: {interrupt_path}")
    proposal_path = workdir / "threads" / thread_id / "memory-proposal.md"
    if proposal_path.exists():
        raise RunnerError(f"pending proposal file exists: {proposal_path}")
    branch = current_branch(workdir)
    allowed = {"main", f"thread/{thread_id}"}
    if branch not in allowed:
        raise RunnerError(
            f"unexpected branch {branch!r}; expected one of {sorted(allowed)}"
        )


# ---------------------------------------------------------------------------
# Round execution
# ---------------------------------------------------------------------------

def build_prompt(thread_id: str, workdir: Path) -> str:
    thread_dir = workdir / "threads" / thread_id
    return f"""继续推进线程 `{thread_id}`，并严格按单轮 `thread-advance` 执行，不要跨越 baton。

必须遵守：
1. 先读取并遵守技能文件（如存在）`~/.agents/skills/thread-advance/SKILL.md`。
2. 再读取仓库内 `AGENTS.md`（如存在）、`CLAUDE.md`（如存在）、`{thread_dir / "memory.md"}`、`{thread_dir / "interrupt.md"}`。
3. 只推进 **一个 bounded round**。不要在同一次执行里串多轮。
4. 如果遇到 dirty worktree、dirty interrupt、pending proposal、合同越界、验证失败、需要新的人类事实边界，必须立刻停下，不要硬推。
5. 若本轮成功推进，按当前线程惯例完成验证、回写 baton，并提交本轮结果。
6. 当前运行是无人值守模式。除非合同明确要求人类介入，否则不要向用户发问；应把阻塞清楚写进线程停点。

目标：
- 推进 `{thread_id}` 的当前 `NextStepContract` 恰好一轮。
- 最终只用简洁文字说明：
  - 本轮是否成功 advanced
  - 为什么停止
  - 若产生提交，给出提交 hash
"""


def build_codex_command(
    codex_bin: str,
    workdir: Path,
    model: str,
    sandbox: str,
    use_search: bool,
    last_message_path: Path,
    extra_configs: list[str],
) -> list[str]:
    cmd = [
        codex_bin,
        "exec",
        "--cd", str(workdir),
        "-m", model,
        "--color", "never",
        "--output-last-message", str(last_message_path),
        "--json",
    ]
    for config in extra_configs:
        cmd.extend(["-c", config])
    if sandbox == "dangerous":
        cmd.append("--dangerously-bypass-approvals-and-sandbox")
    else:
        cmd.extend(["-s", "workspace-write"])
    if use_search:
        cmd.append("--search")
    cmd.append("-")
    return cmd


def write_metadata(path: Path, payload: dict) -> None:
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def merge_metadata(path: Path, payload: dict) -> None:
    current = json.loads(path.read_text(encoding="utf-8"))
    current.update(payload)
    write_metadata(path, current)


def execute_round(
    *,
    round_index: int,
    thread_id: str,
    workdir: Path,
    codex_bin: str,
    model: str,
    sandbox: str,
    use_search: bool,
    extra_configs: list[str],
    session_dir: Path,
    dry_run: bool,
) -> RoundResult:
    thread_dir = workdir / "threads" / thread_id
    head_before = head_sha(workdir)
    snapshot_before = read_thread_snapshot(thread_dir)
    prompt = build_prompt(thread_id, workdir)

    round_dir = session_dir / f"round-{round_index:03d}"
    round_dir.mkdir(parents=True, exist_ok=True)
    prompt_path = round_dir / "prompt.txt"
    output_path = round_dir / "output.jsonl"
    last_message_path = round_dir / "last-message.txt"
    metadata_path = round_dir / "meta.json"
    prompt_path.write_text(prompt, encoding="utf-8")

    cmd = build_codex_command(
        codex_bin=codex_bin,
        workdir=workdir,
        model=model,
        sandbox=sandbox,
        use_search=use_search,
        last_message_path=last_message_path,
        extra_configs=extra_configs,
    )

    if dry_run:
        if not output_path.exists():
            output_path.write_text("", encoding="utf-8")
        if not last_message_path.exists():
            last_message_path.write_text("", encoding="utf-8")
        metadata = {
            "round": round_index, "started_at": utc_now(), "finished_at": utc_now(),
            "dry_run": True, "cmd": cmd, "head_before": head_before,
            "head_after": head_before, "changed_head": False,
            "status_after": worktree_status(workdir),
        }
        write_metadata(metadata_path, metadata)
        return RoundResult(
            round_index=round_index, returncode=0, head_before=head_before,
            head_after=head_before, commit_subject_after=head_subject(workdir),
            status_after=worktree_status(workdir), changed_head=False,
            prompt_path=prompt_path, output_path=output_path,
            last_message_path=last_message_path, metadata_path=metadata_path,
            snapshot_before=snapshot_before, snapshot_after=snapshot_before,
            contract_changed=False, run_id_changed=False,
            stop_reason="dry_run", should_continue=False,
        )

    started_at = utc_now()
    with output_path.open("w", encoding="utf-8") as output_file:
        completed = subprocess.run(
            cmd, cwd=workdir, input=prompt, text=True,
            stdout=output_file, stderr=subprocess.STDOUT, check=False,
        )
    finished_at = utc_now()

    head_after = head_sha(workdir)
    status_after = worktree_status(workdir)
    changed_head = head_after != head_before
    subject_after = head_subject(workdir)
    snapshot_after = read_thread_snapshot(thread_dir)
    contract_changed = snapshot_before.contract_id != snapshot_after.contract_id
    run_id_changed = snapshot_before.run_id != snapshot_after.run_id

    metadata = {
        "round": round_index, "started_at": started_at, "finished_at": finished_at,
        "cmd": cmd, "returncode": completed.returncode,
        "head_before": head_before, "head_after": head_after,
        "changed_head": changed_head, "commit_subject_after": subject_after,
        "status_after": status_after,
        "snapshot_before": snapshot_before.__dict__,
        "snapshot_after": snapshot_after.__dict__,
        "contract_changed": contract_changed, "run_id_changed": run_id_changed,
    }
    write_metadata(metadata_path, metadata)

    return RoundResult(
        round_index=round_index, returncode=completed.returncode,
        head_before=head_before, head_after=head_after,
        commit_subject_after=subject_after, status_after=status_after,
        changed_head=changed_head, prompt_path=prompt_path,
        output_path=output_path, last_message_path=last_message_path,
        metadata_path=metadata_path, snapshot_before=snapshot_before,
        snapshot_after=snapshot_after, contract_changed=contract_changed,
        run_id_changed=run_id_changed, stop_reason="unknown", should_continue=False,
    )


def print_round_summary(result: RoundResult) -> None:
    summary = {
        "round": result.round_index,
        "returncode": result.returncode,
        "changed_head": result.changed_head,
        "contract_changed": result.contract_changed,
        "run_id_changed": result.run_id_changed,
        "head_before": result.head_before[:7],
        "head_after": result.head_after[:7],
        "commit_subject_after": result.commit_subject_after,
        "status_after": result.status_after,
        "outcome_status": result.snapshot_after.outcome_status,
        "contract_id_before": result.snapshot_before.contract_id,
        "contract_id_after": result.snapshot_after.contract_id,
        "contract_status_after": result.snapshot_after.contract_status,
        "contract_objective_after": result.snapshot_after.contract_objective,
        "stop_reason": result.stop_reason,
        "should_continue": result.should_continue,
        "escalate_to_human": result.snapshot_after.escalate_to_human,
        "stopped_because": result.snapshot_after.stopped_because,
        "prompt": str(result.prompt_path),
        "output": str(result.output_path),
        "last_message": str(result.last_message_path),
        "meta": str(result.metadata_path),
    }
    print(json.dumps(summary, ensure_ascii=False))


def normalize_signal(value: str) -> str:
    return value.strip().lower()


def extract_max_number(text: str) -> int | None:
    numbers = [int(m.group(0)) for m in re.finditer(r"\d+", text)]
    return max(numbers) if numbers else None


def matches_any_pattern(text: str, patterns: list[re.Pattern[str]]) -> bool:
    return any(p.search(text) for p in patterns)


def classify_round(
    result: RoundResult,
    *,
    continue_on_human_escalation: bool,
    continue_on_blocked: bool,
    continue_on_done: bool,
    max_contract_number: int | None,
    forbidden_contract_patterns: list[re.Pattern[str]],
) -> RoundResult:
    if result.stop_reason == "dry_run":
        return result

    escalate = normalize_signal(result.snapshot_after.escalate_to_human)
    outcome = normalize_signal(result.snapshot_after.outcome_status)
    contract_text = " | ".join(
        filter(None, [result.snapshot_after.contract_objective, result.snapshot_after.next_step])
    )
    contract_max_number = extract_max_number(contract_text)

    stop_reason = "advanced"
    should_continue = True

    if result.returncode != 0:
        stop_reason = "codex_exec_failed"
        should_continue = False
    elif result.status_after:
        stop_reason = "dirty_worktree_after_round"
        should_continue = False
    elif not result.changed_head:
        stop_reason = "no_new_commit"
        should_continue = False
    elif not result.run_id_changed:
        stop_reason = "interrupt_run_id_unchanged"
        should_continue = False
    elif (
        max_contract_number is not None
        and contract_max_number is not None
        and contract_max_number > max_contract_number
    ):
        stop_reason = "contract_number_ceiling_exceeded"
        should_continue = False
    elif contract_text and matches_any_pattern(contract_text, forbidden_contract_patterns):
        stop_reason = "contract_pattern_blocked"
        should_continue = False
    elif escalate and escalate != "none" and not continue_on_human_escalation:
        stop_reason = "human_escalation"
        should_continue = False
    elif outcome == "blocked" and not continue_on_blocked:
        stop_reason = "blocked"
        should_continue = False
    elif outcome == "done" and not continue_on_done:
        stop_reason = "done"
        should_continue = False
    elif outcome == "noop":
        stop_reason = "noop"
        should_continue = False
    elif outcome and outcome != "advanced":
        stop_reason = f"outcome_{outcome}"
        should_continue = False

    result.stop_reason = stop_reason
    result.should_continue = should_continue
    return result


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Run a thread in repeated single-round codex exec sessions. "
            "Includes pre-flight checks: gitignore, dirty interrupt reset, "
            "and codex --search version detection."
        )
    )
    parser.add_argument("thread_id", help="Thread directory name under threads/")
    parser.add_argument("--workdir", default=".", help="Repository root (default: .)")
    parser.add_argument("--max-rounds", type=int, default=20)
    parser.add_argument("--sleep-seconds", type=float, default=2.0)
    parser.add_argument("--codex-bin", default="codex")
    parser.add_argument("--model", default="gpt-5.4")
    parser.add_argument(
        "--config", action="append", default=[],
        help="Extra codex -c key=value overrides, repeatable",
    )
    parser.add_argument(
        "--search", action="store_true",
        help="Enable codex web search (auto-skipped if codex version doesn't support it)",
    )
    parser.add_argument(
        "--sandbox", choices=["dangerous", "workspace-write"], default="dangerous",
        help="Sandbox mode (default: dangerous)",
    )
    parser.add_argument("--log-root", default=str(DEFAULT_LOG_ROOT))
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--allow-dirty-start", action="store_true")
    parser.add_argument(
        "--auto-reset-interrupt", action="store_true",
        help="Reset a dirty interrupt.md left by a failed bootstrap round",
    )
    parser.add_argument("--continue-on-human-escalation", action="store_true")
    parser.add_argument("--continue-on-blocked", action="store_true")
    parser.add_argument("--continue-on-done", action="store_true")
    parser.add_argument("--max-contract-number", type=int)
    parser.add_argument(
        "--forbid-contract-pattern", action="append", default=[],
        help="Stop if contract objective/next-step matches this regex (repeatable)",
    )
    args = parser.parse_args()

    forbidden_contract_patterns: list[re.Pattern[str]] = []
    for pattern in args.forbid_contract_pattern:
        try:
            forbidden_contract_patterns.append(re.compile(pattern))
        except re.error as exc:
            raise RunnerError(f"invalid --forbid-contract-pattern {pattern!r}: {exc}") from exc

    workdir = Path(args.workdir).resolve()
    if not (workdir / ".git").exists():
        raise RunnerError(f"{workdir} is not a git repository root")

    thread_dir = workdir / "threads" / args.thread_id
    if not thread_dir.exists():
        raise RunnerError(f"thread directory not found: {thread_dir}")
    for fname in ("memory.md", "interrupt.md"):
        if not (thread_dir / fname).exists():
            raise RunnerError(f"missing {fname}: {thread_dir / fname}")

    # Pre-flight: gitignore
    if not args.dry_run:
        ensure_runs_gitignored(workdir)

    # Pre-flight: reset dirty interrupt from failed bootstrap
    if args.auto_reset_interrupt and not args.dry_run:
        auto_reset_interrupt(workdir, args.thread_id)

    # Pre-flight: clean start check
    if not args.dry_run and not args.allow_dirty_start:
        ensure_clean_start(workdir, args.thread_id)

    # Detect --search support
    use_search = False
    if args.search:
        if detect_search_support(args.codex_bin):
            use_search = True
            print("pre-flight: --search enabled (supported by codex version)", file=sys.stderr)
        else:
            print(
                "pre-flight: --search requested but not supported by this codex version; skipping",
                file=sys.stderr,
            )

    session_dir = (
        workdir
        / args.log_root
        / args.thread_id
        / datetime.now().strftime("%Y%m%d-%H%M%S")
    )
    session_dir.mkdir(parents=True, exist_ok=True)

    successful_rounds = 0

    for round_index in range(1, args.max_rounds + 1):
        result = execute_round(
            round_index=round_index,
            thread_id=args.thread_id,
            workdir=workdir,
            codex_bin=args.codex_bin,
            model=args.model,
            sandbox=args.sandbox,
            use_search=use_search,
            extra_configs=args.config,
            session_dir=session_dir,
            dry_run=args.dry_run,
        )
        result = classify_round(
            result,
            continue_on_human_escalation=args.continue_on_human_escalation,
            continue_on_blocked=args.continue_on_blocked,
            continue_on_done=args.continue_on_done,
            max_contract_number=args.max_contract_number,
            forbidden_contract_patterns=forbidden_contract_patterns,
        )
        merge_metadata(
            result.metadata_path,
            {
                "stop_reason": result.stop_reason,
                "should_continue": result.should_continue,
                "summary": {
                    "outcome_status": result.snapshot_after.outcome_status,
                    "stopped_because": result.snapshot_after.stopped_because,
                    "next_step": result.snapshot_after.next_step,
                    "escalate_to_human": result.snapshot_after.escalate_to_human,
                    "contract_id_before": result.snapshot_before.contract_id,
                    "contract_id_after": result.snapshot_after.contract_id,
                    "contract_changed": result.contract_changed,
                    "run_id_before": result.snapshot_before.run_id,
                    "run_id_after": result.snapshot_after.run_id,
                    "run_id_changed": result.run_id_changed,
                },
            },
        )
        print_round_summary(result)

        if args.dry_run:
            return 0

        if result.changed_head:
            expected_prefix = f"thread({args.thread_id}):"
            if not result.commit_subject_after.startswith(expected_prefix):
                print(
                    "latest commit subject does not match expected thread prefix; stopping",
                    file=sys.stderr,
                )
                return 3

        if not result.should_continue:
            print(
                f"round {round_index} stopping with reason={result.stop_reason}",
                file=sys.stderr,
            )
            if result.returncode != 0:
                return result.returncode
            if result.stop_reason == "dirty_worktree_after_round":
                return 2
            if result.stop_reason == "interrupt_run_id_unchanged":
                return 4
            return 0

        successful_rounds += 1
        if round_index < args.max_rounds:
            time.sleep(args.sleep_seconds)

    print(
        f"reached max rounds ({args.max_rounds}) after {successful_rounds} successful rounds",
        file=sys.stderr,
    )
    return 0


if __name__ == "__main__":
    try:
        raise SystemExit(main())
    except RunnerError as exc:
        print(f"error: {exc}", file=sys.stderr)
        raise SystemExit(1)
