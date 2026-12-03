#!/usr/bin/env python3
"""insights-for-agents —— 跨 coding agent 的使用洞察流水线(机械层)。

一个入口管全部:发现 -> 采集 -> 选样 -> 蒸馏。语义层(facet)由 agent 读蒸馏文件产出,
校验与聚合见 analyze.py。

  python3 insights.py discover [--project X]
  python3 insights.py collect  --project X [--since YYYY-MM-DD] [--source a,b]
  python3 insights.py select   [--budget 70]
  python3 insights.py distill  [--limit N]
  python3 insights.py status

数据落在 $AGENT_INSIGHTS_HOME(默认 ~/.agent-insights),与任何单一 agent 的目录解耦,
这样 claude / codex / grok 里跑同一个 skill 共享同一份结果。
"""
import argparse
import collections
import datetime
import json
import os
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import sources as S  # noqa: E402

HOME = pathlib.Path(os.environ.get(
    "AGENT_INSIGHTS_HOME", pathlib.Path.home() / ".agent-insights"))
META = HOME / "meta"
DIST = HOME / "distilled"
FACETS = HOME / "facets"
SELECTION = HOME / "selection.json"


def _since_ms(s):
    if not s:
        return 0
    return int(datetime.datetime.strptime(s, "%Y-%m-%d").replace(
        tzinfo=datetime.timezone.utc).timestamp() * 1000)


def cmd_discover(a):
    print("本机 agent 会话源:")
    srcs = S.discover(verbose=True)
    print()
    print(f"{'source':<8}{'session':>8}{'累计h':>8}{'性质':>22}   备注")
    for s in srcs:
        try:
            metas = s.list_sessions(project=a.project, since_ms=_since_ms(a.since))
        except Exception as e:
            print(f"{s.name:<8} 列举失败: {e}")
            continue
        pf = S.profile(metas)
        tot = sum(m["duration_minutes"] or 0 for m in metas)
        hours = f"{tot/60:.0f}" if all(m["duration_minutes"] is not None for m in metas) else "未知"
        median = f"{pf['median_duration_min']}min" if pf["median_duration_min"] is not None else "未知"
        print(f"{s.name:<8}{len(metas):>8}{hours:>8}{pf['verdict']:>22}"
              f"   消息众数 {pf['msg_mode']}, 中位 {median}")
    print("\nverdict=programmatic 的 source 里没有人,不要并入人机摩擦分析。")


def cmd_collect(a):
    want = set(a.source.split(",")) if a.source else None
    total = 0
    for s in S.discover():
        if want and s.name not in want:
            continue
        d = META / s.name
        d.mkdir(parents=True, exist_ok=True)
        try:
            metas = s.list_sessions(project=a.project, since_ms=_since_ms(a.since))
        except Exception as e:
            print(f"{s.name}: 采集失败 {e}")
            continue
        for m in metas:
            if a.session and m["session_id"] != a.session:
                continue
            (d / f"{m['session_id']}.json").write_text(
                json.dumps(m, ensure_ascii=False, indent=2), encoding="utf-8")
        metas = [m for m in metas if not a.session or m["session_id"] == a.session]
        pf = S.profile(metas)
        print(f"{s.name:<8} {len(metas):>4} 个 -> {d}   性质={pf['verdict']}")
        total += len(metas)
    print(f"共 {total} 个 session meta。programmatic 的 source 建议 select 时排除。")


def _load_meta(sources=None):
    out = []
    for d in sorted(META.glob("*")):
        if not d.is_dir() or (sources and d.name not in sources):
            continue
        for f in d.glob("*.json"):
            try:
                out.append(json.load(open(f)))
            except Exception:
                pass
    return out


def cmd_select(a):
    """按信噪比选样:中断过的全选(摩擦最强)+ 每个项目最长的 2 个 + 按时长补齐。"""
    want = set(a.source.split(",")) if a.source else None
    metas = _load_meta(want)
    live = [m for m in metas
            if (not a.session or m["session_id"] == a.session)
            and (m.get("duration_minutes") is None
                 or m["duration_minutes"] >= a.min_minutes)
            and (m.get("user_message_count") is None
                 or m["user_message_count"] >= 1)
            and os.path.exists(m.get("detail_path") or "")]
    picked, seen = [], set()

    def take(m, why):
        k = (m["source"], m["session_id"])
        if k in seen:
            return
        seen.add(k)
        picked.append({**m, "_selected_by": why})

    for m in sorted(live, key=lambda x: -(x.get("user_interruptions") or 0)):
        if m.get("user_interruptions"):
            take(m, "interrupted")
    by = collections.defaultdict(list)
    for m in live:
        by[(m["source"], m.get("project_path"))].append(m)
    for g in by.values():
        for m in sorted(g, key=lambda x: -(x.get("duration_minutes") or 0))[:2]:
            take(m, "project_coverage")
    for m in sorted(live, key=lambda x: -(x.get("duration_minutes") or 0)):
        if len(picked) >= a.budget:
            break
        take(m, "long_session")
    picked.sort(key=lambda m: -(m.get("duration_minutes") or 0))
    HOME.mkdir(parents=True, exist_ok=True)
    SELECTION.write_text(json.dumps({"sessions": picked}, ensure_ascii=False, indent=2),
                         encoding="utf-8")
    per = collections.Counter(m["source"] for m in picked)
    why = collections.Counter(m["_selected_by"] for m in picked)
    print(f"选中 {len(picked)} / 池子 {len(live)}(总 {len(metas)})")
    print(f"  按 source: {dict(per)}")
    print(f"  按原因  : {dict(why)}")
    print(f"  -> {SELECTION}")


def cmd_distill(a):
    sel = json.load(open(SELECTION))["sessions"]
    impl = {s.name: s for s in S.discover()}
    done = failed = 0
    for m in sel[:a.limit] if a.limit else sel:
        s = impl.get(m["source"])
        if not s:
            continue
        d = DIST / m["source"]
        d.mkdir(parents=True, exist_ok=True)
        out = d / f"{m['session_id']}.md"
        if out.exists() and not a.force:
            done += 1
            continue
        try:
            out.write_text(s.distill(m), encoding="utf-8")
            done += 1
        except Exception as e:
            failed += 1
            print(f"  {m['source']}/{m['session_id'][:8]} 蒸馏失败: {e}")
    size = sum(f.stat().st_size for f in DIST.rglob("*.md"))
    print(f"蒸馏 {done} 个(失败 {failed}) -> {DIST}  共 {size/1e6:.1f} MB")
    for d in sorted(DIST.glob("*")):
        if d.is_dir():
            fs = list(d.glob("*.md"))
            if fs:
                sz = sorted(f.stat().st_size for f in fs)
                print(f"  {d.name:<8} {len(fs):>3} 个  中位 {sz[len(sz)//2]/1024:.0f}KB"
                      f"  最大 {sz[-1]/1024:.0f}KB")


def cmd_status(a):
    print(f"数据目录: {HOME}")
    for label, root, pat in (("meta", META, "*.json"),
                             ("distilled", DIST, "*.md"),
                             ("facets", FACETS, "*.json")):
        if not root.exists():
            print(f"  {label:<10} (空)")
            continue
        per = {d.name: len(list(d.glob(pat))) for d in sorted(root.glob("*")) if d.is_dir()}
        print(f"  {label:<10} {sum(per.values()):>4}  {per}")
    if SELECTION.exists():
        n = len(json.load(open(SELECTION))["sessions"])
        print(f"  selection  {n:>4}")


def main():
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = ap.add_subparsers(dest="cmd", required=True)
    for name, fn in (("discover", cmd_discover), ("collect", cmd_collect),
                     ("select", cmd_select), ("distill", cmd_distill),
                     ("status", cmd_status)):
        p = sub.add_parser(name)
        p.set_defaults(fn=fn)
        if name in ("discover", "collect"):
            p.add_argument("--project")
            p.add_argument("--since")
        if name in ("collect", "select"):
            p.add_argument("--source", help="逗号分隔,如 claude,codex,agy")
            p.add_argument("--session", help="仅采集或选择指定 session ID")
        if name == "select":
            p.add_argument("--budget", type=int, default=70)
            p.add_argument("--min-minutes", type=int, default=3)
        if name == "distill":
            p.add_argument("--limit", type=int)
            p.add_argument("--force", action="store_true")
    a = ap.parse_args()
    a.fn(a)


if __name__ == "__main__":
    main()
