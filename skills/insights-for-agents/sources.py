#!/usr/bin/env python3
"""Agent session source adapters —— 自动发现本机有哪些 coding agent 的会话数据。

每个 agent 把会话存成自己的格式,但分析需要统一视图。本模块把它们抹平成:

  meta   —— 统一 schema 的 session 元信息(见 SESSION_FIELDS)
  distill—— 统一轨迹格式(**USER** / **AGENT** / `--- <<中断>>`),下游全部复用

新增一个 agent 只需实现一个 Source 子类并注册,其余流水线不动。
不要在下游脚本里写 `if source == "codex"` —— 差异全部收敛在这里。
"""
import collections
import datetime
import glob
import json
import os
import pathlib
import re
import sqlite3
import urllib.parse

HOME = pathlib.Path.home()
USER_CAP = 2000      # 用户原话保留上限(最强信号,给足)
AGENT_CAP = 400      # agent 回复只需知道它在干什么

SESSION_FIELDS = (
    "session_id", "source", "project_path", "start_time_ms", "duration_minutes",
    "model", "reasoning_effort", "user_message_count", "assistant_message_count",
    "user_interruptions", "tool_counts", "first_prompt", "detail_path", "title",
)


def _ms(iso):
    try:
        return int(datetime.datetime.fromisoformat(
            (iso or "").replace("Z", "+00:00")).timestamp() * 1000)
    except Exception:
        return 0


def render(sid, source, header, turns, errs=()):
    """统一轨迹渲染。所有 source 必须走这里,保证下游看到同一种文本。"""
    L = [f"# {source} session {sid}", ""]
    for k, v in header.items():
        L.append(f"- {k}: {v}")
    L += ["", "## 对话轨迹(用户原话完整,agent 回复截断)", ""]
    for role, ts, text in turns:
        if role.startswith("<<"):
            L.append(f"--- {role} {ts}".rstrip())
        else:
            L.append(f"**{role}** [{ts}]")
            L.append((text or "").strip())
            L.append("")
    if errs:
        L.append("## 工具错误样例")
        L += [f"- {e}" for e in errs]
    return "\n".join(L)


class Source:
    name = "?"
    root = None
    # 该 source 能真实提供的指标。未列出的字段一律为 None(表示"无此维度"),
    # 绝不能填 0 —— 把"不支持"当成"零"会让跨 agent 对照得出假结论。
    caps = frozenset()

    def supports(self, metric):
        return metric in self.caps

    def available(self):
        return self.root is not None and pathlib.Path(self.root).exists()

    def list_sessions(self, project=None, since_ms=0):
        raise NotImplementedError

    def distill(self, meta):
        raise NotImplementedError

    @staticmethod
    def _keep(meta, project, since_ms):
        if project and project not in (meta.get("project_path") or ""):
            return False
        if since_ms and (meta.get("start_time_ms") or 0) < since_ms:
            return False
        return True


# --------------------------------------------------------------------------
class ClaudeSource(Source):
    """Claude Code: 每个 session 一个 transcript jsonl,目录名即项目路径。"""
    name = "claude"
    root = HOME / ".claude" / "projects"
    caps = frozenset({"interruptions", "tools", "duration", "messages", "model"})
    INTERRUPT = "[Request interrupted by user]"

    def _text(self, content):
        if isinstance(content, str):
            return content, False
        if not isinstance(content, list):
            return "", False
        texts, only_tool = [], True
        for b in content:
            if not isinstance(b, dict):
                continue
            if b.get("type") == "text":
                texts.append(b.get("text") or "")
                only_tool = False
            elif b.get("type") not in ("tool_result", "tool_use", "thinking", "image"):
                only_tool = False
        return "\n".join(t for t in texts if t), only_tool

    def _scan(self, path, want_turns=False):
        st = collections.Counter()
        tools = collections.Counter()
        turns, errs = [], []
        cwd = model = None
        first = last = None
        first_prompt = ""
        for line in open(path, encoding="utf-8", errors="replace"):
            try:
                o = json.loads(line)
            except ValueError:
                continue
            ts = o.get("timestamp")
            if ts:
                first = first or ts
                last = ts
            cwd = cwd or o.get("cwd")
            msg = o.get("message") or {}
            model = model or msg.get("model")
            kind = o.get("type")
            short = (ts or "")[:19]
            if kind == "user":
                text, only_tool = self._text(msg.get("content"))
                if only_tool or not text.strip():
                    continue
                if self.INTERRUPT in text:
                    st["interrupt"] += 1
                    if want_turns:
                        turns.append(("<<中断>>", short, ""))
                    text = text.replace(self.INTERRUPT, "").strip()
                    if not text:
                        continue
                st["user"] += 1
                first_prompt = first_prompt or text[:400]
                if want_turns:
                    turns.append(("USER", short, text[:USER_CAP]))
            elif kind == "assistant":
                c = msg.get("content")
                if isinstance(c, list):
                    for b in c:
                        if isinstance(b, dict) and b.get("type") == "tool_use":
                            tools[b.get("name") or "?"] += 1
                text, _ = self._text(c)
                if text.strip():
                    if self.INTERRUPT in text:
                        st["interrupt"] += 1
                        if want_turns:
                            turns.append(("<<中断>>", short, ""))
                    else:
                        st["agent"] += 1
                        if want_turns:
                            turns.append(("AGENT", short, text[:AGENT_CAP]))
            elif kind == "system" and len(errs) < 12:
                t = (o.get("content") or "")[:240]
                if "error" in t.lower() or "failed" in t.lower():
                    errs.append(t.replace("\n", " "))
        return st, tools, turns, errs, cwd, model, first, last, first_prompt

    def list_sessions(self, project=None, since_ms=0):
        out = []
        for f in glob.glob(str(self.root / "*" / "*.jsonl")):
            st, tools, _, _, cwd, model, first, last, fp = self._scan(f)
            cwd = cwd or os.path.basename(os.path.dirname(f)).replace("-", "/")
            m = {
                "session_id": os.path.basename(f)[:-6], "source": self.name,
                "project_path": cwd, "start_time_ms": _ms(first),
                "duration_minutes": round(max(0, _ms(last) - _ms(first)) / 60000),
                "model": model, "reasoning_effort": None,
                "user_message_count": st["user"],
                "assistant_message_count": st["agent"],
                "user_interruptions": st["interrupt"],
                "tool_counts": dict(tools.most_common()),
                "first_prompt": fp, "detail_path": f, "title": "",
            }
            if self._keep(m, project, since_ms):
                out.append(m)
        return out

    def distill(self, meta):
        st, tools, turns, errs, cwd, model, *_ = self._scan(
            meta["detail_path"], want_turns=True)
        return render(meta["session_id"], self.name, {
            "cwd": f"`{cwd}`", "model": model,
            "统计": f"用户消息 {st['user']} / agent 消息 {st['agent']} / 中断 {st['interrupt']}",
            "工具": dict(tools.most_common(8)),
        }, turns, errs)


# --------------------------------------------------------------------------
class CodexSource(Source):
    """Codex: threads 表做索引,rollout jsonl 是逐事件明细(单文件可达数百 MB)。"""
    name = "codex"
    root = HOME / ".codex"
    caps = frozenset({"interruptions", "tools", "duration", "messages",
                      "model", "effort", "compaction"})
    DB = HOME / ".codex" / "state_5.sqlite"
    USER_CONTEXT_PREFIXES = (
        "# AGENTS.md instructions\n", "<environment_context>",
        "<codex_internal_context", "<external_codex_apps_",
        "Side conversation boundary.\n",
    )

    def available(self):
        return self.DB.exists()

    def list_sessions(self, project=None, since_ms=0):
        con = connect_ro(self.DB)
        rows = con.execute(
            "select id, rollout_path, cwd, title, model, reasoning_effort,"
            " first_user_message, created_at_ms, updated_at_ms from threads"
        ).fetchall()
        con.close()
        out = []
        for r in rows:
            m = {
                "session_id": r["id"], "source": self.name,
                "project_path": r["cwd"] or "",
                "start_time_ms": r["created_at_ms"] or 0,
                "duration_minutes": round(max(
                    0, (r["updated_at_ms"] or 0) - (r["created_at_ms"] or 0)) / 60000),
                "model": r["model"], "reasoning_effort": r["reasoning_effort"],
                # 索引阶段不扫 rollout(单文件可达数百 MB)。未知一律 None,
                # 填 0 会让 profile() 把 317 个 session 误判成"消息数完全同质"。
                "user_message_count": None, "assistant_message_count": None,
                "user_interruptions": None, "tool_counts": {},
                "first_prompt": (r["first_user_message"] or "")[:400],
                "detail_path": r["rollout_path"] or "", "title": r["title"] or "",
            }
            if self._keep(m, project, since_ms):
                out.append(m)
        return out

    def _walk(self, path, want_turns=False):
        st = collections.Counter()
        tools = collections.Counter()
        turns, errs = [], []
        pending = []

        def flush_dialogue():
            # Some rollouts store each message both as an event and a response item.
            legacy = collections.Counter(
                (role, body.strip()) for role, _, body, source in pending if source == "event_msg"
            )
            for role, ts, body, source in pending:
                key = (role, body.strip())
                if source == "response_item" and legacy[key]:
                    legacy[key] -= 1
                    continue
                st["user" if role == "USER" else "agent"] += 1
                if want_turns:
                    cap = USER_CAP if role == "USER" else AGENT_CAP
                    turns.append((role, ts, body[:cap]))
            pending.clear()

        for line in open(path, encoding="utf-8", errors="replace"):
            try:
                o = json.loads(line)
            except ValueError:
                continue
            p = o.get("payload") or {}
            pt = p.get("type")
            short = (o.get("timestamp") or "")[:19]
            if o.get("type") == "event_msg":
                if pt in ("user_message", "agent_message"):
                    role = "USER" if pt == "user_message" else "AGENT"
                    pending.append((role, short, _plain(p.get("message")), "event_msg"))
                elif pt == "task_started":
                    flush_dialogue()
                elif pt == "turn_aborted":
                    flush_dialogue()
                    st["interrupt"] += 1
                    if want_turns:
                        turns.append(("<<中断>>", short, ""))
                elif pt == "context_compacted":
                    flush_dialogue()
                    st["compact"] += 1
                    if want_turns:
                        turns.append(("<<上下文压缩>>", short, ""))
                elif pt == "task_complete":
                    flush_dialogue()
                    if want_turns:
                        turns.append(("<<turn 结束>>", short, ""))
            elif o.get("type") == "response_item":
                if pt == "message" and p.get("role") in ("user", "assistant"):
                    is_user = p["role"] == "user"
                    block_type = "input_text" if is_user else "output_text"
                    body = "\n".join(
                        block["text"] for block in p.get("content") or []
                        if isinstance(block, dict) and block.get("type") == block_type
                        and isinstance(block.get("text"), str)
                        and not (is_user and block["text"].lstrip().startswith(self.USER_CONTEXT_PREFIXES))
                    )
                    if body.strip():
                        pending.append(("USER" if is_user else "AGENT", short, body, "response_item"))
                elif pt in ("function_call", "custom_tool_call"):
                    tools[p.get("name") or "?"] += 1
                elif pt in ("function_call_output", "custom_tool_call_output") and len(errs) < 12:
                    out = p.get("output")
                    if isinstance(out, dict):
                        out = out.get("content") or ""
                    if isinstance(out, str) and any(
                            k in out[:240].lower() for k in ("error", "failed", "traceback")):
                        errs.append(out[:240].replace("\n", " "))
        flush_dialogue()
        return st, tools, turns, errs

    def distill(self, meta):
        st, tools, turns, errs = self._walk(meta["detail_path"], want_turns=True)
        return render(meta["session_id"], self.name, {
            "cwd": f"`{meta['project_path']}`",
            "model": f"{meta.get('model')} / effort: {meta.get('reasoning_effort')}",
            "统计": f"用户消息 {st['user']} / agent 消息 {st['agent']}"
                    f" / 中断 {st['interrupt']} / 压缩 {st['compact']}",
            "工具": dict(tools.most_common(8)),
        }, turns, errs)


# --------------------------------------------------------------------------
class GrokSource(Source):
    """Grok: sqlite 做全文索引,明细在 <urlencode(cwd)>/<sid>/chat_history.jsonl。"""
    name = "grok"
    root = HOME / ".grok" / "sessions"
    # 实测 events.jsonl 里没有任何 abort/cancel/interrupt 事件 -> 不支持中断维度
    caps = frozenset({"tools", "duration", "messages", "model", "effort"})
    DB = HOME / ".grok" / "sessions" / "session_search.sqlite"

    def available(self):
        return self.DB.exists()

    def _span(self, detail):
        """events.jsonl 才有时间戳;chat_history.jsonl 没有。"""
        ev = pathlib.Path(detail).with_name("events.jsonl")
        if not ev.exists():
            return 0, 0
        first = last = None
        for line in open(ev, encoding="utf-8", errors="replace"):
            try:
                o = json.loads(line)
            except ValueError:
                continue
            t = o.get("timestamp")
            if t:
                first = first or t
                last = t
        return _ms(first), _ms(last)

    def _detail(self, cwd, sid):
        enc = urllib.parse.quote(cwd, safe="")
        p = self.root / enc / sid / "chat_history.jsonl"
        if p.exists():
            return str(p)
        hits = glob.glob(str(self.root / "*" / sid / "chat_history.jsonl"))
        return hits[0] if hits else ""

    def _walk(self, path, want_turns=False):
        st = collections.Counter()
        tools = collections.Counter()
        turns, errs = [], []
        model = effort = None
        for line in open(path, encoding="utf-8", errors="replace"):
            try:
                o = json.loads(line)
            except ValueError:
                continue
            t = o.get("type")
            if t == "user":
                text = _plain(o.get("content"))
                if not text.strip():
                    continue
                st["user"] += 1
                if want_turns:
                    turns.append(("USER", "", text[:USER_CAP]))
            elif t == "assistant":
                model = model or o.get("model_id")
                effort = effort or o.get("reasoning_effort")
                for tc in (o.get("tool_calls") or []):
                    tools[tc.get("name") or "?"] += 1
                text = _plain(o.get("content"))
                if text.strip():
                    st["agent"] += 1
                    if want_turns:
                        turns.append(("AGENT", "", text[:AGENT_CAP]))
            elif t == "tool_result" and len(errs) < 12:
                text = _plain(o.get("content"))[:240]
                if any(k in text.lower() for k in ("error", "failed", "traceback")):
                    errs.append(text.replace("\n", " "))
        return st, tools, turns, errs, model, effort

    def list_sessions(self, project=None, since_ms=0):
        con = connect_ro(self.DB)
        rows = con.execute(
            "select session_id, cwd, updated_at, title from session_docs").fetchall()
        con.close()
        out = []
        for r in rows:
            detail = self._detail(r["cwd"] or "", r["session_id"])
            m = {
                "session_id": r["session_id"], "source": self.name,
                "project_path": r["cwd"] or "",
                "start_time_ms": (r["updated_at"] or 0) * 1000,
                "duration_minutes": 0, "model": None, "reasoning_effort": None,
                "user_message_count": 0, "assistant_message_count": 0,
                "user_interruptions": None, "tool_counts": {},
                "first_prompt": "", "detail_path": detail,
                "title": r["title"] or "",
            }
            if not detail or not self._keep(m, project, since_ms):
                continue
            st, tools, _, _, model, effort = self._walk(detail)
            t0, t1 = self._span(detail)
            m.update(user_message_count=st["user"], assistant_message_count=st["agent"],
                     tool_counts=dict(tools.most_common()), model=model,
                     reasoning_effort=effort,
                     start_time_ms=t0 or m["start_time_ms"],
                     duration_minutes=round(max(0, t1 - t0) / 60000))
            out.append(m)
        return out

    def distill(self, meta):
        st, tools, turns, errs, model, effort = self._walk(
            meta["detail_path"], want_turns=True)
        return render(meta["session_id"], self.name, {
            "cwd": f"`{meta['project_path']}`",
            "model": f"{model} / effort: {effort}",
            "title": meta.get("title"),
            "统计": f"用户消息 {st['user']} / agent 消息 {st['agent']}",
            "工具": dict(tools.most_common(8)),
        }, turns, errs)


# --------------------------------------------------------------------------
class PiSource(Source):
    """Pi: ~/.pi/agent/sessions/<编码 cwd>/<ISO时间>_<session_id>.jsonl

    行类型:session(cwd/id/时间)、message(role+content blocks)、
    model_change(provider/modelId)、thinking_level_change(thinkingLevel ≈ effort)。
    中断信号在实测样本中未出现,故 caps 不含 interruptions —— 有数据再补,不臆测。
    """
    name = "pi"
    root = HOME / ".pi" / "agent" / "sessions"
    caps = frozenset({"duration", "messages", "model", "effort"})

    def available(self):
        return self.root.exists() and any(self.root.rglob("*.jsonl"))

    def _walk(self, path, want_turns=False):
        st = collections.Counter()
        tools = collections.Counter()
        turns, errs = [], []
        cwd = model = effort = None
        first = last = None
        first_prompt = ""
        for line in open(path, encoding="utf-8", errors="replace"):
            try:
                o = json.loads(line)
            except ValueError:
                continue
            t = o.get("type")
            ts = o.get("timestamp")
            if ts:
                first = first or ts
                last = ts
            short = (ts or "")[:19]
            if t == "session":
                cwd = cwd or o.get("cwd")
            elif t == "model_change":
                model = f"{o.get('provider')}/{o.get('modelId')}"
            elif t == "thinking_level_change":
                effort = o.get("thinkingLevel")
            elif t == "message":
                m = o.get("message") or {}
                role = m.get("role")
                text = _plain(m.get("content"))
                for b in (m.get("content") or []):
                    if isinstance(b, dict) and b.get("type") in ("tool_use", "tool_call"):
                        tools[b.get("name") or "?"] += 1
                if not text.strip():
                    continue
                if role == "user":
                    st["user"] += 1
                    first_prompt = first_prompt or text[:400]
                    if want_turns:
                        turns.append(("USER", short, text[:USER_CAP]))
                elif role == "assistant":
                    st["agent"] += 1
                    if want_turns:
                        turns.append(("AGENT", short, text[:AGENT_CAP]))
        return st, tools, turns, errs, cwd, model, effort, first, last, first_prompt

    def list_sessions(self, project=None, since_ms=0):
        out = []
        for f in glob.glob(str(self.root / "*" / "*.jsonl")):
            st, tools, _, _, cwd, model, effort, first, last, fp = self._walk(f)
            base = os.path.basename(f)[:-6]
            sid = base.split("_", 1)[1] if "_" in base else base
            m = {
                "session_id": sid, "source": self.name,
                "project_path": cwd or "", "start_time_ms": _ms(first),
                "duration_minutes": round(max(0, _ms(last) - _ms(first)) / 60000),
                "model": model, "reasoning_effort": effort,
                "user_message_count": st["user"],
                "assistant_message_count": st["agent"],
                "user_interruptions": None,      # 该 source 无此维度
                "tool_counts": dict(tools.most_common()),
                "first_prompt": fp, "detail_path": f, "title": "",
            }
            if self._keep(m, project, since_ms):
                out.append(m)
        return out

    def distill(self, meta):
        st, tools, turns, errs, cwd, model, effort, *_ = self._walk(
            meta["detail_path"], want_turns=True)
        return render(meta["session_id"], self.name, {
            "cwd": f"`{cwd}`", "model": f"{model} / thinking: {effort}",
            "统计": f"用户消息 {st['user']} / agent 消息 {st['agent']}",
            "工具": dict(tools.most_common(8)),
        }, turns, errs)


# --------------------------------------------------------------------------
class AgySource(Source):
    """Agy CLI: history is an incomplete index; brain logs hold readable steps.

    Do not decode private protobuf DB blobs or resume a live conversation.
    Unknown index metrics stay None; timestamps/counts are read during distillation.
    """
    name = "agy"
    root = HOME / ".gemini" / "antigravity-cli"
    caps = frozenset({"duration", "messages", "tools"})

    @staticmethod
    def _jsonl(path):
        if not path.is_file():
            return
        with path.open(encoding="utf-8", errors="replace") as f:
            for line in f:
                try:
                    value = json.loads(line)
                except ValueError:
                    continue  # an active writer may leave a partial final line
                if isinstance(value, dict):
                    yield value

    def _history(self):
        return self._jsonl(self.root / "history.jsonl")

    def _logs(self, sid):
        return self.root / "brain" / sid / ".system_generated" / "logs"

    @staticmethod
    def _files(logs):
        # Full export includes compacted history. Never concatenate both exports.
        for name in ("transcript_full.jsonl", "transcript.jsonl"):
            path = logs / name
            if path.is_file() and path.stat().st_size:
                return [path]
        return sorted((logs / "chunks" / "transcript").glob("*.jsonl"))

    def available(self):
        return (self.root / "history.jsonl").is_file() or any(
            (self.root / "brain").glob("*/.system_generated/logs"))

    def list_sessions(self, project=None, since_ms=0):
        indexed = collections.defaultdict(list)
        for row in self._history():
            sid = row.get("conversationId")
            if isinstance(sid, str) and re.fullmatch(r"[a-zA-Z0-9-]+", sid):
                indexed[sid].append(row)
        for logs in (self.root / "brain").glob("*/.system_generated/logs"):
            indexed.setdefault(logs.parent.parent.name, [])
        out = []
        for sid, rows in sorted(indexed.items()):
            logs = self._logs(sid)
            files = self._files(logs)
            stamps = [r["timestamp"] for r in rows
                      if isinstance(r.get("timestamp"), (int, float))]
            # history can omit the first turn; do not call its first row session start.
            if since_ms and stamps and max(stamps) < since_ms:
                continue
            cwd = next((r.get("workspace") for r in reversed(rows)
                        if r.get("workspace")), "")
            if project and project not in cwd:
                continue
            m = dict.fromkeys(SESSION_FIELDS)
            m.update(session_id=sid, source=self.name, project_path=cwd,
                     detail_path=str(logs) if files else None, title="",
                     first_prompt="", index_last_input_ms=max(stamps) if stamps else None,
                     index_note="history index is partial; metrics require distillation")
            out.append(m)
        return out

    @staticmethod
    def _user_text(content):
        match = re.search(r"<USER_REQUEST>\s*(.*?)\s*</USER_REQUEST>",
                          content, flags=re.S)
        if match:
            return match.group(1)
        return re.split(r"<(?:ADDITIONAL_METADATA|USER_SETTINGS_CHANGE)>", content)[0].strip()

    def _walk(self, meta):
        rows = {}
        for path in self._files(pathlib.Path(meta["detail_path"])):
            for row in self._jsonl(path):
                # Chunk boundary copies/updates describe the same step.
                key = row.get("step_index")
                if key is not None:
                    rows[key] = row
        turns, stamps = [], []
        tools = collections.Counter()
        st = collections.Counter()
        for row in rows.values():
            ts = row.get("created_at") or ""
            if _ms(ts):
                stamps.append(_ms(ts))
            content = row.get("content")
            content = content if isinstance(content, str) else ""
            kind = row.get("type")
            if kind == "USER_INPUT" and row.get("source") == "USER_EXPLICIT":
                text = self._user_text(content)
                if text:
                    st["user"] += 1
                    turns.append(("USER", ts, text))
            elif kind == "PLANNER_RESPONSE":
                for call in row.get("tool_calls") or []:
                    if isinstance(call, dict):
                        tools[call.get("name") or "?"] += 1
                if content.strip():
                    st["agent"] += 1
                    turns.append(("AGENT", ts, content[:AGENT_CAP]))
            elif kind == "CHECKPOINT":
                st["compactions"] += 1
                turns.append(("<<上下文压缩>>", ts, ""))
            # GENERIC is tool output, thinking is private reasoning, SYSTEM_MESSAGE
            # includes subagent reports. None are human/assistant conversation.
            # ERROR_MESSAGE interruption is not evidence of a user abort.
        # /btw questions are absent from main transcript. Preserve indexed questions
        # as user evidence; do not invent responses or count UI slash commands.
        for row in self._history():
            text = row.get("display") or ""
            if (row.get("conversationId") == meta["session_id"]
                    and isinstance(text, str) and text.startswith("/btw ")):
                ts = datetime.datetime.fromtimestamp(
                    row["timestamp"] / 1000, datetime.timezone.utc).isoformat()
                if not any(role == "USER" and body in (text, text[5:])
                           and abs(_ms(t) - _ms(ts)) < 2000 for role, t, body in turns):
                    turns.append(("USER", ts, text))
                    st["user"] += 1
        turns.sort(key=lambda turn: _ms(turn[1]))
        duration = round((max(stamps) - min(stamps)) / 60000) if stamps else None
        return st, tools, turns, duration

    def distill(self, meta):
        if not meta.get("detail_path"):
            raise ValueError("Agy readable transcript is unavailable; history alone is incomplete")
        st, tools, turns, duration = self._walk(meta)
        return render(meta["session_id"], self.name, {
            "cwd": f"`{meta.get('project_path') or 'unknown'}`",
            "时长": f"{duration} min (transcript timestamp span, includes idle time)",
            "统计": f"用户消息 {st['user']} / agent 消息 {st['agent']} / 压缩 {st['compactions']}",
            "工具": dict(tools.most_common(8)),
            "数据边界": "中断/model/effort 未提供; /btw 仅索引中的问题，回答未导出; 工具输出不进入轨迹",
        }, turns)


def connect_ro(path):
    """只读打开 sqlite,兼容 WAL。

    WAL 模式下 `mode=ro` 需要能访问 -wal/-shm 旁文件;agent 刚 checkpoint 过
    或旁文件不可读时会直接报 "unable to open database file"(实测在 grok 上随机复现)。
    退到 immutable=1 可读,代价是假设文件此刻不变 —— 对只读分析可接受。
    """
    last = None
    for uri in (f"file:{path}?mode=ro", f"file:{path}?mode=ro&immutable=1"):
        try:
            con = sqlite3.connect(uri, uri=True, timeout=5)
            con.execute("select 1")
            con.row_factory = sqlite3.Row
            return con
        except sqlite3.Error as e:
            last = e
    raise last


def _plain(content):
    """把各家的 content(str / block list / dict)压成纯文本。"""
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts = []
        for b in content:
            if isinstance(b, dict):
                parts.append(b.get("text") or b.get("content") or "")
            elif isinstance(b, str):
                parts.append(b)
        return "\n".join(p for p in parts if p)
    if isinstance(content, dict):
        return content.get("text") or content.get("message") or ""
    return ""


ALL = (ClaudeSource, CodexSource, GrokSource, PiSource, AgySource)


def profile(metas):
    """判断一批 session 的数据性质:人类交互 还是 程序化批量调用。

    实测踩过:某 agent 的 183 个 session 全是 4 条消息 / 12 秒 / 标题清一色
    "Adversarial review ...",那是被编排脚本批量调用的审查 worker,不是人在用。
    把它和真人会话并列做摩擦分析会得出垃圾结论。

    判据全部机械:消息数高度同质 + 时长极短 + 无中断。不看标题语义。
    """
    if not metas:
        return {"n": 0, "verdict": "empty", "msg_mode": "-",
                "median_duration_min": 0, "has_interruptions": None}
    if len(metas) < 5:
        # 样本太小,同质性判据没有意义
        durs = sorted(m["duration_minutes"] for m in metas
                      if m.get("duration_minutes") is not None)
        return {"n": len(metas), "verdict": "insufficient_data",
                "msg_mode": f"仅 {len(metas)} 个样本",
                "median_duration_min": durs[len(durs) // 2] if durs else None,
                "has_interruptions": None}
    known = [m.get("user_message_count") for m in metas
             if m.get("user_message_count") is not None]
    durs = sorted(m["duration_minutes"] for m in metas
                      if m.get("duration_minutes") is not None)
    median_dur = durs[len(durs) // 2] if durs else None
    ints = [m.get("user_interruptions") for m in metas
            if m.get("user_interruptions") is not None]
    has_int = any(ints)

    homogeneous = None
    msg_desc = "未采集(索引阶段不扫明细)"
    if known:
        msgs = collections.Counter(known)
        mode_n, mode_c = msgs.most_common(1)[0]
        homogeneous = mode_c / len(known)
        msg_desc = f"{mode_n} 条 x {mode_c} 个 ({homogeneous:.0%})"

    if homogeneous is None or median_dur is None:
        # 判据不全:只有时长可用,只能给弱结论,不能假装确定
        verdict = "human" if median_dur is not None and median_dur > 1 else "unknown"
    elif homogeneous >= 0.8 and median_dur <= 1 and not has_int:
        verdict = "programmatic"
    elif homogeneous >= 0.6 and median_dur <= 1:
        verdict = "mostly_programmatic"
    else:
        verdict = "human"
    return {
        "n": len(metas), "verdict": verdict, "msg_mode": msg_desc,
        "median_duration_min": median_dur,
        "has_interruptions": has_int if ints else None,
    }


def discover(verbose=False):
    """返回本机实际有数据的 source 实例。"""
    found = []
    for cls in ALL:
        s = cls()
        ok = False
        try:
            ok = s.available()
        except Exception:
            ok = False
        if verbose:
            caps = ",".join(sorted(s.caps)) or "-"
            print(f"  {s.name:<8} {'✓' if ok else '—'}  {s.root}\n"
                  f"           指标: {caps}")
        if ok:
            found.append(s)
    return found


if __name__ == "__main__":
    import sys
    print("本机 agent 会话源:")
    srcs = discover(verbose=True)
    proj = sys.argv[1] if len(sys.argv) > 1 else None
    print()
    print(f"{'source':<8}{'session':>8}{'累计h':>8}{'性质':>20}   备注")
    for s in srcs:
        try:
            n = s.list_sessions(project=proj)
        except Exception as e:
            print(f"{s.name:<8} 列举失败 {e}")
            continue
        pf = profile(n)
        tot = sum(m["duration_minutes"] or 0 for m in n)
        note = f"消息数众数 {pf.get('msg_mode','-')}, 中位时长 {pf.get('median_duration_min','-')}min"
        print(f"{s.name:<8}{len(n):>8}{tot/60:>8.0f}{pf['verdict']:>20}   {note}")
    if proj:
        print(f"\n(project 过滤: {proj})")
    print("\nverdict=programmatic 的 source 不要并入人机摩擦分析,"
          "它们是被编排脚本批量调用的,里面没有人。")
