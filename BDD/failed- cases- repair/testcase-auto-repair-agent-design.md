# Test Case 自动修复 Agent · 两层循环设计（Case Loop + Reflection）

> 场景：Easy Test Agent 的 main agent 判断 `intent=repair` 后，交给 **repair 子 agent**；该子 agent 内部用 **Reflection / Evaluator-Optimizer** 带环修复，并**内嵌新的 runner agent 负责验证**。查询到多个失败 case 时，用一层薄的顺序循环逐个调用同一个 repair agent。
>
> 相关：`docs/agent-design-patterns.md`（模式选型）、`docs/main-agent-design.md`（主 Agent 与 Task 状态机）、`docs/fail-case-repair-design.md`（证据工程、字段白名单、置信度分档）、架构图 `diagrams/testcase-repair-loop.svg`。

---

## 0. 五条设计立场（先给结论）

1. **只有两层循环，没有编排器**：外层 **Case Loop**（薄、无状态、顺序迭代），内层 **Reflection**（厚、有状态、带环）。模式组合简化为 **Routing（入口）→ 顺序循环（多 case）→ Reflection / Evaluator-Optimizer（单 case 内环）→ HITL（interrupt）→ Agent-as-Tool（runner）**。
2. **单 case 是唯一的原子修复单元**：repair agent 一次只处理一个 case；多个失败 case 就是把同一个 repair agent **顺序调用 N 次**，每次独立 `thread_id` + Checkpointer，不共享 `attempts` / 快照 / 轮次预算。
3. **runner agent 就是 Reflection 的 Evaluator**：Generator = `diagnose` + `generate_fix`，Evaluator = 内嵌的 runner agent（产出 `RunVerdict`），环 = `should_continue`。runner 以 tool 契约暴露，不参与修复决策。
4. **复杂度根源是"并发"，不是"批量"**：串行循环天然消除了同一 `element_id` 的并发写冲突，因此按元素聚合、Redis 分布式锁、聚合审批、`RepairBatch` 状态机、分片预算与熔断、死信队列全部可以删掉，而安全性不降。
5. **护栏降到单 case 粒度**：HITL 硬边界、置信度分档、字段白名单、影响面回归 / canary 全部保留，只是不再有"批次级"策略；单个 case 的失败、审批、超时都不阻塞其余 case。

> 对旧版结论的修正：本文此前的「批量是一等入口 → Orchestrator-Workers 分发 → 按 `element_id` 聚合 → `RepairBatch` 状态机」整体删除，改为 §2 的两层循环；更早前"runner 做成工具而非 sub-agent"和"`apply_fix` 后直接读旧 verdict 判通过"两处已按立场 3、5 改正。

---

## 1. 层级定位：router → repair agent（两层循环）

```
main agent（父图）
  ├── 对话通道  chat → RouterService(LLM) → intent=repair
  ├── 事件通道  runner.failed → EventMapResolver → intent=repair（零 LLM）
  └── 查询通道  搜索 failed test case → 得到 case 列表
                ↓  intent=repair 汇聚
        ┌─────────────────────────────────────────┐
        │ 外层：Case Loop（确定性 for 循环，无状态）  │
        │   for case in cases:                     │
        │       repair_agent.invoke(case)          │  ← 逐个、独立、不聚合
        │   汇总 RepairReport                      │
        └─────────────────────────────────────────┘
                ↓ 每次调用 = 一个独立子图实例（thread_id 隔离）
        repair 子 agent（父图里的一个子图 node）
                ↓
        内层：LangGraph 带环图（Reflection / Evaluator-Optimizer）
                ↓
        内嵌 runner agent 作为 Evaluator（baseline / verify）
```

- main agent **只负责路由与分发**，不承载修复逻辑；判不准就进澄清循环（见 `main-agent-design.md` §7），绝不默认选一个意图。
- **外层循环不是 Agent，也不是编排器**：它是一段确定性代码，只做「取下一个 case → 调 repair agent → 收集结果 → 汇总」，没有 LLM、没有状态机、没有动态任务拆分。case 列表是**已知且同质**的，静态迭代用普通循环就够，不需要 Orchestrator-Workers（该模式解决的是"子任务内容由模型动态生成"）。
- repair 子 agent 是**子图**：在父图里通过 `add_conditional_edges` / router 命中后进入，编译后作为 node 挂进父图。外层循环每次用不同 `thread_id` 调用它，状态自然隔离。
- 为什么是 Reflection 而不是 ReAct：修复需要"改了再验、验了再改"的迭代结构和质量评估，ReAct 解决的是"要不要调工具"，不解决"输出够不够好"。见 `agent-design-patterns.md` 的 Evaluator-Optimizer / Reflection 两行。

---

## 2. 两层循环（替代原批量编排）

### 2.1 查询与去重：唯一保留的"批量"动作，且只读

```python
# schemas/repair_query.py
class FailedCaseQuery(BaseModel):
    loop_run_id: str                 # = trace_id，仅用于隔离 thread_id 与汇总
    run_ids: list[str] = []
    time_window: tuple[datetime, datetime] | None = None
    failure_classes: list[FailureClass] = [FailureClass.LOCATOR_NOT_FOUND,
                                           FailureClass.LOCATOR_AMBIGUOUS]
    tags: list[str] = []
    env: str | None = None
    limit: int = Field(default=50, le=200)

class RepairCase(BaseModel):
    case_id: str
    step_id: str
    dsl_version: str
    failure_signature: str

class CaseOutcome(BaseModel):
    case_id: str
    status: Literal["fixed", "no_fix_needed", "pending_approval",
                    "rolled_back", "escalated", "invalid"]
    iters: int = 0
    patch_id: str | None = None
    thread_id: str
    error: str | None = None

class RepairReport(BaseModel):
    loop_run_id: str
    outcomes: list[CaseOutcome]
    summary: dict[str, int]          # 各 status 计数，直接给看板 / 人看
```

- 筛选默认只放行 **locator 类**失败；`ASSERTION_FAILED` / `DATA_OR_ENV` / `NAVIGATION_FAILED` 在查询阶段就挡掉（沿用 `fail-case-repair-design.md` 的失败类型学），避免把真 bug 送进自愈通道。
- 幂等去重键 `(case_id, step_id, dsl_version, failure_signature)` 放在**查询层**：一次失败风暴只产生一个 `RepairCase`，不是编排层的一步。
- 没有 `RepairBatch`：没有批次状态机、没有 CAS 批次进度、没有分片、没有死信队列。

### 2.2 外层 Case Loop

```python
# subagents/case_loop.py
async def run_case_loop(query: FailedCaseQuery) -> RepairReport:
    cases = dedupe(await search_failed_cases(query))     # 只读 + 幂等去重
    outcomes: list[CaseOutcome] = []
    for case in cases:
        thread_id = f"{query.loop_run_id}:{case.case_id}"
        try:
            final = await repair_subgraph.ainvoke(
                build_initial_state(case),         # 初始 FixState，见 §7
                config={"configurable": {"thread_id": thread_id}},
            )
            # interrupt() 不抛异常，返回带 __interrupt__ 的结果 → 记为待审批，循环继续
            outcomes.append(to_outcome(case, final, thread_id))
        except Exception as e:                            # 单 case 异常不终止循环
            outcomes.append(CaseOutcome(case_id=case.case_id, status="invalid",
                                        thread_id=thread_id, error=str(e)))
            log.warning("case_loop.case_failed", case_id=case.case_id, err=str(e))
    return RepairReport(loop_run_id=query.loop_run_id, outcomes=outcomes,
                        summary=count_by_status(outcomes))
```

| 规则 | 说明 |
|---|---|
| 顺序、无并发 | 一次只有一个 repair 子图实例在跑，不存在同元素并发写 |
| 独立 `thread_id` | 状态、快照、`attempts`、轮次预算、HITL 暂停点按 case 天然隔离 |
| 失败隔离 | 任一 case 异常 / 回滚 / `ESCALATED` 只写自己的 `CaseOutcome`，循环继续 |
| 审批不阻塞 | `interrupt()` 记 `pending_approval` 后继续下一个 case，审批回来用 `Command(resume=...)` 恢复对应 thread（见 §6.5） |
| 断点 | 靠 Checkpointer 的 `thread_id` 做单 case 级续跑；循环本身无状态，中断后重新查询即可（已修好的 case baseline 直接 `passed`） |
| 汇总 | `RepairReport` 是纯结果对象，不参与控制流 |

### 2.3 复杂度账：为什么可以删掉 Orchestrator-Workers

| 删掉的组件 | 原来解决什么 | 串行两层循环下为什么不需要 |
|---|---|---|
| `Send` 动态分发 / Parallelization | N 个 case 并发跑 | case 列表已知且同质，静态迭代用 for 即可；并发的收益抵不过写冲突成本 |
| 按 `element_id` 聚合修复任务 | 同元素只修一次 | 先修的 case 改好元素后，后修 case 的 `run_baseline` 直接 `passed → END（无需修复）`，**短路是自然发生的**；`ImpactService.used_by` + 双库原子提交仍在单 case 提交时执行 |
| Redis 元素锁串行化 | 防并发写坏元素库 | 没有并发就没有竞态 |
| `RepairBatch` 状态机 / CAS 进度 | worker 崩溃后批次续跑 | 单 case 由 Checkpointer 续跑；循环无状态，重跑查询即可 |
| 聚合审批 / 分片暂停 / 批次熔断 | 避免 N 次弹窗、控制批次风险 | 审批按单 case 独立触发且不阻塞循环；硬边界与置信度分档本来就是 case 级 |
| 并发度 / 批次 token 预算 / 失败率熔断 / 死信队列 | 批次级成本控制 | 降为单 case 的 `MAX_ITERS`、轮次 token 上限与超时；`RepairReport` 汇总里看趋势，不控制流程 |

一句话：**旧方案的复杂度不是"批量"带来的，是"批量 + 并发 + 共享元素库写入"带来的**。把批量降级为顺序循环，锁、聚合、状态机、分片策略整条链一并消失，而 Reflection 内环和所有安全护栏原样保留。

> 可选增强（当前不引入）：将来确需吞吐时，只把外层 for 换成 `asyncio.Semaphore(k)` 的有界并发，并补一个 `element_id` 锁即可；**内层 repair 子图一行都不用改**。这也说明两层职责切分是干净的。

---

## 3. runner agent：Reflection 的 Evaluator（Agent-as-Tool）

### 3.1 Reflection 映射

| Reflection 角色 | 本方案落点 |
|---|---|
| Generator（产出候选） | `diagnose` + `generate_fix`（LLM 窄决策，只读压缩证据 + `attempts`） |
| **Evaluator（评估质量）** | **内嵌的 runner agent**：`run_test(mode="baseline")` 建立基线，`run_test(mode="verify")` 在每次 `apply_fix` 后给出 `RunVerdict` |
| 反馈 | `verdict_after` + `attempts` 轨迹回灌下一轮 `diagnose` |
| 环的终止 | `should_continue` 基于 `verdict_before` / `verdict_after` 对比（§5） |
| 打断 | HITL `interrupt()` 挂在 Generator 之后、apply 之前 |

这就是"repair agent 集成新的 agent runner 负责验证"的准确位置：**runner 不是外部编排节点，而是 Reflection 环内固定的评估器**，因此 `apply_fix` 后必调 runner 不是附加约定，而是模式本身的要求。

### 3.2 定位与边界

| 维度 | 说明 |
|---|---|
| 是什么 | 独立 Agent，内部有自己的决策循环（ReAct 式）：决定重跑范围、是否复用 live session、失败瞬间抓哪些证据、要不要补采/重试 |
| 怎么暴露 | 在 `ToolRegistry` 注册为 `@tool`，对 repair 子 agent 而言就是一次工具调用，输入/输出由 Pydantic 固定 |
| 自主边界 | **只决定"怎么执行与采集"，不决定"怎么修"**；不改代码、不改 DSL、不改断言、不写 KB |
| 为什么要做成 Agent | 测试执行环境不确定（登录态、弹窗、时序、iframe/shadow DOM），固定脚本无法覆盖；需要它自己判断"现场还活着就该抓什么" |
| 与 fail-case-repair-design 的关系 | 复用 `on_step_failed` hook 与 `EvidencePackage` 不可变证据包，`evidence_id` 为内容 hash，后续只引用 id |

一句话：**内部自主，对外确定性契约**。既保留 Agent 的适应性，又让 Reflection 的每一轮评估可审计、可回放、可 mock。

### 3.3 契约

```python
# tools/runner_agent.py
class RunVerdict(BaseModel):
    run_id: str
    case_id: str
    passed: bool
    failure_class: FailureClass | None
    step_id: str | None
    error_fingerprint: str          # 见 §5.2 定义
    error_count: int                # 归一化后的错误数，用于「部分改善」判定
    is_invalid: bool = False        # runner 超时 / 异常 / env_hash 变化时置 True
    error_summary: str              # 压缩后的错误摘要，非原始日志
    evidence_id: str                # 不可变证据包引用
    dom_neighborhood: str           # 裁剪后的 a11y / outerHTML 片段
    screenshots: list[str]
    console_errors: list[str]
    failed_requests: list[str]
    env_hash: str                   # 浏览器版本/viewport/base_url/构建版本
    duration_ms: int
    tokens: int

@tool
async def run_test(case_id: str, mode: Literal["baseline", "verify"],
                   evidence_id: str | None = None) -> RunVerdict:
    """独立 Runner Agent：执行 test case 并返回压缩后的结构化证据。
    mode=baseline 建立修复前基线；mode=verify 在 apply_fix 之后验证修复效果。
    verify 可复用 baseline 的 live session 句柄；失败瞬间同步抓 DOM/a11y/截图。
    """
    ...
```

`mode` 是显式参数，避免"到底验证了基线还是修复后"这种歧义进入日志与审计。

### 3.4 两个调用点（不可省略第二个）

1. **基线 / 进入循环**：`run_test(mode="baseline")` → `verdict_before`，确定 `failure_class`、错误指纹和证据包；若 `passed=True` 直接 END（元素已被前一个 case 修好时的自然短路）。
2. **应用修复后**：`run_test(mode="verify")` → `verdict_after`，**每次 `apply_fix` 之后必调一次**，这是 Reflection 的 Evaluator。

每轮只做**单 case 重跑**（快）；影响面回归抽样 / canary 只在**成功退出前做一次**，不放在每一轮里，否则多 case 循环成本失控。

---

## 4. 精确拓扑（内层 Reflection 环）

```
START
  ↓
① run_test(baseline)  ── runner agent · Evaluator
  ↓ passed → END（无需修复）
  ↓ failed
② diagnose(evidence + attempts)            LLM 窄决策 · Generator
  ↓
③ generate_fix(patch) + save_snapshot      LLM 窄决策 · Generator
  ↓
④ HITL gate（按 §6 规则，可能 interrupt）
  ↓ approve
⑤ apply_fix（拒绝则回滚快照）
  ↓
⑥ run_test(verify)  ── runner agent · Evaluator（必须）
  ↓
⑦ should_continue（基于 verdict_before / verdict_after 对比）
  ├─ 修复成功          → END（提交 patch + 一次影响面回归）
  ├─ 部分改善，可继续  → 回到 ②（iters+1，带 attempts 轨迹，每轮必再经 ⑥）
  └─ 终止条件命中      → 回滚到最优版本 → END / ESCALATED
```

关键顺序：**先验证、再判断**。判断节点绝不读 `apply_fix` 之前的 `verdict`。

---

## 5. should_continue：怎么判断修好了、要不要继续

### 5.1 判定表

输入：`verdict_before`（修复前 / 上一轮）、`verdict_after`（修复后，本轮必调 runner 得到）、`attempts`、`iters`、`env_hash`。

| `verdict_after` | 对比信号 | 判定 | 动作 |
|---|---|---|---|
| `passed=True` | — | **修复成功** | `improved=True` → END，提交 patch / 双库原子提交；退出前做一次影响面回归抽样 + canary |
| `failed` | 指纹变化、失败步前移或错误数下降 | 部分改善 | `improved=True`、`streak=0` → 继续下一轮 |
| `failed` | 指纹与 `verdict_before` 相同 | 无改善 | 回滚本轮快照，`streak+=1`；`streak≥2` → 终止，回滚到最优版本 |
| `failed` | 出现**新的** `failure_class`（尤其 `ASSERTION_FAILED`） | 疑似误修 / 真 bug | 立即回滚 + `ESCALATED` 转人工，禁止继续迭代 |
| — | `iters ≥ MAX_ITERS` | 轮次耗尽 | 回滚到最优版本 → END |
| runner 超时/异常 / `env_hash` 变化 | 证据不可比 | **本轮无效** | 不计入 `iters`，重试一次；仍失败则标记该 case `invalid` 并告警，外层循环继续下一个 case |

> 基线证据无效（`run_baseline` 返回 `is_invalid=True`）不进修复环，直接 `escalate` 并由外层记 `invalid`，循环继续下一个 case；判定表里的"本轮无效"只指 `verify` 环节的证据不可比。

"重跑通过 ≠ 修复正确"：通过分支仍要校验命中元素的角色/文案/语义与预期一致，且 `PatchService` 从结构上禁改断言（双重保证，见 `fail-case-repair-design.md` §2.6）。

### 5.2 错误指纹与可比性

```python
error_fingerprint = sha256("|".join([
    failure_class, step_id,
    normalize(error_message),        # 去掉时间戳、动态 id、随机串
    locator_chain_hash,
])).hexdigest()[:16]
```

`env_hash` 不一致时两次 verdict 不可比，直接判"证据无效"而不是"无改善"——否则环境问题会被误记成修复无效，白白烧掉轮次并污染 attempts。

### 5.3 判定代码

```python
def should_continue(s: FixState) -> str:
    a, b = s["verdict_before"], s["verdict_after"]   # a = 上一轮 after（每轮滚动赋值）
    if a.env_hash != b.env_hash or b.is_invalid:
        return "retry_verify"                    # 证据无效，不计轮次（带 retry_count 上限）
    if b.failure_class != a.failure_class:
        return "escalate"                        # 疑似误修，立即停
    if s["iters"] >= CFG.max_iters:
        return "rollback_and_end"
    improved = (b.error_fingerprint != a.error_fingerprint
                and (b.step_id > a.step_id or b.error_count < a.error_count))
    if improved:
        return "diagnose"                        # 下一轮（仍会再调 runner 验证）
    if s["no_improvement_streak"] + 1 >= 2:
        return "rollback_and_end"                # 连续两轮无改善
    return "diagnose"                            # 换 diff 再试，但带 attempts 防重复

def route_after_verify(s: FixState) -> str:
    return "commit" if s["verdict_after"].passed else should_continue(s)
```

> `verdict_before` 在 `run_verify` 里由上一轮的 `verdict_after` 滚动赋值，因此每轮比较的始终是"上一轮结果 vs 本轮结果"，而不是"最初的基线 vs 本轮结果"。

---

## 6. HITL：边界与规则

### 6.1 硬边界（代码层拦截，永不自动，也不进审批流）

- 禁止改断言、步骤顺序、action 类型、前置数据、超时/重试配置（"调长超时把失败掩盖掉"是最典型的误修）。
- `ASSERTION_FAILED` / `DATA_OR_ENV` / `NAVIGATION_FAILED` / `ELEMENT_INTERCEPTED` / `UNKNOWN` 一律 `ESCALATED`，不进自愈。
- `confidence < 0.70` / 对齐结果为 `cannot_fix` → 转人工，不生成 patch。
- 写生产 KB 且 `usedBy > 20` 或跨 KB scope → 不允许单 agent 自动合入。

沿用 `fail-case-repair-design.md` §2.8 的字段白名单与置信度分档，阈值保持一致：`≥0.85` 自动、`0.70–0.85` 审批、`<0.70` 转人工、`usedBy>20` 双人审。

### 6.2 决策矩阵

| 条件（按优先级从上到下匹配） | 处置 | HITL |
|---|---|---|
| 命中任一硬边界 | 回滚 / `ESCALATED` | 转人工（不弹审批，直接建工单） |
| `0.70 ≤ conf < 0.85`，或跨 KB scope | `interrupt()` 等审批 | ✅ 单人审批 |
| `usedBy > 20` 或涉及核心链路 | `interrupt()` 等审批 | ✅ 双人审批 |
| `iters ≥ 2` 仍失败 / 连续两轮无改善 | 终止循环 | 不弹审批，结果汇总给人看 |
| `conf ≥ 0.85` 且 locator 类、同 scope、`usedBy ≤ 20` | 自动放行 | ❌ 零打断 |
| 审批超时 | 暂停该 case 的 thread，外层循环继续 | **不自动放行、不自动拒绝** |
| 审批 reject | 回滚该 case 快照，decision 记入 attempts | 防同一 diff 被反复提交 |

### 6.3 频次与打断规则

- **单 case 单轮最多打断一次**：`interrupt()` 只在 `generate_fix` 之后、`apply_fix` 之前；一次审批覆盖本轮 patch。
- **同一 case 累计打断 ≤ 2 次**，超出直接 `ESCALATED`（反复要人确认说明模型没把握，不该让人陪跑）。
- 低风险改动（locator 追加、`elementRef` 重映射）默认自动放行，HITL 是例外不是常态——否则 Reflection 循环会被审批切碎，失去自动化价值。

### 6.4 审批载荷（必须可复现、可追责）

```python
interrupt({
    "case_id": ..., "evidence_id": ...,       # 不可变证据包引用
    "patch": ..., "confidence": ...,
    "failure_class": ..., "used_by": ...,     # 影响面
    "attempts_tail": s["attempts"][-3:],     # 前几轮试过什么
    "kb_versions": ..., "trace_id": ...,
})
```

审批人必须能看到**完整 diff、影响 case 数、证据 hash、前几轮 attempts**，否则无法判断"这个修复是不是又在绕断言"。

### 6.5 循环场景的 HITL

没有批次聚合，也不需要：

- **单 case 独立审批**：每个 `thread_id` 自己的 `interrupt()` 载荷与 decision，互不覆盖。
- **不阻塞循环**：`ainvoke` 遇到 `interrupt()` 返回带 `__interrupt__` 的结果，外层记 `pending_approval` 后继续下一个 case（见 §2.2）。
- **恢复靠 thread**：审批接口回调后用 `Command(resume=decision)` + 原 `thread_id` 精确恢复该 case 的子图，不影响其他 case。
- **超时语义**：该 case 保持 `waiting_human`，不隐式放行也不隐式拒绝；外层循环照常结束，`RepairReport` 里留一条 `pending_approval`。
- **趋势观察而非熔断**：`RepairReport.summary` 里 `escalated` / `invalid` 占比升高时告警或收紧阈值，由人决定要不要重跑查询，不做自动熔断控制流。

```python
final = await repair_subgraph.ainvoke(
    Command(resume=decision),
    config={"configurable": {"thread_id": thread_id}},
)
```

### 6.6 规则函数

```python
def hitl_policy(s: FixState, patch: Patch, impact: Impact) -> Literal["auto", "hold", "dual", "escalate"]:
    if hits_hard_boundary(patch, s["verdict_before"]):     return "escalate"
    if s["confidence"] < 0.70 or patch.decision == "cannot_fix": return "escalate"
    if impact.used_by > 20 or impact.core_flow:            return "dual"
    if s["confidence"] < 0.85 or impact.cross_scope:       return "hold"
    if s["hitl_count"] >= 2 or s["iters"] >= 2:            return "escalate"
    return "auto"
```

---

## 7. 状态设计

```python
class Attempt(BaseModel):
    diff: str
    error_summary: str
    diagnosis: str
    improved: bool
    fingerprint_before: str
    fingerprint_after: str

class FixState(TypedDict):          # 单 case 子图状态，一个 thread 一份
    case_id: str
    loop_run_id: str                # 仅用于 trace / 汇总，不参与控制流
    test_case: str
    current_code: str
    attempts: list[Attempt]
    verdict_before: RunVerdict | None     # 基线 / 上一轮验证结果
    verdict_after: RunVerdict | None      # 本轮 apply_fix 后、必调 runner 得到
    confidence: float
    snapshot: str                         # 本轮修改前回滚点
    best_snapshot: str
    iters: int
    no_improvement_streak: int
    retry_count: int                     # verify 无效重试次数，防止死循环
    hitl_count: int
    approved: bool
    escalate: bool
    pending_patch: dict | None
    impact: dict | None
    env_hash: str
```

`verdict_before` 在每轮末由 `verdict_after` 滚动赋值；`attempts` 是诊断节点读它避免重复踩坑的唯一依据；`env_hash` 保证前后可比。外层循环**没有状态**，`RepairReport` 只是结果汇总（§2.1）。

---

## 8. 实现骨架

```python
from langgraph.graph import StateGraph, START, END
from langgraph.types import interrupt, Command
from langgraph.checkpoint.postgres import PostgresSaver

MAX_ITERS = 6

async def run_baseline(s: FixState):
    # runner agent · Evaluator 调用点 ①：建立修复前基线
    r = await runner_tool.ainvoke({"case_id": s["case_id"], "mode": "baseline"})
    return {"verdict_before": r, "verdict_after": None, "env_hash": r.env_hash}

async def run_verify(s: FixState):
    # 调用点 ②：apply_fix 之后必调，Reflection 的 Evaluator 环节
    r = await runner_tool.ainvoke({"case_id": s["case_id"], "mode": "verify",
                                   "evidence_id": s["verdict_before"].evidence_id})
    # 上一轮 after 滚动成本轮 before，保证每轮比较的是相邻两轮
    return {"verdict_before": s["verdict_after"] or s["verdict_before"],
            "verdict_after": r, "env_hash": r.env_hash}

async def diagnose(s: FixState):
    # Generator：只读压缩证据 + attempts
    d = await llm.ainvoke(diagnosis_prompt(s["verdict_after"], s["attempts"]))
    return {"attempts": s["attempts"] + [Attempt(**d.model_dump())]}  # 结构化输出

async def generate_fix(s: FixState):
    patch = await llm.ainvoke(fix_prompt(s["current_code"], s["attempts"][-1]))
    impact = await impact_service.used_by(patch.element_id)   # 确定性
    return {"pending_patch": patch, "impact": impact,
            "snapshot": save_snapshot(s["current_code"]),
            "confidence": patch.confidence}

async def approval_gate(s: FixState):
    p = hitl_policy(s, s["pending_patch"], s["impact"])       # §6.6
    if p == "escalate":  return {"escalate": True}
    if p in ("hold", "dual"):
        decision = interrupt(approval_payload(s))             # 审批载荷见 §6.4
        return {"approved": decision == "approve", "hitl_count": s["hitl_count"] + 1}
    return {"approved": True}                                 # auto，零打断

async def apply_fix(s: FixState):
    if not s["approved"]:
        return {"current_code": rollback(s["snapshot"])}
    return {"current_code": apply_patch(s["current_code"], s["pending_patch"])}

# should_continue / route_after_verify 见 §5.3，只读 verdict_after
b = StateGraph(FixState)
for name, fn in [("run_baseline", run_baseline), ("diagnose", diagnose),
                 ("generate_fix", generate_fix), ("approval_gate", approval_gate),
                 ("apply_fix", apply_fix), ("run_verify", run_verify),
                 ("commit", commit), ("rollback_and_end", rollback_and_end),
                 ("escalate", escalate)]:
    b.add_node(name, fn)

b.add_edge(START, "run_baseline")
b.add_conditional_edges("run_baseline",
                        lambda s: "invalid_base" if s["verdict_before"].is_invalid
                                  else (END if s["verdict_before"].passed else "diagnose"),
                        {"invalid_base": "escalate", "diagnose": "diagnose", END: END})
b.add_edge("diagnose", "generate_fix")
b.add_edge("generate_fix", "approval_gate")
b.add_conditional_edges("approval_gate",
                        lambda s: "escalate" if s["escalate"] else "apply_fix")
b.add_edge("apply_fix", "run_verify")     # ← 关键：回到验证，而不是直接判断
b.add_conditional_edges("run_verify", route_after_verify,
                        {"commit": "commit", "diagnose": "diagnose",
                         "retry_verify": "run_verify", "escalate": "escalate",
                         "rollback_and_end": "rollback_and_end"})
b.add_edge("commit", END); b.add_edge("rollback_and_end", END); b.add_edge("escalate", END)

repair_subgraph = b.compile(checkpointer=PostgresSaver(...), name="repair")
```

外层只有 §2.2 的 `run_case_loop`，**没有 `Send`、没有批次图、没有 worker 分片**：

```python
# main.py 或 orchestrator 里，intent=repair 之后
report = await run_case_loop(FailedCaseQuery(loop_run_id=trace_id, run_ids=[run_id]))
return report.model_dump()      # 前端 / 看板直接消费
```

编译检查、启动冒烟与集成检查按 `main-agent-design.md` §10 的交付顺序执行；`runner_tool` 在集成测试里用真实 Runner，单测用 `RunVerdict` fixture mock（不 mock 服务层）。

---

## 9. 与既有系统的衔接

| 既有模块 | 本方案用法 |
|---|---|
| `RouterService` / `Orchestrator` | 只做 intent=repair 的路由与分发，修复逻辑全在子图，case 迭代在 `case_loop.py` |
| `ToolRegistry` | 新增 `run_test`（Agent-as-Tool）；`kb_write` 仍受 `writes_db` + 审批闸门双控 |
| `State · Postgres` (`TaskStore.transit` CAS) | RepairTask 状态机、单 case 断点恢复、双库版本与回滚 |
| `State · Redis` | live session 句柄、幂等键、HITL 审批暂存（不再需要元素锁 / 批次并发计数） |
| `Audit · Trace` | trace_id 贯穿 main agent → `loop_run_id` → 子图每轮 → runner agent tool |
| 后台任务 `arq` | 异步执行整轮 `run_case_loop`（耗时数分钟，不占 HTTP worker），幂等靠查询层去重 |
| `CFG` | 置信度阈值、`MAX_ITERS`、单 case 轮次 token / 超时上限，启动即校验 |

---

## 10. 落地顺序与验收

1. **先修判定漏洞**：把 `apply_fix → run_verify → should_continue` 串起来，`verdict_after` 成为唯一事实来源 —— 验收：模拟"修复前 fail / 修复后 pass"，不得出现读到旧 verdict 直接判成功。
2. **runner agent tool 契约**：`RunVerdict` + `mode` 参数 + 证据包不可变，作为 Reflection 的 Evaluator 挂进环 —— 验收：任一失败能复现同一份 `evidence_id`；跳过 verify 的拓扑编译检查报错。
3. **HITL 规则落地**：`hitl_policy` 决策矩阵 + 审批载荷 + `interrupt` / `Command(resume)` 单 case 恢复 —— 验收：硬边界 100% 被拦，低风险改动零打断，待审批 case 不阻塞其他 case。
4. **Case Loop 外层**：查询 → 去重 → 顺序 for → `RepairReport` 汇总 —— 验收：N 个 case 产生 N 个独立 `thread_id`；同元素第二个 case 的 baseline 直接 `passed` 短路；某 case 异常时循环继续。
5. **护栏与观测**：字段白名单、影响面回归、canary、误修率看板 —— 验收：`RepairReport.summary` 里 `escalated` / `invalid` 占比升高时告警并收紧阈值生效。
