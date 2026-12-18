"""Append-only cursor message board with NFS-safe locking and atomic metadata."""

from __future__ import annotations

from contextlib import contextmanager
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any, Callable, Iterator

_MENTION_RE = re.compile(r"(?<![A-Za-z0-9_.\-/])@([A-Za-z0-9][A-Za-z0-9_-]*)")
AGENT_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")


def utc_now() -> str:
    """Return current UTC timestamp in ISO-8601 format ending in Z."""
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def atomic_write_text(path: Path, text: str) -> None:
    """Atomically write UTF-8 text via same-directory temp file + os.replace."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            tmp_path = Path(handle.name)
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except BaseException:
        if tmp_path is not None:
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def atomic_write_json(path: Path, data: Any) -> None:
    """Atomically write formatted JSON with trailing newline."""
    atomic_write_text(path, json.dumps(data, indent=2, ensure_ascii=False) + "\n")


@contextmanager
def dir_lock(
    lock_dir: Path,
    *,
    timeout: float = 10.0,
    stale_seconds: float = 30.0,
    poll: float = 0.02,
) -> Iterator[None]:
    """NFS-safe exclusive lock using atomic os.mkdir with stale-mtime recovery."""
    lock_path = Path(lock_dir)
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout
    while True:
        try:
            os.mkdir(lock_path)
            break
        except FileExistsError:
            try:
                age = time.time() - lock_path.stat().st_mtime
                if age > stale_seconds:
                    try:
                        os.rmdir(lock_path)
                        continue
                    except OSError:
                        pass
            except FileNotFoundError:
                continue
            if time.monotonic() >= deadline:
                raise TimeoutError(f"Timed out waiting for lock: {lock_path}")
            time.sleep(poll)
    try:
        yield
    finally:
        try:
            os.rmdir(lock_path)
        except OSError:
            pass


def load_meta(run_dir: Path) -> dict[str, Any]:
    """Load run metadata from meta.json."""
    return json.loads((Path(run_dir) / "meta.json").read_text(encoding="utf-8"))


def update_meta(run_dir: Path, mutator: Callable[[dict[str, Any]], Any]) -> dict[str, Any]:
    """Atomically load, mutate, and write meta.json under an NFS-safe dir lock."""
    rdir = Path(run_dir)
    with dir_lock(rdir / "meta.lock"):
        meta = load_meta(rdir)
        mutator(meta)
        meta["updated_at"] = utc_now()
        atomic_write_json(rdir / "meta.json", meta)
        return meta


def parse_mentions(body: str, sender: str = "") -> list[str]:
    """Extract deduplicated lowercase @mentions from body, ignoring self-mentions."""
    sender_low = sender.strip().lower()
    seen: set[str] = set()
    mentions: list[str] = []
    for match in _MENTION_RE.finditer(body):
        target = match.group(1).lower()
        if target == sender_low or target in seen:
            continue
        seen.add(target)
        mentions.append(target)
    return mentions


def matches_agent(post: dict[str, Any], agent: str) -> bool:
    """Return True if post addresses agent via @agent or @all (never self)."""
    agent_low = agent.strip().lower()
    if not agent_low:
        return False
    if str(post.get("from", "")).strip().lower() == agent_low:
        return False
    mentions = [str(m).lower() for m in post.get("mentions") or []]
    return agent_low in mentions or "all" in mentions


def read_posts(run_dir: Path) -> list[dict[str, Any]]:
    """Read all valid JSONL entries from board.jsonl."""
    path = Path(run_dir) / "board.jsonl"
    if not path.is_file():
        return []
    posts: list[dict[str, Any]] = []
    with path.open("r", encoding="utf-8") as handle:
        for line in handle:
            raw = line.strip()
            if not raw:
                continue
            try:
                item = json.loads(raw)
            except json.JSONDecodeError:
                continue
            if isinstance(item, dict) and isinstance(item.get("seq"), int):
                posts.append(item)
    return posts


def post_message(run_dir: Path, sender: str, body: str) -> dict[str, Any]:
    """Append a message to board.jsonl under NFS-safe lock and return the entry."""
    rdir = Path(run_dir)
    board_path = rdir / "board.jsonl"
    with dir_lock(rdir / "board.lock"):
        last_seq = 0
        if board_path.is_file():
            for post in read_posts(rdir):
                if post["seq"] > last_seq:
                    last_seq = post["seq"]
        entry = {
            "seq": last_seq + 1,
            "ts": utc_now(),
            "from": sender,
            "mentions": parse_mentions(body, sender),
            "body": body,
        }
        with board_path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(entry, ensure_ascii=False) + "\n")
            handle.flush()
            os.fsync(handle.fileno())
    return entry


def get_cursor(run_dir: Path, agent: str) -> int:
    """Return integer last-seen seq for agent (0 if unset)."""
    path = Path(run_dir) / "cursors" / agent
    if not path.is_file():
        return 0
    try:
        return int(path.read_text(encoding="utf-8").strip())
    except (OSError, ValueError):
        return 0


def set_cursor(run_dir: Path, agent: str, seq: int) -> int:
    """Atomically set cursors/<agent> to exact seq."""
    target = max(0, int(seq))
    atomic_write_text(Path(run_dir) / "cursors" / agent, f"{target}\n")
    return target


def advance_cursor(run_dir: Path, agent: str, seq: int) -> int:
    """Monotonically advance cursors/<agent> to max(current, seq)."""
    rdir = Path(run_dir)
    with dir_lock(rdir / "board.lock"):
        current = get_cursor(rdir, agent)
        target = max(current, int(seq))
        if target != current or not (rdir / "cursors" / agent).is_file():
            atomic_write_text(rdir / "cursors" / agent, f"{target}\n")
        return target


def unread_mentions(
    run_dir: Path,
    agent: str,
    *,
    after_seq: int | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int]:
    """Return (matched_mentions, skipped_unmentioned, batch_max_seq) after cursor."""
    cursor = get_cursor(run_dir, agent) if after_seq is None else after_seq
    agent_low = agent.strip().lower()
    unseen = [p for p in read_posts(run_dir) if p["seq"] > cursor]
    matched: list[dict[str, Any]] = []
    skipped: list[dict[str, Any]] = []
    for post in unseen:
        if matches_agent(post, agent_low):
            matched.append(post)
        elif str(post.get("from", "")).strip().lower() != agent_low:
            skipped.append(post)
    batch_max = max((p["seq"] for p in unseen), default=cursor)
    return matched, skipped, batch_max


def skipped_hint(skipped: list[dict[str, Any]]) -> str:
    """Format concise skipped-range hint, e.g. '(12 unmentioned posts #3..#14)'."""
    if not skipped:
        return ""
    if len(skipped) == 1:
        return f"(1 unmentioned post #{skipped[0]['seq']})"
    return f"({len(skipped)} unmentioned posts #{skipped[0]['seq']}..#{skipped[-1]['seq']})"


def format_post(post: dict[str, Any]) -> str:
    """Format a single board post concisely for terminal/agent consumption."""
    ts = str(post.get("ts", ""))
    short_ts = ts[11:] if len(ts) >= 19 and "T" in ts else ts
    header = f"#{post['seq']} [{post.get('from', '?')}]"
    if short_ts:
        header += f" {short_ts}"
    body = str(post.get("body", ""))
    if "\n" in body:
        return f"{header}:\n{body}"
    return f"{header}: {body}"


def format_posts(
    posts: list[dict[str, Any]],
    skipped: list[dict[str, Any]] | None = None,
) -> str:
    """Format posts plus optional skipped-range hint."""
    lines = [format_post(p) for p in posts]
    if skipped:
        lines.append(skipped_hint(skipped))
    return "\n".join(lines)


def wait_for_posts(
    run_dir: Path,
    agent: str,
    *,
    any_post: bool = False,
    timeout: float | None = None,
    poll_interval: float = 0.2,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], int, str]:
    """Block from cursors/<agent> until matching posts arrive, timeout, or run ends.

    Returns (matched, skipped, batch_max, reason) where reason is one of:
    'matched', 'timeout', or the terminal run status ('done'|'stopped'|'failed').
    """
    rdir = Path(run_dir)
    cursor = get_cursor(rdir, agent)
    agent_low = agent.strip().lower()
    deadline = None if timeout is None else (time.monotonic() + max(0.0, timeout))

    while True:
        posts = read_posts(rdir)
        unseen = [p for p in posts if p["seq"] > cursor]
        if any_post:
            matched = [p for p in unseen if str(p.get("from", "")).strip().lower() != agent_low]
            skipped: list[dict[str, Any]] = []
        else:
            matched = [p for p in unseen if matches_agent(p, agent_low)]
            skipped = [
                p
                for p in unseen
                if not matches_agent(p, agent_low)
                and str(p.get("from", "")).strip().lower() != agent_low
            ]
        batch_max = max((p["seq"] for p in unseen), default=cursor)
        if matched:
            return matched, skipped, batch_max, "matched"

        try:
            status = str(load_meta(rdir).get("status", ""))
            if status in ("done", "stopped", "failed"):
                return [], skipped, batch_max, status
        except (OSError, ValueError):
            pass

        if deadline is not None and time.monotonic() >= deadline:
            return [], skipped, batch_max, "timeout"
        time.sleep(poll_interval)
