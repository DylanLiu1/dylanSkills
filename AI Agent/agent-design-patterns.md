# Agent 设计模式速查

> 把常见 agent 设计模式按「逻辑 / 场景 / 自己实现 / LangGraph 实现」整理成一张表，附每种模式的最小实现骨架。

## 总览表

| 模式 | 核心逻辑 | 使用场景 | 自己实现要点 | LangGraph 实现要点 |
|---|---|---|---|---|
| **Prompt Chaining** | 把任务拆成固定顺序的步骤，上一步输出喂给下一步 | 流程固定、步骤明确：生成→审核→格式化 | for 循环依次调模型，拼装 messages | 多个 node 顺序 `add_edge`，state 逐层传递 |
| **Routing** | 先判断输入类型，再分派到专门分支 | 意图分流、客服分类、是否走 ReAct | 规则/LLM 分类 → if-else 调不同函数 | `add_conditional_edges`，router 返回节点名 |
| **Parallelization** | 多个独立子任务同时跑，结果汇总 | 多角度评审、批量处理、多源检索 | 多线程/asyncio.gather 并发调用 | 多个 node 在同一 superstep 并行，汇合到 merge 节点 |
| **Orchestrator-Workers** | 编排器拆解任务并分派，worker 各做一部分，汇总 | 子任务数量/内容动态决定：并行改多个文件 | 编排器输出任务列表 → 逐个派发 → 聚合 | 编排 node + `Send` API 动态分发到 worker |
| **Evaluator-Optimizer** | 生成一份 → 独立评估器打分 → 不合格就带反馈迭代优化 | 代码自修复、文案打磨、有客观评分标准 | 生成/评估双函数循环，评估器独立于生成器 | 带环的图：generate → evaluate → 条件边回 generate |
| **Reflection** | 模型对自己的输出做自我批评 → 按批评改进 → 循环 | 写作润色、代码自审、主观质量打磨 | 生成/反思/改进三函数循环，反思者就是生成者自己 | generate → reflect → revise 带环图，配 checkpointer/store 存反思记忆 |
| **ReAct** | 思考 → 调工具 → 观察 → 再思考，直到能回答 | 需要工具交互、探索式任务 | 模型+tools 循环，执行 tool_calls 并回填 | agent ⇄ tools 闭环，`create_react_agent` 或手写 |
| **Planning** | 先制定多步计划，再逐步执行，可中途调整 | 长任务、目标复杂、需要全局规划 | 先让模型输出 plan 列表，再逐步执行 | planner node 产出计划 → execute node 逐步消费 |
| **Multi-Agent** | 多个角色 agent 分工协作（主管/专家） | 复杂任务需要不同专长、角色扮演 | 每个 agent 一个函数，manager 调度 | supervisor node + 子 agent 作为 node，或 `Command` 移交 |
| **RAG** | 先检索相关知识，再带上下文生成 | 知识密集、需要外部/私有数据 | 检索函数 + 拼 prompt + 调模型 | retrieve node → generate node |
| **HITL** | 执行中暂停，等人工审批/修改再继续 | 高风险操作：改代码、支付、发邮件 | 状态序列化存 DB，暂停标记，恢复时注入人工输入 | checkpointer + `interrupt()` + `Command(resume)` |

> 说明：ReAct / Planning / Multi-Agent 属于真正的 "agent"（模型自主决策）；Chaining / Routing / Parallelization / RAG 属于 "workflow"（步骤预先写死）。实际系统多为两者混合。

---

## 1. Prompt Chaining（提示链）

**逻辑**：任务切成固定步骤，A 的输出作为 B 的输入，线性推进。

**场景**：步骤明确且顺序固定，如"生成初稿 → 审核合规 → 转成 JSON"。

**自己实现**：

```python
def chain(input_text):
    out1 = llm.invoke(f"步骤1：{input_text}").content
    out2 = llm.invoke(f"步骤2，基于：{out1}").content
    out3 = llm.invoke(f"步骤3，转成JSON：{out2}").content
    return out3
```

**LangGraph 实现**：

```python
def step1(s): return {"v": llm.invoke(f"步骤1：{s['input']}").content}
def step2(s): return {"v": llm.invoke(f"步骤2：{s['v']}").content}
def step3(s): return {"v": llm.invoke(f"步骤3：{s['v']}").content}

b = StateGraph(State)
b.add_node("s1", step1); b.add_node("s2", step2); b.add_node("s3", step3)
b.add_edge(START, "s1"); b.add_edge("s1", "s2"); b.add_edge("s2", "s3")
b.add_edge("s3", END)
```

要点：每步只做一件事，state 字段清晰，某步要校验就加 gate 节点。

---

## 2. Routing（路由）

**逻辑**：先分类，再走对应分支。

**场景**：客服意图分流、判断问题是否需要工具、多语言分发。

**自己实现**：

```python
def route(x):
    kind = classifier(x)          # 规则或 LLM 分类
    if kind == "refund": return handle_refund(x)
    if kind == "tech":   return handle_tech(x)
    return handle_general(x)
```

**LangGraph 实现**：

```python
def router(s):
    return llm.with_structured_output(Route).invoke(s["input"]).kind  # 返回节点名

b.add_node("refund", handle_refund)
b.add_node("tech", handle_tech)
b.add_node("general", handle_general)
b.add_conditional_edges(START, router, {"refund":"refund","tech":"tech","general":"general"})
```

要点：router 返回的字符串必须匹配 path_map 的 key；规则路由比 LLM 路由快且省。

---

## 3. Parallelization（并行化）

**逻辑**：多个独立子任务同时跑，全部完成后汇总。

**场景**：多角度评审、批量提取、多源检索。

**自己实现**：

```python
import asyncio
async def parallel(x):
    results = await asyncio.gather(critique_a(x), critique_b(x), critique_c(x))
    return sum_results(results)
```

**LangGraph 实现**（同一 superstep 的节点自动并行）：

```python
b.add_node("a", critique_a)
b.add_node("b", critique_b)
b.add_node("c", critique_c)
b.add_node("merge", sum_results)
b.add_edge(START, "a"); b.add_edge(START, "b"); b.add_edge(START, "c")
b.add_edge("a", "merge"); b.add_edge("b", "merge"); b.add_edge("c", "merge")
b.add_edge("merge", END)
```

要点：节点间无依赖才会并行；`merge` 节点要等所有输入就绪才触发（用 reducer 累加结果）。

---

## 4. Orchestrator-Workers（编排器-工作者）

**逻辑**：编排器根据输入动态决定拆成哪些子任务，worker 各做一部分，最后汇总。与 Parallelization 的区别是**子任务内容是动态生成的**。

**场景**：并行修改多个文件、动态生成多份报告、复杂调研拆解。

**自己实现**：

```python
def orchestrate(x):
    tasks = llm.invoke(f"把任务拆成子任务：{x}").content   # 动态任务列表
    results = [worker(t) for t in tasks]
    return merge(results)
```

**LangGraph 实现**（用 `Send` 动态分发）：

```python
from langgraph.types import Send

def orchestrator(s):
    tasks = plan_tasks(s["input"])
    return [Send("worker", {"task": t}) for t in tasks]

b.add_node("orchestrator", orchestrator)
b.add_node("worker", worker)
b.add_node("merge", merge_results)
b.add_conditional_edges("orchestrator", orchestrator)   # 返回 Send 列表
b.add_edge("worker", "merge")
b.add_edge("merge", END)
```

要点：`Send` 给每个 worker 传独立 state，实现 map-reduce；worker 数量由运行时决定。

---

## 5. Evaluator-Optimizer（评估-优化器）

**逻辑**：生成器产出 → 评估器打分/ critique → 不合格则带着反馈再生成，循环直到达标或超限。

**场景**：代码自动修复、文案反复打磨、需要质量迭代的输出。

**自己实现**：

```python
def optimize(task, max_iter=5):
    out = generate(task)
    for _ in range(max_iter):
        score, feedback = evaluate(out)
        if score >= 0.9: return out
        out = generate(task, feedback=feedback)   # 带反馈重生成
    return out
```

**LangGraph 实现**：

```python
def generate(s): return {"out": llm.invoke(gen_prompt(s)).content}
def evaluate(s):
    score, fb = judge(s["out"])
    return {"score": score, "feedback": fb}
def should_loop(s):
    return "generate" if s["score"] < 0.9 or s["iters"] < 5 else END

b.add_node("generate", generate)
b.add_node("evaluate", evaluate)
b.add_edge(START, "generate")
b.add_edge("generate", "evaluate")
b.add_conditional_edges("evaluate", should_loop)   # 回到 generate 或 END
```

要点：必须有硬终止条件（迭代上限）；记录每轮轨迹避免重复踩坑。

---

## 6. Reflection（反思）

**逻辑**：让模型对自己的输出做自我批评（critique），再根据批评改进，循环到达标。和 Evaluator-Optimizer 的区别：Reflection 的"评估者"是生成者自己（自我反思），反馈通常是不打分的定性意见；Evaluator-Optimizer 有独立的评估器，反馈常带量化评分。两者结构相近、边界模糊，LangGraph 官方把它们列为两个独立模式。

**场景**：写作润色、代码自我审查、答案质量打磨——没有客观评分标准、只有"好不好"主观判断的任务。

**自己实现**：

```python
def reflect_loop(task, max_round=3):
    draft = llm.invoke(f"写：{task}").content
    for _ in range(max_round):
        critique = llm.invoke(f"批判这段，指出具体问题：\n{draft}").content
        if "无问题" in critique:
            break
        draft = llm.invoke(f"根据意见改进：\n{draft}\n意见：{critique}").content
    return draft
```

**LangGraph 实现**：

```python
def generate(s): return {"draft": llm.invoke(gen_prompt(s["task"])).content}
def reflect(s):
    # 换 prompt 让模型批评自己；也可用更强的模型做反思
    return {"critique": llm.invoke(reflect_prompt(s["draft"])).content}
def revise(s):
    return {"draft": llm.invoke(revise_prompt(s["draft"], s["critique"])).content,
            "round": s["round"] + 1}
def should_continue(s):
    return "revise" if s["round"] < 3 and needs_improve(s["critique"]) else END

b = StateGraph(State)
b.add_node("generate", generate)
b.add_node("reflect", reflect)
b.add_node("revise", revise)
b.add_edge(START, "generate")
b.add_edge("generate", "reflect")
b.add_conditional_edges("reflect", should_continue)   # revise 或 END
b.add_edge("revise", "reflect")                        # 改完再反思，形成闭环
graph = b.compile(checkpointer=MemorySaver())
```

要点：反思 prompt 要明确"指出具体问题"而非泛泛夸奖；挂 checkpointer 可把反思结论存进 memory，下次类似任务复用（LangGraph 官方 Reflection 教程就是这么做的）；必须设轮次上限。

---

## 7. ReAct（工具调用循环）

**逻辑**：思考 → 调工具 → 观察结果 → 再思考，直到模型给出最终答案。详见主文档第 3、4 节。

**场景**：需要查数据、调 API、探索式任务。

**自己实现**：

```python
def react(q, max_turns=10):
    msgs = [{"role":"user","content":q}]
    for _ in range(max_turns):
        r = llm.bind_tools(tools).invoke(msgs)
        if not r.tool_calls: return r.content
        msgs.append(r)
        for c in r.tool_calls:
            msgs.append(ToolMessage(content=str(exec_tool(c)), tool_call_id=c["id"]))
```

**LangGraph 实现**：

```python
def call_model(s): return {"messages":[llm.bind_tools(tools).invoke(s["messages"])]}
def should_continue(s): return "tools" if s["messages"][-1].tool_calls else END

b.add_node("agent", call_model)
b.add_node("tools", ToolNode(tools))
b.add_edge(START, "agent")
b.add_conditional_edges("agent", should_continue)
b.add_edge("tools", "agent")
```

要点：工具报错要回填而非抛异常；设 `recursion_limit` 防死循环。或用 `create_react_agent` 一行搞定。

---

## 8. Planning（规划）

**逻辑**：先让模型输出一个多步计划，再逐步执行，允许中途调整计划。与 Chaining 的区别是**步骤由模型动态生成**。

**场景**：长任务、目标复杂、需要全局规划再执行。

**自己实现**：

```python
def plan_and_execute(goal):
    plan = json.loads(llm.invoke(f"输出JSON计划：{goal}").content)["steps"]
    done = []
    for step in plan:
        result = execute(step, context=done)
        done.append(result)
        if need_replan(result):
            plan = replan(goal, done)
    return done
```

**LangGraph 实现**：

```python
def planner(s): return {"plan": llm.with_structured_output(Plan).invoke(s["goal"]).steps}
def execute(s):
    step = s["plan"][s["idx"]]
    return {"idx": s["idx"]+1, "results": s["results"]+[do(step)]}
def more_steps(s): return "execute" if s["idx"] < len(s["plan"]) else END

b.add_node("planner", planner)
b.add_node("execute", execute)
b.add_edge(START, "planner")
b.add_conditional_edges("planner", lambda s: "execute")
b.add_conditional_edges("execute", more_steps)
```

要点：Plan 用结构化输出约束格式；复杂场景加 replan 节点根据执行结果调整。

---

## 9. Multi-Agent（多智能体 / Supervisor）

**逻辑**：多个角色 agent 分工，由 supervisor 决定谁下一步行动，agent 之间可移交。

**场景**：复杂任务需要不同专长（研究员+写手+审核员）、模拟团队。

**自己实现**：

```python
def multi_agent(task):
    msg = task
    for _ in range(10):
        who = supervisor(msg)          # 决定下一个 agent
        if who == "done": return msg
        msg = agents[who](msg)         # 该 agent 处理后更新共享消息
```

**LangGraph 实现**（supervisor + 子 agent 当 node）：

```python
def supervisor(s):
    return llm.with_structured_output(Route).invoke(s["messages"]).next  # agent 名或 "done"

b.add_node("researcher", researcher_agent)
b.add_node("writer", writer_agent)
b.add_node("reviewer", reviewer_agent)
b.add_conditional_edges(START, supervisor)
for name in ["researcher","writer","reviewer"]:
    b.add_conditional_edges(name, supervisor)   # 每个 agent 完成后回到 supervisor 决策
```

要点：共享 state（messages）传递上下文；用 `Command` 可实现 agent 间直接移交；限制最大移交次数防踢皮球。

---

## 10. RAG（检索增强生成）

**逻辑**：先从知识库检索相关片段，带上下文调模型生成，减少幻觉、注入私有知识。

**场景**：企业知识问答、文档检索、需要最新/私有数据。

**自己实现**：

```python
def rag(q):
    docs = vectorstore.similarity_search(q, k=4)
    ctx = "\n".join(d.page_content for d in docs)
    return llm.invoke(f"基于以下资料回答，不得编造：\n{ctx}\n问题：{q}").content
```

**LangGraph 实现**：

```python
def retrieve(s): return {"docs": vectorstore.similarity_search(s["q"], k=4)}
def generate(s):
    ctx = "\n".join(d.page_content for d in s["docs"])
    return {"answer": llm.invoke(f"基于资料回答：\n{ctx}\n问题：{s['q']}").content}

b.add_node("retrieve", retrieve)
b.add_node("generate", generate)
b.add_edge(START, "retrieve"); b.add_edge("retrieve", "generate"); b.add_edge("generate", END)
```

要点：可加"检索质量评估"节点，相关性低就重写 query 重检索。

---

## 11. HITL（Human in the loop）

**逻辑**：执行到关键点暂停，把当前状态交给人工审批/修改，人工输入后恢复继续。详见主文档第 9 节。

**场景**：高风险操作（改生产代码、支付、发邮件）、需要人工兜底。

**自己实现**：状态序列化到 DB → 标记 `waiting_human` → 暴露审批接口 → 读回状态注入人工决定 → 继续，需自己处理 session 隔离、超时、并发。

**LangGraph 实现**：

```python
from langgraph.types import interrupt, Command

def guarded_step(s):
    decision = interrupt({"action": s["pending"], "question": "是否执行？"})
    return {"approved": decision}

b.add_node("guarded", guarded_step)
graph = b.compile(checkpointer=MemorySaver())

config = {"configurable":{"thread_id":"s1"}}
graph.invoke(input, config)                       # 暂停
graph.invoke(Command(resume="approve"), config)   # 恢复
```

要点：必须挂 checkpointer；`thread_id` 贯穿前后端；也可用 `interrupt_before` 做静态中断。

---

## 选型速查

| 需求 | 首选模式 |
|---|---|
| 步骤固定、顺序执行 | Prompt Chaining |
| 输入分流到不同处理 | Routing |
| 多个独立任务同时跑 | Parallelization |
| 子任务动态生成、并行 | Orchestrator-Workers |
| 输出需要反复打磨到达标（有客观评分） | Evaluator-Optimizer |
| 输出需要自我反思改进（主观质量） | Reflection |
| 要调工具、探索式任务 | ReAct |
| 长任务、需要全局规划 | Planning |
| 多角色协作 | Multi-Agent |
| 需要外部/私有知识 | RAG |
| 高风险操作要人工把关 | HITL |

实际系统通常是组合：比如"Routing 判断是否走 ReAct"、“RAG + Evaluator-Optimizer 做带检索的质量迭代”、“Multi-Agent 里每个专家内部跑 ReAct”。
