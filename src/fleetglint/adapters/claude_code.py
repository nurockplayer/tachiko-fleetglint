"""Claude Code transcript importer (docs/architecture.md §6.2). Metadata only."""
import json
import os
import stat
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path

from .base import ScanResult, short_hostname
from fleetglint.projects import ProjectCache, project_from_path

_CHUNK = 1 << 20
_MAX_SESSIONS = 5000
_MAX_MODELS = 16


def _timestamp(value):
    """Parse a timestamp for ordering, keeping the writer's string in records."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _count(value):
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        return value
    return 0


def _is_placeholder(model):
    return model.startswith("<") and model.endswith(">")


def _project(cwd, *, _repo_name=None):
    return project_from_path(cwd, _repo_name=_repo_name)


def _consume_stream(stream, on_line):
    """Feed complete lines to `on_line`; return the number of bytes consumed."""
    pending = b""
    consumed = 0
    while True:
        chunk = stream.read(_CHUNK)
        if not chunk:
            return consumed
        parts = (pending + chunk).split(b"\n")
        pending = parts.pop()
        for raw in parts:
            on_line(raw)
            consumed += len(raw) + 1


@dataclass
class _Agg:
    """Everything a record needs, accumulated one line at a time."""

    entries: int = 0
    started: str | None = None
    started_dt: datetime | None = None
    last: str | None = None
    last_dt: datetime | None = None
    cwd: str | None = None
    title: str | None = None
    model: str | None = None
    models: list[str] = field(default_factory=list)
    usage_by_message: dict[str, tuple[int, int, int, int]] = field(default_factory=dict)
    other_input_tokens: int = 0
    other_cached_tokens: int = 0
    other_cache_creation_tokens: int = 0
    other_output_tokens: int = 0
    usage_seen: bool = False
    session_ids: set[str] = field(default_factory=set)

    def add(self, obj):
        self.entries += 1
        ts = _timestamp(obj.get("timestamp"))
        if ts is not None:
            if self.started_dt is None or ts < self.started_dt:
                self.started_dt, self.started = ts, obj["timestamp"]
            if self.last_dt is None or ts > self.last_dt:
                self.last_dt, self.last = ts, obj["timestamp"]
        cwd = obj.get("cwd")
        if isinstance(cwd, str):
            self.cwd = cwd
        session_id = obj.get("sessionId")
        if isinstance(session_id, str):
            self.session_ids.add(session_id)
        if obj.get("type") == "ai-title":
            title = obj.get("aiTitle")
            if isinstance(title, str):
                self.title = title
        if obj.get("type") == "assistant":
            self._add_assistant(obj.get("message"))

    def _add_assistant(self, message):
        if not isinstance(message, dict):
            return
        model = message.get("model")
        if isinstance(model, str) and not _is_placeholder(model):
            self.model = model
            if model not in self.models and len(self.models) < _MAX_MODELS:
                self.models.append(model)
        usage = message.get("usage")
        if not isinstance(usage, dict):
            return
        counts = (
            _count(usage.get("input_tokens")),
            _count(usage.get("cache_read_input_tokens")),
            _count(usage.get("cache_creation_input_tokens")),
            _count(usage.get("output_tokens")),
        )
        self.usage_seen = True
        message_id = message.get("id")
        if isinstance(message_id, str):
            # Later content-block entries of one message carry its updated totals.
            self.usage_by_message[message_id] = counts
        else:
            self.other_input_tokens += counts[0]
            self.other_cached_tokens += counts[1]
            self.other_cache_creation_tokens += counts[2]
            self.other_output_tokens += counts[3]

    def usage_totals(self):
        """Sum the last-seen usage of every message id plus id-less entries."""
        totals = [self.other_input_tokens, self.other_cached_tokens,
                  self.other_cache_creation_tokens, self.other_output_tokens]
        for counts in self.usage_by_message.values():
            for index, value in enumerate(counts):
                totals[index] += value
        return totals


@dataclass
class _FileState:
    inode: int
    size: int = 0
    mtime_ns: int = 0
    complete_mtime_ns: int = 0
    offset: int = 0
    errors: int = 0
    agg: _Agg = field(default_factory=_Agg)


def _scandir(path):
    try:
        with os.scandir(path) as entries:
            return list(entries)
    except OSError:
        return []


def _is_dir(path):
    try:
        return stat.S_ISDIR(os.stat(path, follow_symlinks=False).st_mode)
    except OSError:
        return False


class ClaudeCodeAdapter:
    def __init__(self, projects_dir: Path, hostname=None):
        self.projects_dir = Path(projects_dir)
        self.hostname = hostname or short_hostname()
        self.source_id = f"claude-code@{self.hostname}"
        self.allowed_roots = []
        self._files: dict[Path, _FileState] = {}
        self._project = ProjectCache(_project)

    def available(self) -> bool:
        return self.projects_dir.is_dir()

    def scan(self, now: datetime) -> ScanResult:
        self._project.begin_scan()
        if not self.available():
            return ScanResult("unavailable", "projects directory not found", [])
        unreadable = 0
        without_time = 0
        mismatches = 0
        found = []
        record_paths = {}
        states = {}
        for path, parent in self._candidates():
            try:
                st = os.stat(path, follow_symlinks=False)
            except OSError:
                unreadable += 1
                continue
            prev = self._files.get(path)
            unchanged = (prev is not None and prev.inode == st.st_ino
                         and prev.size == st.st_size and prev.mtime_ns == st.st_mtime_ns)
            if unchanged:
                state = prev
            else:
                fresh = prev is None or prev.inode != st.st_ino or st.st_size < prev.offset
                state = _FileState(inode=st.st_ino) if fresh else prev
                offset = state.offset
                try:
                    state.errors += self._read_file(path, state)
                except OSError:
                    unreadable += 1
                    continue
                state.size = st.st_size
                state.mtime_ns = st.st_mtime_ns
                if state.offset > offset:
                    state.complete_mtime_ns = st.st_mtime_ns
            states[path] = state
            agg = state.agg
            if agg.last is None:
                without_time += 1
                continue
            stem = path.stem
            if parent is None and agg.session_ids and any(s != stem for s in agg.session_ids):
                mismatches += 1
            record = self._record(agg, stem, parent)
            record_paths[id(record)] = agg.cwd
            found.append((state.complete_mtime_ns, path, record))
        self._files = states
        unparseable = sum(state.errors for state in states.values())
        found.sort(key=lambda item: (item[0], item[1]), reverse=True)
        latest = {}
        for _, _, record in found:
            latest.setdefault(record["id"], record)
        cut = max(0, len(latest) - _MAX_SESSIONS)
        records = list(latest.values())[:_MAX_SESSIONS]
        return ScanResult("ok", _detail(unparseable, unreadable, without_time, mismatches, cut), records,
                          [(self._project(state.agg.cwd), state.agg.cwd) for state in states.values()
                           if self._project(state.agg.cwd)],
                          {(r["type"], r["id"]) for r in records if r.get("project")},
                          record_paths={(r["type"], r["id"]): record_paths[id(r)] for r in records
                                        if record_paths[id(r)] is not None})

    def _candidates(self):
        for project in _scandir(self.projects_dir):
            if not project.is_dir(follow_symlinks=False):
                continue
            for entry in _scandir(project.path):
                if entry.is_file(follow_symlinks=False) and entry.name.endswith(".jsonl"):
                    yield Path(entry.path), None
                elif entry.is_dir(follow_symlinks=False):
                    subagents = Path(entry.path) / "subagents"
                    if not _is_dir(subagents):
                        continue
                    for dirpath, dirnames, filenames in os.walk(subagents, followlinks=False):
                        dirnames[:] = [name for name in dirnames
                                       if not os.path.islink(os.path.join(dirpath, name))]
                        for name in filenames:
                            if not (name.startswith("agent-") and name.endswith(".jsonl")):
                                continue
                            path = Path(dirpath) / name
                            try:
                                mode = os.stat(path, follow_symlinks=False).st_mode
                            except OSError:
                                continue
                            if stat.S_ISREG(mode):
                                yield path, entry.name

    def _read_file(self, path, state):
        """Read new complete lines into `state`; return the unparseable count."""
        errors = 0

        def handle(raw):
            nonlocal errors
            try:
                obj = json.loads(raw.decode("utf-8"))
            except (UnicodeDecodeError, json.JSONDecodeError):
                errors += 1
                return
            if isinstance(obj, dict):
                state.agg.add(obj)
            else:
                errors += 1

        with open(path, "rb") as stream:
            stream.seek(state.offset)
            state.offset += _consume_stream(stream, handle)
        return errors

    def _record(self, agg, stem, parent):
        record = {
            "v": 1,
            "type": "session",
            "id": stem,
            "source_id": self.source_id,
            "updated_at": agg.last,
            "agent": "claude-code",
            "state": "unknown",
            "last_activity_at": agg.last,
            "entries": agg.entries,
        }
        if agg.started is not None:
            record["started_at"] = agg.started
        project = self._project(agg.cwd)
        if project:
            record["project"] = project
        if agg.title:
            record["title"] = agg.title[:200]
        if agg.model:
            record["model"] = agg.model
        if agg.models:
            record["models"] = list(agg.models)
        if agg.usage_seen:
            input_tokens, cached_tokens, cache_creation_tokens, output_tokens = agg.usage_totals()
            record["usage"] = {
                "basis": "measured",
                "input_tokens": input_tokens + cached_tokens + cache_creation_tokens,
                "cached_input_tokens": cached_tokens,
                "output_tokens": output_tokens,
            }
        if parent is not None:
            record["parent_session"] = {"type": "session", "id": parent}
        return record


def _detail(unparseable, unreadable, without_time, mismatches, cut):
    parts = []
    if unparseable:
        parts.append(f"{unparseable} unparseable line(s)")
    if unreadable:
        parts.append(f"{unreadable} unreadable file(s)")
    if without_time:
        parts.append(f"{without_time} transcript(s) without timestamps")
    if mismatches:
        parts.append(f"{mismatches} file(s) whose sessionId differs from the file name")
    if cut:
        parts.append(f"{cut} session(s) beyond the {_MAX_SESSIONS} cap")
    return "; ".join(parts) or None
