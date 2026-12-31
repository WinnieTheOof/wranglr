"""Bounded views of durable project records. No extra model calls or tool transcripts."""

from datetime import datetime
from heapq import nlargest
from pathlib import Path

from . import repo_config
from .state import Project, Turn

MAX_LOG = 32000
MAX_PINS = 12


def _short(text: str, limit: int) -> str:
    return text if len(text) <= limit else text[:limit - 1] + "…"


def _line(text: str, limit: int) -> str:
    line = " ".join(_short(text, limit).split())
    return "".join(ch for ch in line if ch.isprintable())


def context(project: Project, turn: Turn | None = None) -> dict:
    """Pinned facts and the latest milestones survive a chat-context restart."""
    data = {}
    notes = repo_config.effective_memory(project)
    if notes:
        data["memory"] = [_short(note, 256) for note in notes[-MAX_PINS:]]
    # Concurrent requests can finish out of order.
    finished = (t for t in reversed(project.turns)
                if t.ended and t.status in ("done", "partial") and t is not turn
                and not (turn and turn.id is not None and t.id == turn.id))
    milestones = nlargest(3, finished, key=lambda t: t.ended)
    if milestones:
        data["milestones"] = [dict(id=t.id, status=t.status, task=_line(t.request, 120),
                                   result=_line(t.reply, 280)) for t in reversed(milestones)]
    return data


def memory(project: Project) -> str:
    cfg = repo_config.load(project.path)
    lines: list[str] = []
    if cfg.memory:
        lines.append("Repository notes (.wranglr.toml)")
        lines.extend(f"  • {_line(note, 512)}" for note in cfg.memory)
        lines.append("")
    elif cfg.error:
        lines.append(cfg.error)
        lines.append("")
    lines.append("Pinned notes")
    lines.extend(f"{i}. {_line(note, 512)}" for i, note in enumerate(project.memory, 1))
    if not project.memory:
        lines.append("Use /remember to pin a decision or preference.")
    total_notes = len(repo_config.effective_memory(project))
    if total_notes > MAX_PINS:
        lines.append(f"The latest {MAX_PINS} notes go to the lead.")
    lines.extend(["", "Recent milestones"])
    milestones = context(project).get("milestones", [])
    for row in milestones:
        lines.append(f"#{row['id']}  {row['status']}  ·  {row['task']}\n    {row['result']}")
    if not milestones:
        lines.append("Completed work will appear here automatically.")
    return "\n".join(lines)


def recovery(turn: Turn) -> dict:
    """Snapshot outcomes for an explicit recovery, without inheriting approvals."""
    data = dict(id=turn.id, request=_short(turn.request, 2400), status=turn.status,
                reply=_short(turn.reply, 600), completed=[], failed=[], pending=[],
                steering=[_short(text, 400) for text in turn.steering[-6:]],
                clarifications=[{key: _short(msg.get(key, ""), 400) for key in ("question", "answer")}
                                for msg in turn.clarifications[-4:]],
                question=_short(turn.question, 500), review_report=_short(turn.review_report, 600))
    # The engine allows six assignments per turn. Side conversations and raw
    # tool events never enter a new provider's prompt.
    for job in turn.assignments[:6]:
        item = dict(title=_line(job.title, 80), provider=_line(job.provider, 24), role=job.role,
                    status=job.status, task=_short(job.task, 360), report=_short(job.result, 600))
        if job.worktree:
            item["worktree"] = _short(job.worktree, 1024)
        if job.report_file:
            item["report_file"] = _short(job.report_file, 1024)
        if job.specialist:
            item["specialist"] = _line(job.specialist, 64)
        key = {"done": "completed", "failed": "failed"}.get(job.status, "pending")
        data[key].append(item)
    return data


def _entry(turn: Turn) -> str:
    stamp = datetime.fromtimestamp(turn.started).strftime("%Y-%m-%d %H:%M")
    status = "interrupted" if turn.interrupted else turn.status
    lines = [f"#{turn.id}  {stamp}  ·  @{turn.lead}  ·  {status}", _line(turn.request, 500)]
    if turn.recovery.get("id"):
        lines.append(f"  Recovery of #{turn.recovery['id']}")
    for note in turn.steering[-6:]:
        lines.append("  Steering  ·  " + _line(note, 240))
    for pair in turn.clarifications[-4:]:
        lines.append("  Asked  ·  " + _line(pair.get("question", ""), 200))
        lines.append("  Answer  ·  " + _line(pair.get("answer", ""), 300))
    if turn.question:
        lines.append("  Open question  ·  " + _line(turn.question, 300))
    for job in turn.assignments[:6]:
        label = job.specialist or job.worker_name
        name = f"@{job.provider}/{label}" if label else f"@{job.provider}"
        lines.append(f"  {job.status}  ·  {name}  ·  {_line(job.title, 80)}")
        if job.result:
            lines.append("    " + _line(job.result, 400))
        if job.report_file:
            lines.append("    Full report  ·  " + _line(job.report_file, 1024))
        if job.worktree:
            lines.append("    Checkout  ·  " + _line(job.worktree, 1024))
    if turn.reply:
        lines.append("  Result  ·  " + _line(turn.reply, 720))
    if turn.review_report:
        lines.append("  Review  ·  " + _line(turn.review_report, 500))
    if turn.status in ("failed", "partial", "stopped"):
        lines.append(f"  Inspect partial changes before /recover #{turn.id}.")
    return "\n".join(lines)


def devlog(project: Project) -> str:
    """Show recent complete entries in launch order, even when jobs overlap."""
    pending = [_line(t.text, 160) for t in project.todos if not t.done][:12]
    tail = "Next steps\n" + "\n".join("  • " + text for text in pending) if pending else ""
    remaining = MAX_LOG - len(tail) - 80
    entries = []
    for turn in reversed(project.turns):
        text = _entry(turn)
        if len(text) + 2 > remaining:
            entries.append("Earlier entries omitted.")
            break
        entries.append(text)
        remaining -= len(text) + 2
    if not entries:
        entries.append("Project work will appear here automatically.")
    return "\n\n".join([*reversed(entries), tail]).rstrip()


def search(project: Project, query: str, limit: int = 25) -> str:
    """Case-insensitive multi-term search across memory, turns, steering, reviews, and reports."""
    terms = [part.lower() for part in query.split() if part.strip()]
    if not terms:
        raise ValueError("Usage: /search query")

    def matches(text: str) -> bool:
        low = text.lower()
        return all(term in low for term in terms)

    def snippet(text: str) -> str:
        clean = _line(text, 240)
        low = clean.lower()
        pos = min((low.find(t) for t in terms if t in low), default=0)
        if pos > 60:
            clean = "…" + clean[pos - 40:]
        return _short(clean, 180)

    hits: list[str] = []
    for idx, note in enumerate(repo_config.effective_memory(project), 1):
        if matches(note):
            hits.append(f"Memory #{idx}  ·  {snippet(note)}")

    for turn in reversed(project.turns):
        if len(hits) >= limit:
            break
        blob_parts = [
            turn.request,
            turn.reply,
            turn.question,
            turn.review_report,
            *turn.steering,
            *(f"{c.get('question', '')} {c.get('answer', '')}" for c in turn.clarifications),
            *(f"{j.title} {j.task} {j.result}" for j in turn.assignments),
        ]
        combined = "\n".join(p for p in blob_parts if p)
        if not matches(combined):
            continue
        stamp = datetime.fromtimestamp(turn.started).strftime("%Y-%m-%d %H:%M")
        status = "interrupted" if turn.interrupted else turn.status
        lines = [f"#{turn.id}  {stamp}  ·  @{turn.lead}  ·  {status}  ·  {_line(turn.request, 80)}"]
        for label, field in (
            ("Reply", turn.reply),
            ("Review", turn.review_report),
            ("Steering", " ; ".join(turn.steering)),
        ):
            if field and any(t in field.lower() for t in terms):
                lines.append(f"    {label}: {snippet(field)}")
        for job in turn.assignments:
            jtext = f"{job.title} {job.result}"
            if any(t in jtext.lower() for t in terms):
                lines.append(f"    @{job.provider} ({_line(job.title, 40)}): {snippet(job.result or job.task)}")
        hits.append("\n".join(lines))

    if not hits:
        return f"No matches for {query!r} in {project.name}."
    return f"Search results for {query!r} ({len(hits)})\n\n" + "\n\n".join(hits)


def export_markdown(project: Project, kind: str = "devlog", *,
                    stats_text: str = "", team_text: str = "") -> Path:
    """Export project devlog, memory, or stats to <project>/.wranglr/<kind>.md."""
    kind = (kind or "devlog").strip().lower()
    if kind not in ("devlog", "memory", "stats"):
        raise ValueError("Usage: /export [devlog|memory|stats]")
    root = project.path.resolve()
    if not root.is_dir():
        raise ValueError("Project directory does not exist.")
    out_dir = root / ".wranglr"
    if out_dir.is_symlink():
        raise ValueError("Refusing to write through symlinked .wranglr directory.")
    out_dir.mkdir(exist_ok=True)
    out_path = out_dir / f"{kind}.md"
    if out_path.is_symlink():
        raise ValueError(f"Refusing to write through symlinked {out_path.name}.")

    stamp = datetime.now().strftime("%Y-%m-%d %H:%M")
    if kind == "memory":
        body = f"# {project.name} — Project Memory\n\n_Exported {stamp}_\n\n```text\n{memory(project)}\n```\n"
    elif kind == "stats":
        body = f"# {project.name} — Agent Usage\n\n_Exported {stamp}_\n\n```text\n{stats_text}\n```\n"
    else:
        sections = [
            f"# {project.name} — Wranglr Devlog\n\n_Exported {stamp}_",
            f"## Memory\n\n```text\n{memory(project)}\n```",
        ]
        if team_text:
            sections.append(f"## Specialists\n\n```text\n{team_text}\n```")
        if stats_text:
            sections.append(f"## Agent Usage\n\n```text\n{stats_text}\n```")
        sections.append(f"## Timeline\n\n```text\n{devlog(project)}\n```")
        body = "\n\n".join(sections) + "\n"
    out_path.write_text(body, encoding="utf-8")
    return out_path
