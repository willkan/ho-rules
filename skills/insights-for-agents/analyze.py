#!/usr/bin/env python3
"""insights-for-agents —— 语义层的机械校验与跨 agent 聚合。

  python3 analyze.py verify              证伪 facet 引用:quote 必须在原文的 USER 段落里
  python3 analyze.py aborts              区分"编辑重发"与"真实打断"
  python3 analyze.py compare [--since D] 跨 source 聚合对照

三条纪律固化在这里:
  1. LLM 的每条 friction 都要能被机械证伪,证不了就不能进报告。
  2. 中断信号必须先分类,原始计数会把中断率虚报一倍。
  3. 只有同一 judge 口径产出的 facet 才能比 outcome/满意度;friction 形状才跨口径稳健。
"""
import argparse
import collections
import datetime
import json
import os
import pathlib
import re
import unicodedata

HOME = pathlib.Path(os.environ.get(
    "AGENT_INSIGHTS_HOME", pathlib.Path.home() / ".agent-insights"))
META, DIST, FACETS = HOME / "meta", HOME / "distilled", HOME / "facets"

# 引号/括号类标点:agent 转述时经常吞掉,不能作为"编造"的判据
PUNCT = re.compile(r"[\s‘’“”「」『』"
                   r"—–`\"'()（）【】·]+")
REQ = {"session_id", "underlying_goal", "goal_categories", "outcome",
       "user_satisfaction_counts", "friction_counts", "friction_detail",
       "friction_evidence", "primary_success", "session_type", "brief_summary"}


def norm(s):
    return PUNCT.sub("", unicodedata.normalize("NFKC", s or ""))


def user_text(md):
    """只取 USER 段落。匹配全文会让 agent 引用 agent 自己的话也算通过。"""
    blocks, cur = [], None
    for line in md.splitlines():
        if line.startswith("**USER**"):
            if cur is not None:          # 连发两条 USER 时不能丢掉前一条
                blocks.append("\n".join(cur))
            cur = []
        elif line.startswith("**AGENT**") or line.startswith("--- <<"):
            if cur is not None:
                blocks.append("\n".join(cur))
                cur = None
        elif cur is not None:
            cur.append(line)
    if cur is not None:
        blocks.append("\n".join(cur))
    return norm("\n".join(blocks))


def _pairs():
    """(facet dict, 对应蒸馏文本) —— 按 source/session_id 配对。"""
    for fdir in sorted(FACETS.glob("*")):
        if not fdir.is_dir():
            continue
        for f in sorted(fdir.glob("*.json")):
            sid = f.stem
            md = DIST / fdir.name / f"{sid}.md"
            try:
                d = json.load(open(f))
            except Exception as e:
                yield fdir.name, sid, None, None, f"JSON 损坏: {e}"
                continue
            text = md.read_text(encoding="utf-8", errors="replace") if md.exists() else None
            yield fdir.name, sid, d, text, None


def cmd_verify(a):
    tot = hit = 0
    miss, bad, noev = [], [], 0
    n = 0
    for src, sid, d, text, err in _pairs():
        if err:
            bad.append((src, sid, err))
            continue
        n += 1
        if set(d) != REQ:
            bad.append((src, sid, f"字段偏差 +{set(d)-REQ} -{REQ-set(d)}"))
        if (d.get("friction_counts") or {}) and not (d.get("friction_evidence") or []):
            noev += 1
        if text is None:
            continue
        hay = user_text(text)
        for e in (d.get("friction_evidence") or []):
            q = norm(e.get("user_quote", ""))
            if len(q) < 4:
                continue
            tot += 1
            if q[:14] and q[:14] in hay:
                hit += 1
            else:
                miss.append((src, sid, e.get("friction_type"),
                             (e.get("user_quote") or "")[:60]))
    print(f"facet {n} 份,引用 {tot} 条,命中 {hit},落空 {len(miss)}"
          + (f"  命中率 {hit/tot:.0%}" if tot else ""))
    print(f"有 friction 但无 evidence: {noev}")
    if bad:
        print(f"\nschema/解析问题 {len(bad)}:")
        for s, i, r in bad[:8]:
            print(f"  {s}/{i[:8]}: {r}")
    if miss:
        print(f"\n落空引用(需打回重做,不得进报告):")
        for s, i, t, q in miss[:10]:
            print(f"  {s}/{i[:8]} {t}: {q}")


def _parse_turns(md):
    seq, cur, role = [], [], None
    for line in md.splitlines():
        if line.startswith("**USER**"):
            if role == "USER":
                seq.append(("USER", "\n".join(cur)))
            role, cur = "USER", []
        elif line.startswith("**AGENT**"):
            if role == "USER":
                seq.append(("USER", "\n".join(cur)))
            role, cur = "AGENT", []
        elif line.startswith("--- <<中断>>"):
            if role == "USER":
                seq.append(("USER", "\n".join(cur)))
                role, cur = None, []
            seq.append(("ABORT", ""))
        elif role:
            cur.append(line)
    if role == "USER":
        seq.append(("USER", "\n".join(cur)))
    return seq


def cmd_aborts(a):
    """中断 != 打断。实测某 agent 51% 的中断只是用户在改自己刚发的话。"""
    per = collections.defaultdict(lambda: [0, 0, 0])
    for d in sorted(DIST.glob("*")):
        if not d.is_dir():
            continue
        for f in d.glob("*.md"):
            seq = _parse_turns(f.read_text(encoding="utf-8", errors="replace"))
            for i, (k, _) in enumerate(seq):
                if k != "ABORT":
                    continue
                prev = next((t for kk, t in reversed(seq[:i]) if kk == "USER"), None)
                nxt = next((t for kk, t in seq[i+1:] if kk == "USER"), None)
                if prev is None or nxt is None:
                    per[d.name][2] += 1
                    continue
                x, y = norm(prev), norm(nxt)
                if not x or not y:
                    per[d.name][2] += 1
                    continue
                cp = 0
                for c1, c2 in zip(x, y):
                    if c1 != c2:
                        break
                    cp += 1
                if cp >= 12 or cp / max(len(x), len(y)) >= 0.55:
                    per[d.name][0] += 1      # 后一条是前一条的修订版
                else:
                    per[d.name][1] += 1      # 内容变了 = 真在叫停
    print(f"{'source':<8}{'中断总数':>10}{'编辑重发':>12}{'真实打断':>12}{'待定':>8}")
    for k, (e, r, o) in sorted(per.items()):
        t = e + r + o
        print(f"{k:<8}{t:>10}{e:>8} ({e/max(t,1):>3.0%}){r:>8} ({r/max(t,1):>3.0%}){o:>8}")
    print("\n报告里的中断率必须用「真实打断」,原始计数会虚报。")


OUTCOME_MAP = {"fully_achieved": "achieved", "mostly_achieved": "achieved",
               "achieved": "achieved", "partially_achieved": "partially_achieved",
               "not_achieved": "not_achieved", "unclear_from_transcript": "unclear",
               "unclear": "unclear"}
FRICTION_MAP = {
    "over_engineering": "excessive_changes", "scope_creep": "excessive_changes",
    "scenario_driven_overengineering": "excessive_changes",
    "over_engineering_risk_flagged_by_user": "excessive_changes",
    "premature_completion_claim": "incorrect_claims",
    "unverified_completion_claim": "incorrect_claims",
    "false_success_closure": "incorrect_claims",
    "misunderstanding_requiring_correction": "misunderstood_request",
    "incomplete_investigation": "incomplete_verification",
    "verification_gap": "incomplete_verification",
    "verification_avoidance": "incomplete_verification",
    "context_loss_long_session": "context_loss",
    "wrong_root_cause_attribution": "wrong_approach",
    "wrong_target_directory": "wrong_target_location",
    "wrong_target_directory_location": "wrong_target_location",
    "wrong_target_binding": "wrong_target_location",
    "process_overreach": "process_overhead",
    "excessive_verification_overhead": "process_overhead",
}


def cmd_compare(a):
    since = 0
    if a.since:
        since = int(datetime.datetime.strptime(a.since, "%Y-%m-%d").replace(
            tzinfo=datetime.timezone.utc).timestamp() * 1000)
    home_prefix = str(pathlib.Path.home()) + "/"
    rolls = {}
    for src, sid, d, text, err in _pairs():
        if err or d is None:
            continue
        mf = META / src / f"{sid}.json"
        m = json.load(open(mf)) if mf.exists() else {}
        if since and (m.get("start_time_ms") or 0) < since:
            continue
        if not a.keep_automated:
            p = m.get("project_path") or ""
            if p and not p.startswith(home_prefix):
                continue          # 临时目录里跑的是探针,不是人
        r = rolls.setdefault(src, {"n": 0, "outcome": collections.Counter(),
                                   "fr": collections.Counter(), "raw": collections.Counter(),
                                   "sat": collections.Counter(),
                                   "stype": collections.Counter(), "wf": 0})
        r["n"] += 1
        r["outcome"][OUTCOME_MAP.get(d.get("outcome"), "unclear")] += 1
        fc = d.get("friction_counts") or {}
        if fc:
            r["wf"] += 1
        for k, v in fc.items():
            r["raw"][k] += v
            r["fr"][FRICTION_MAP.get(k, k)] += v
        for k, v in (d.get("user_satisfaction_counts") or {}).items():
            r["sat"][{"frustrated": "dissatisfied", "happy": "satisfied"}.get(k, k)] += v
        r["stype"][d.get("session_type")] += 1

    if not rolls:
        print("没有可比对的 facet。先跑 collect/select/distill,再让 agent 产出 facet。")
        return
    names = sorted(rolls)
    print(f"窗口: {a.since or '全期'}   source: {', '.join(names)}"
          f"   自动化: {'保留' if a.keep_automated else '已剔除'}\n")
    print("=== outcome ===")
    for k in names:
        r = rolls[k]
        t = sum(r["outcome"].values()) or 1
        print(f"  {k:<8} n={r['n']:<4} " + "  ".join(
            f"{x} {v}({v/t:.0%})" for x, v in r["outcome"].most_common()))
    print("\n=== satisfaction ===")
    for k in names:
        r = rolls[k]
        t = sum(r["sat"].values()) or 1
        print(f"  {k:<8} " + "  ".join(
            f"{x} {v}({v/t:.0%})" for x, v in r["sat"].most_common()))
    print("\n=== friction(归并后) ===")
    keys = [x for x, _ in sum((rolls[k]["fr"] for k in names),
                              collections.Counter()).most_common(14)]
    print(f"  {'类型':<32}" + "".join(f"{k:>16}" for k in names))
    for x in keys:
        row = f"  {x:<32}"
        for k in names:
            v = rolls[k]["fr"][x]
            t = sum(rolls[k]["fr"].values()) or 1
            row += f"{v:>8} ({v/t:>3.0%})"
        print(row)
    print("\n  有摩擦 session: " + " | ".join(
        f"{k} {rolls[k]['wf']}/{rolls[k]['n']}={rolls[k]['wf']/max(rolls[k]['n'],1):.0%}"
        for k in names))
    print("\n=== session_type ===")
    for k in names:
        print(f"  {k:<8} {dict(rolls[k]['stype'].most_common())}")
    print("\n注意:outcome/satisfaction 只在两侧 facet 由同一 prompt 产出时可比"
          "(实测不同 judge 的 outcome 一致率仅 36%);friction 形状跨口径稳健。")


def main():
    ap = argparse.ArgumentParser()
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, fn in (("verify", cmd_verify), ("aborts", cmd_aborts),
                     ("compare", cmd_compare)):
        p = sub.add_parser(name)
        p.set_defaults(fn=fn)
        if name == "compare":
            p.add_argument("--since")
            p.add_argument("--keep-automated", action="store_true")
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
