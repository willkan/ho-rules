---
name: insights-for-agents
description: 生成跨 coding agent(Claude Code / Codex / Grok / Pi / Agy 等)的使用洞察报告 —— 自动发现本机装了哪些 agent、各自有多少会话,再做语义分析与同期对照。回答"我在哪个 agent 上干什么、哪边更费劲、摩擦谱有什么不同"。当用户要求分析 agent 使用情况、跨工具对照、session 复盘,或问自己的协作习惯时使用。不依赖任何单一 agent 的内置命令,在 Claude / Codex / Grok 里都能跑。
---

# 跨 agent 使用洞察

**交付物是语义洞察,不是统计表。** 机械层是流水线的输入,不是产出——只报数字而不回答
"为什么在某个 agent 上更费劲"等于没做这个 skill。

脚本正式源位于 `ho-rules` 仓库的 `skills/insights-for-agents/`，由 `ho-rules install-skills --all` 统一软链到 `~/.agents/skills/insights-for-agents/` 等各端技能目录。
数据落在 `$AGENT_INSIGHTS_HOME`(默认 `~/.agent-insights`),与任何单一 agent 解耦,
在哪个 agent 里跑都共享同一份结果。报告默认中文。

## 支持哪些 agent

不要硬编码 agent 列表,先跑发现:

```bash
S=~/.agents/skills/insights-for-agents
python3 "$S/insights.py" discover --project <关键词>
```

它会报告每个 source 的**能力矩阵**和**数据性质**。新增一个 agent 只需在 `sources.py` 里
实现一个 `Source` 子类并注册,下游全部不动。**不要在下游脚本里写 `if source == "codex"`。**

已实现的 source 与各自的数据落点:

| source | 索引 | 明细 | 特有指标 |
|---|---|---|---|
| claude | 无(扫目录) | `~/.claude/projects/*/*.jsonl` | — |
| codex | `~/.codex/state_5.sqlite` 的 `threads` | `~/.codex/sessions/**/rollout-*.jsonl`(单文件可达 283MB) | `reasoning_effort`、上下文压缩 |
| grok | `~/.grok/sessions/session_search.sqlite` | `<urlencode(cwd)>/<sid>/chat_history.jsonl`,时间戳只在同目录 `events.jsonl` | `reasoning_effort` |
| pi | 目录 | `~/.pi/agent/sessions/` | — |
| agy | `~/.gemini/antigravity-cli/history.jsonl` + brain 目录 | `brain/<id>/.system_generated/logs/transcript_full.jsonl`，其次 `transcript.jsonl`，最后分块日志 | 工具、消息、时间跨度在蒸馏时计算；中断/model/effort 未提供 |

两条不变量:

1. **`caps` 没声明的指标一律 `None`,绝不填 0。** 把"不支持"当成"零"会让跨 agent 对照
   得出假结论(grok 实测没有任何 abort 事件,填 0 就会显示"从不打断")。
2. **索引阶段不扫明细。** codex 的 `user_message_count` 在索引阶段是 `None`;曾经填 0
   导致 `profile()` 把 317 个 session 误判成"消息数 100% 同质"。

## 安装:各 agent 的接入方式不同

canonical 位置是 `ho-rules` 的 `skills/insights-for-agents/`，执行 `ho-rules install-skills --all` 即可自动软链接入各端:

| agent | 机制 | 接入方式 | 状态 |
|---|---|---|---|
| Codex / Claude / Grok / Cursor / Gemini / Agy / OpenCode | `skills/` 目录 | `ho-rules install-skills --all`(软链至 `~/.agents/skills/insights-for-agents` 等) | ✅ |
| Pi | **无 skill 机制** | 见下 | ⚠️ 只能直接跑脚本 |

**Pi 装不了,不要试。** 它的 `pi install <path>` 是 Node.js extension 加载器,
`require()` 一个模块目录(package.json / index.js),不认 SKILL.md。

而且 `pi install` **退出码 0 且打印 "Installed" 是假绿**:它只往 `~/.pi/agent/settings.json`
的 `packages[]` 写一条,不做任何格式校验。真正的失败发生在下次启动:

```
Error: Failed to load extension "...": Cannot find module "..."
Hint: Start without extensions using "pi -ne".
```

这个错误是 **fatal 而非 warning**,会让 pi 完全起不来。误装后用
`pi remove <同一路径>` 卸载,再用 `pi -p --no-session "回答一个字:好"` 确认恢复
——只看 `pi list` 变空是不够的,那和当初 `pi install` 报成功是同一类假绿。

**Pi 里的正确用法**:让 agent 直接跑脚本,SKILL.md 当普通文档读:

```bash
python3 ~/.agents/skills/insights-for-agents/insights.py discover
```

所有能力都在脚本里,SKILL.md 只是给支持 skill 机制的 agent 的自动入口。
**注意区分两件事**:pi 作为*被分析的数据源*是完整支持的(`PiSource` 已实现);
不支持的只是*在 pi 里自动加载这个 skill*。

## 指定 Agy 会话

Agy 的 source 名为 `agy`。仅复盘一个会话时直接定位选样，无需跨工具全量采集或 fan-out：

```bash
S=~/.agents/skills/insights-for-agents
# 单次调查使用独立输出目录，避免覆盖已有 selection。
export AGENT_INSIGHTS_HOME="$(mktemp -d /tmp/agent-insights-agy.XXXXXX)"
python3 "$S/insights.py" collect --source agy --session <conversation-id>
python3 "$S/insights.py" select --source agy --session <conversation-id>
python3 "$S/insights.py" distill
```

- 只读现有日志；不要通过 `agy --conversation=...` 启动或续写被调查会话。
- `history.jsonl` 可能缺首条消息，索引阶段消息数、起始时间和时长保持 `None`；未知时长会话可被选中。Agy 的 `--since` 按最后已记录输入筛选，不能视为准确的会话创建时间筛选。
- 蒸馏优先完整导出，不把 full、普通导出和 chunks 拼接重复计数；分块按 `step_index` 去重。仅 `USER_EXPLICIT/USER_INPUT` 作为主线用户原话，剥离 metadata 包装；`PLANNER_RESPONSE` 文本作为 Agent 回复。工具输出、thinking、系统通知和压缩摘要不作为对话正文。
- `/btw` 问题从 history 补入并按时间排序，旁路回答未导出时明确缺失；`/usage`、`/context` 等 UI 命令不算用户任务消息。流错误或子 agent 被取消不等于用户打断主会话，不能填中断数 0。
- conversation DB 的 protobuf 不做猜测解码。缺可读 transcript 时报告不可用，不能用 history 冒充完整对话。用户原话不截断，Agent 回复沿用统一截断上限；需要具体结论时回读对应的 `step_index`。不要整段打印可能含凭据的工具输出。
- 单会话也遵循下文引用核验与 outcome 纪律；只有做批量跨 agent 洞察时才执行全量选样和分桶分析。

## 阶段 1:采集与选样(机械,确定性)

```bash
python3 $S/insights.py collect --project autodev --since 2026-07-28
python3 $S/insights.py select --budget 70 --source claude,codex
python3 $S/insights.py status
```

`select` 策略已固化,**不要每次现想**:中断过的全选(摩擦信号最强)+ 每个项目最长的 2 个
(战场覆盖)+ 按时长补齐;丢弃 <3 分钟或零用户消息的探针。实测 74/317 即覆盖 88% 时长、92% 中断。

**先看 `discover` 报的数据性质再决定 `--source`。** `verdict=programmatic` 的 source 里没有人:
实测某 agent 的 184 个 session 全是 4 条消息 / 12 秒 / 标题清一色 "Adversarial review ...",
那是被编排脚本批量调用的审查 worker,并入人机摩擦分析只会得出垃圾结论。

## 阶段 2:蒸馏(机械,确定性)

```bash
python3 $S/insights.py distill
```

所有 source 输出**完全相同的轨迹格式**(`**USER**` / `**AGENT**` / `--- <<中断>>`),
这是刻意的:下游校验、分类和分析 prompt 全部复用,跨 agent 才可能真正可比。
实测 2GB rollout → 5.6MB,压缩比 366:1。

**改了时间窗或选样参数必须重跑蒸馏。** 曾经换窗口后选样纳入 9 个从没蒸馏过的 session,
直接派 agent 去分析——那个 agent 如实报告 MISSING 并拒绝编造,是对的,但一轮 fan-out 白跑了。

## 阶段 3:语义 fan-out(**默认执行,不要问用户要不要跑**)

按文件体积分桶,每桶 8-10 个 session,派 subagent 读蒸馏文件产出 facet。

**分桶必须看单文件体积,不只看总量**:一个 431KB 的文件让整个 agent 以
`Connection lost mid-response` 挂掉,同桶另外 7 个一个都没产出。>60KB 的要么单独成桶,
要么在任务书里写死分段读法:先 `grep -n '^\*\*USER\*\*\|^--- <<'` 拿骨架行号,
再 `sed -n 'A,Bp'` 读每个中断点前后各 40 行 + 首条 + 末条用户发言。
**agent 挂掉后不要整桶重跑**,先 diff 已产出的 facet 和桶清单,只补缺口。

facet 写到 `$AGENT_INSIGHTS_HOME/facets/<source>/<session_id>.json`,schema 严格:

```
session_id / underlying_goal / goal_categories{} / outcome / user_satisfaction_counts{}
friction_counts{} / friction_detail / friction_evidence[] / primary_success
session_type / brief_summary
```

`outcome` 用 `achieved | partially_achieved | not_achieved | unclear`。

任务书里必须写死的证据纪律:

- 每条 friction 配一条**逐字**用户原话进 `friction_evidence`,并**明确告诉 agent 引用会被脚本机械校验**
  ——这句话本身就是防幻觉的约束。
- 没有原话支撑的判断不进 `friction_counts`,只在 `friction_detail` 注明"疑似但无直接证据"。
- outcome 以用户最后反应为准;半途结束且没表态就 `unclear`。**agent 自称完成不算 achieved。**
- 中断点是重点:中断前 agent 在干什么、中断后用户第一句说什么,这一对就是直接证据。
  但若后一条与前一条高度相似(只改 typo),那是用户在编辑重发,**不算摩擦**。
- 中文 `friction_detail` 里不要用英文双引号(会写出非法 JSON,实测踩过)。

## 阶段 4:机械证伪(**不可跳过**)

```bash
python3 $S/analyze.py verify
python3 $S/analyze.py aborts
```

`verify` 把每条 `user_quote` 拿回蒸馏文件的 **USER 段落**匹配(NFKC + 去标点 + 前 14 字探针),
只匹配 USER 段落是关键——匹配全文会让 agent 引用 agent 自己的话也算通过。
落空的引用就是编的,对应 facet 打回重做。首轮实测 229 条 / 100% 命中。

低于 95% 就该怀疑任务书里的证据纪律没写够狠。但**先怀疑校验器自己**:实测两次"落空"
都是校验器的 bug(一次是 agent 吞掉中文引号,一次是用户连发两条消息时前一条被丢掉,
111 条消息只提出 14K 字符)。抽验落空项再下结论。

`aborts` 区分"编辑重发"与"真实打断"。实测 codex 侧 53% 的 `turn_aborted` 只是用户在改
自己刚发的话,claude 侧只有 15%——**报告里的中断率必须用真实打断**,原始计数虚报一倍。
这个陷阱是一个 subagent 读完 session 后的旁注发现的,机械层自己永远看不出来:
**机械指标的语义要靠语义层反证,不能只在机械层自洽。**

## 阶段 5:对照报告

```bash
python3 $S/analyze.py compare --since 2026-07-28
```

默认剔除自动化 session(判据是路径:真实工作目录以 `$HOME/` 开头,探针跑在
`/private/var/.../T/`、`scratchpad/steer_probe/` 里)。实测这批污染 8/41 = 20%,
不剔除会得出"某 agent 有摩擦 session 只占 48%"(实际 61%)这种错误结论。
**路径判据比 LLM 的语义标记更可靠**:实测 LLM 标出 7 个,路径判据抓到 8 个且完全覆盖。
凡是有机械判据的分类,不要交给语义层。

报告纪律:

- **机械数字与 LLM 判断分区呈现,不混排进同一张表。**
- `outcome` / `satisfaction` **只在各 source 的 facet 由同一 prompt 产出时可比**。
  实测两套不同 judge 对同一批 22 个 session 的 outcome 一致率仅 **36%**,且偏差系统性单向。
  `friction` 类型的形状比较跨口径稳健(总数只差 1.2x),可以放心用。
- 只有一侧有数据的维度写"无此维度",禁止用另一侧推断。
- **不要报 commit 数或 h/commit**:三种判据(命令文本 grep / 行首正则 / 结果检测)
  给出 263/392/346 三个数,`git show`、`git diff --stat` 的输出也会匹配。该指标降级为诊断。
- 一次 `exec` 可含多条 shell 命令,一次 `Bash` 只有一条;工具调用总数的跨 agent 差距含粒度差。

必答的问题按可信度排序:分工(机械) → 摩擦谱差异(机械+语义,**核心交付**) →
档位策略(仅部分 source 有 `effort`) → 收口质量(语义,置信度最低)。
