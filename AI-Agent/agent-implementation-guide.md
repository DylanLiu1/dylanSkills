# Agent 实现精要（Python 版）

> 一份从「概念澄清」到「落地代码」的精简笔记，覆盖 ReAct、Function Calling、LangGraph 三者的关系与实现方式。

## 0. 一句话总览

```
Function Calling = 模型层能力（模型会"表达"要调哪个工具）
ReAct             = 编排层范式（思考 → 调工具 → 观察 → 再思考的循环）
LangGraph         = 工程层框架（把这个循环和业务流程画成一张可执行的图）
```

三者不在同一层，是**组合关系**，不是三选一。

## 1. 三层模型（最重要的认知）

| 层次 | 解决什么问题 | 典型实现 |
|---|---|---|
| 模型层 | 模型怎么"说出"我要调工具 | 原生 Function Calling / Tool Use |
| 编排层 | 谁来驱动"调用→执行→回填→再调用"的循环 | 自己写 loop / LangGraph |
| 工具层 | 工具怎么定义、被发现、被执行 | 普通函数 + JSON Schema / MCP |

- **LLM 自带**：只是模型层能力，负责输出结构化的 `tool_calls`。
- **自己写 / 框架**：是编排层的两种做法，负责跑循环。
- 你之前问的"三种方式"其实是不同层次的东西，可以自由组合。

流程始终是一样的：

```
用户消息 → 模型决策 → 有 tool_call? ──是──→ 执行工具 → 结果回填 → 回到模型
                              └──否──→ 输出最终答案
```

## 2. Function Calling：地基

### 2.1 两种路线

- **原生 Function Calling（首选）**：调用 API 时传 `tools`，模型返回结构化 `tool_calls`。准确、参数结构化、不会格式错乱。现在主流模型都支持。
- **Prompt + 文本解析（兜底）**：模型不支持原生时，约定输出 JSON 或 ReAct 文本格式，自己解析。容易格式错乱、参数编造，必须写校验 + 重试。

### 2.2 各模型写法（差异只在字段名）

```python
# OpenAI / 多数国内模型（通义、DeepSeek、智谱、Kimi 等兼容 OpenAI 格式）
resp = client.chat.completions.create(
    model="gpt-4o",
    messages=messages,
    tools=[{"type": "function", "function": {
        "name": "get_weather",
        "description": "查询指定城市的当前天气",   # 写清楚，模型靠它选工具
        "parameters": {"type": "object",
                       "properties": {"city": {"type": "string"}},
                       "required": ["city"]}}}],
    tool_choice="auto",        # auto / required / 指定某个函数
)
calls = resp.choices[0].message.tool_calls   # 可能一次调多个工具

# Claude：传 tools 用 input_schema，从 resp.content 里找 tool_use block，
#        再把 tool_result 回填
```

关键点：**工具定义（尤其 description 和参数说明）写得清楚，比 prompt 花哨重要得多**。

### 2.3 Chat API 就能传 tools（不是 Agent API 专属）

这是最容易误解的一点：**Function Calling 是 Chat API 的原生能力**。直接调 `chat.completions.create()` 时，`tools` 就在这个请求体里传，和用不用上层 Agent 产品无关。上面 2.2 的代码用的就是 Chat API。

差别只在"谁跑那个循环"：

| | Chat API + 自己写 loop | Assistants API（Agent API） |
|---|---|---|
| tools 怎么传 | 你在每次请求里传 | 你在创建 assistant 时传 |
| 模型返回什么 | `tool_calls`，你自己执行 | 平台帮你执行，或回传 tool_output |
| 循环谁跑 | 你的代码，完全可控 | 服务端黑盒，最不可控 |

唯一不能传 `tools` 的情况：模型本身不支持原生 function calling（部分旧模型 / 小模型），此时只能走 2.1 的 prompt 文本解析兜底。

### 2.4 工具定义写在哪

"什么情况调用工具"分散在两个地方，别只在 prompt 里写：

- **tools 数组里的 `description`**（核心）：每个工具"能干什么、什么时候该用"，模型主要靠它选工具。
- **system prompt 里的行为约束**（补充）：比如"回答必须基于工具结果、不得编造""金额大于 1000 必须二次确认"。

每个工具对象有三项：`name`（工具名）、`description`（功能描述）、`parameters`（参数的 JSON Schema）。所谓"定义清晰"，就是指这三项正确且 description 具体：

```python
# 模糊 —— 模型不知道什么时候该用
{"name": "search", "description": "搜索"}

# 清晰 —— 说清能干什么、何时用、何时别用、参数约束
{"name": "search_web",
 "description": "当问题涉及实时信息、近期事件或未知事实时使用，返回网页摘要。"
                "不适用于数学计算或代码编写。",
 "parameters": {
     "type": "object",
     "properties": {
         "query": {"type": "string", "description": "搜索关键词"},
         "limit": {"type": "integer", "description": "返回结果条数，1-10"}
     },
     "required": ["query"]
 }}
```

写的时候记住三点：description 说清"能干什么 + 何时该用 + 何时别用"；参数的类型、范围、枚举写全；required 列必填项。

用 LangChain 时不用手写这段 JSON，用装饰器从函数自动生成，函数的 docstring 就是 description：

```python
@tool
def search_web(query: str, limit: int = 5) -> str:
    """当问题涉及实时信息、近期事件时使用，返回网页摘要。不适用于数学计算。"""
    ...
```

### 2.5 tools 在什么时候传

**tools 数组就是在调模型那一步传进去的，而且每轮循环都要传，不是只传第一次**：

```python
for _ in range(max_turns):
    resp = client.chat.completions.create(
        model="gpt-4o",
        messages=messages,   # 累加了历史工具调用和结果
        tools=tools,         # ← 每轮都传，模型才知道有哪些工具可用
        tool_choice="auto",
    )
    if not resp.choices[0].message.tool_calls:
        return resp.choices[0].message.content
    # 执行工具 → 把结果追加到 messages → 下一轮再次带上 tools
```

模型本身不"记住"工具列表——每次调用都是独立的，所以每轮都要传。通常把 tools 定义成代码里的一个变量复用，不要写死在某次请求里。

同时 **`messages` 也要带上历史的工具调用和结果**（`tool_call_id` 那条链），否则模型第二轮不知道上一轮发生了什么，会重复调用或答非所问。每轮传的是 `messages + tools`，缺一不可。

### 2.6 几个必知细节

```python
# tool_choice：控制模型是否/如何调工具
#   "auto"    （默认）模型自己决定
#   "required" 必须调至少一个工具
#   "none"     禁止调工具
#   {"type":"function","function":{"name":"get_weather"}}  指定必须调某个

# 并行工具调用：模型可能一次返回多个 tool_calls，要全部执行并逐条回填
for call in resp.tool_calls:
    result = execute_tool(call["name"], json.loads(call["args"]))
    messages.append({"role": "tool",
                     "tool_call_id": call["id"],   # id 必须和 call 对应，不能乱序
                     "content": str(result)})
```

- **回填必须带 `tool_call_id`**，且和请求的 call id 一一对应，否则模型会错乱。
- **工具报错也要回填**（写成 error 内容），让模型决定重试还是换工具，别直接抛异常中断。
- 工具的**参数 JSON Schema 越严谨越好**（类型、枚举、required 写全），能显著减少参数编造。

## 3. ReAct 不是框架，是循环范式

ReAct（Reasoning + Acting）= 让模型"先思考、再行动、看结果、再思考"。它本质就是一个带环的流程：

```
        ┌──────────────────────────┐
        ↓                          │
      Agent（模型思考+选工具）        │
        ↓ 有 tool_calls            │ 观察结果回填
      Tools（执行工具） ────────────┘
        ↓ 无 tool_calls
       END
```

LangChain / LangGraph 只是把这个循环封装好了，并提供记忆、回调、错误处理等周边能力。

## 4. 不用框架：自己写一个 Agent Loop

```python
def run_agent(user_input: str, max_turns: int = 10):
    messages = [
        {"role": "system", "content": "需要时调用工具，回答必须基于工具结果，不得编造。"},
        {"role": "user", "content": user_input},
    ]
    for _ in range(max_turns):
        resp = llm.bind_tools(tools).invoke(messages)
        messages.append(resp)
        if not resp.tool_calls:          # 模型不再调工具 → 最终答案
            return resp.content
        for call in resp.tool_calls:     # 支持一次调多个工具
            args = json.loads(call["args"])
            result = execute_tool(call["name"], args)
            messages.append(ToolMessage(content=str(result), tool_call_id=call["id"]))
    raise RuntimeError("超过最大轮次，疑似死循环")
```

可控、无依赖、好测试。要自己处理：错误回填、并发工具调用、最大轮次、状态管理。

## 5. 用 LangGraph：把 ReAct 做成 sub-agent

### 5.1 核心认知

> ReAct sub-agent 就是一个**编译好的子图**，在外层父图里当普通 node 用。

父图调用它时，会等它内部整个循环跑完（到 END）才继续。所以对外层而言，它就是个同步节点。两种图不冲突，是嵌套关系。

```
父图（确定的业务流程）
  START → router(命中条件) ──react──→ [ReAct 子图] → END
                          └─normal──→ 普通节点 → END

ReAct 子图（模型自主循环）
  START → agent ⇄ tools → END
```

### 5.2 方式一：预构建 create_react_agent（先上手这个）

ReAct 内部循环已封装好，不用自己写来回边：

```python
from langgraph.prebuilt import create_react_agent
from langgraph.graph import StateGraph, MessagesState, START, END

llm = ChatOpenAI(model="gpt-4o")
tools = [search, calculator]

react_agent = create_react_agent(llm, tools, prompt="你是XX助手，基于工具结果回答")

# 父图里，sub-agent 就是一个 node
def call_react(state: MessagesState):
    out = react_agent.invoke({"messages": state["messages"]})
    return {"messages": out["messages"]}      # 子图结果回填父图 state

def router(state: MessagesState):
    return "react_node" if needs_react(state) else "normal_node"

builder = StateGraph(MessagesState)
builder.add_node("react_node", call_react)
builder.add_node("normal_node", call_normal)
builder.add_conditional_edges(START, router)  # router 返回的字符串 = 下一个节点名
builder.add_edge("react_node", END)
builder.add_edge("normal_node", END)
graph = builder.compile(recursion_limit=20)
```

### 5.3 方式二：手写 ReAct 子图（要控制细节时）

```python
from langgraph.prebuilt import ToolNode

def call_model(state: MessagesState):
    resp = llm.bind_tools(tools).invoke(state["messages"])   # "行动"决策
    return {"messages": [resp]}

def should_continue(state: MessagesState) -> str:
    return "tools" if state["messages"][-1].tool_calls else END

sub = StateGraph(MessagesState)
sub.add_node("agent", call_model)
sub.add_node("tools", ToolNode(tools))                  # 自动执行所有 tool_calls
sub.add_edge(START, "agent")
sub.add_conditional_edges("agent", should_continue)     # agent → tools 或 → END
sub.add_edge("tools", "agent")                          # 观察回流，形成闭环
react_graph = sub.compile()                             # 编译成子图

# 父图里仍然当 node 用（同方式一）
```

### 5.4 最容易踩的坑：状态映射

父图和子图的 state 不一样时，必须**显式映射**，别指望自动打通：

```python
def call_react(state: ParentState):
    child_input = {"messages": state["messages"], "task": state["user_intent"]}
    out = react_graph.invoke(child_input)
    return {"messages": out["messages"], "react_result": out.get("final_answer")}
```

### 5.5 命中条件（router）的两种写法

- **规则判断**：关键词、意图标签、上游节点打的标记 → 快、确定、省钱。
- **LLM 判断**：`llm.with_structured_output(Route)` 输出枚举（react / normal / other）→ 适合复杂路由。

router 返回的字符串必须能和 `add_conditional_edges` 里的 path_map 对上。

### 5.6 实践清单

- 工具报错回填成 error 消息，别抛异常中断图，让模型自己决定重试还是换工具。
- 设 `recursion_limit`，防止模型反复调工具死循环。
- 想看 ReAct 每一步：`graph.stream(..., subgraphs=True)`。
- 要断点 / 人工审批：compile 时挂 `checkpointer` + `interrupt_before`。

## 6. 怎么选

| 场景 | 推荐 |
|---|---|
| 模型支持原生 function calling | 一定用原生，别走纯 prompt 解析 |
| 工具少、逻辑简单、要可控 | 自己写 loop |
| 流程复杂、多分支、多 agent | LangGraph |
| 工具多且要跨项目复用 | 抽成 MCP |
| 不会写代码、做内部原型 | Coze / Dify |

**最推荐的起步组合**：LLM 原生 function calling + 自己写编排 loop + 普通函数映射表。先跑通，再按复杂度上框架或 MCP。

## 7. 建议的实现顺序

1. 单独跑通 ReAct 子图（方式一），确认工具调用正常。
2. 包一层父图，测通路由命中 + 状态回填。
3. 按需换成方式二，加自定义逻辑、错误回填、流式输出。
4. 最后做加固：死循环保护、日志、人工审批。

## 8. 可控性光谱：框架到底"不可控"在哪

"框架实现的 loop 不可控"要分情况看，可控性是一条光谱：

| 方式 | loop 谁在跑 | 可插拔点 | 可控性 |
|---|---|---|---|
| 托管 Agent（Assistants API / Coze / Dify） | 服务端黑盒 | 只能配工具和指令 | 最低 |
| 老式 LangChain AgentExecutor | 库封装好的循环 | 以 callback 观察为主 | 较低 |
| LangGraph create_react_agent | 显式子图 | 节点、边都能改，可插中断 | 高，接近自己写 |
| 自己写 loop | 你的代码 | 全部 | 最高 |

注意区分两件事：

- "LLM 提供的 Agent"（如 Assistants API）：loop 在服务端跑，最不可控。
- "LLM + function calling API"：loop 仍是你自己写的，完全可控。

LangGraph 的设计目标恰恰是"既有框架又可控"——图是显式声明的，每个节点、每条边都能改，还能在任意位置插中断。所以对 LangGraph 说"不可控"并不准确。

## 9. Human in the loop（HITL）

HITL = 在 agent 执行到某个点时暂停，等人工审批 / 修改 / 确认后再继续。最典型的场景是**工具调用前审批**（删除、支付、发邮件这类写操作）。

核心机制只有一件事：**把图的当前状态完整存下来并暂停；人工输入后，恢复状态继续执行。** 难点全在"状态持久化 + 中断恢复"，这也是为什么建议用框架而不是自己造。

### 用 LangGraph 实现（推荐）

三个关键组件：

- **Checkpointer**：持久化状态。开发用 `MemorySaver`，生产用 `PostgresSaver` / `SqliteSaver`。
- **`interrupt()`**：在节点里调用，暂停并把 payload 传给人工看。
- **`Command(resume=...)`**：恢复执行，把人工决定传回节点。

```python
from langgraph.checkpoint.memory import MemorySaver
from langgraph.types import interrupt, Command

def guarded_tools(state: MessagesState):
    last = state["messages"][-1]
    decision = interrupt({"tool_calls": last.tool_calls, "question": "是否执行？"})
    if decision == "reject":
        return {"messages": [ToolMessage(content="用户拒绝执行",
                                          tool_call_id=last.tool_calls[0]["id"])]}
    return ToolNode(tools).invoke(state)   # 批准 → 真正执行

builder = StateGraph(MessagesState)
builder.add_node("agent", call_model)
builder.add_node("tools", guarded_tools)
builder.add_edge(START, "agent")
builder.add_conditional_edges("agent", should_continue)
builder.add_edge("tools", "agent")
graph = builder.compile(checkpointer=MemorySaver())

config = {"configurable": {"thread_id": "session-1"}}
graph.invoke({"messages": [HumanMessage("删掉上周的临时文件")]}, config)  # 跑到 interrupt 暂停
graph.invoke(Command(resume="approve"), config)                          # 恢复继续
```

更简单的静态中断：compile 时传 `interrupt_before=["tools"]`，图会在 tools 节点执行前自动暂停，人工看完后 `graph.invoke(None, config)` 继续。新版更推荐节点内 `interrupt()`，可按条件暂停、传任意内容给人工。

### 自己实现 HITL 要做什么

不用框架的话，得自己搭：

1. 状态机 + 状态序列化到 DB（每轮循环都存）
2. 暂停条件判断，暂停后把任务标记为 `waiting_human`
3. 人工输入接口，读回状态、注入人工决定、继续 loop
4. thread / session 隔离、超时、并发控制

工作量不小且容易出一致性 bug，所以 HITL 基本是 LangGraph 的杀手级场景。

### 依赖清单

- `langgraph` + checkpointer（`MemorySaver` 开发 / `langgraph-checkpoint-postgres` 生产）
- `langgraph.types.interrupt` / `Command`
- 一个前端审批界面（展示 interrupt payload、收集 approve / reject / 修改）
- `thread_id` 贯穿前后端做会话关联

## 10. 常见误区速查（Q&A）

把容易绕晕的几个点集中澄清：

**Q：ReAct 是不是必须引入 LangChain？**
不是。ReAct 是"思考 → 调工具 → 观察 → 再思考"的范式，不是框架。核心循环自己写几十行就能实现（第 4 节）。LangChain / LangGraph 只是把这个循环封装好，附带记忆、回调、错误处理等能力。

**Q：在 prompt 里写清楚工具调用，模型就能准确调用吗？**
不够。准确调用靠三件事：① 工具定义清晰（description + 参数 Schema）；② 用原生 Function Calling（结构化输出，不靠文本解析）；③ system prompt 明确行为约束。纯 prompt 文本约定格式是兜底方案，容易格式错乱和参数编造。

**Q："自己写 / 框架 / LLM 自带"是不是三种互斥的实现方式？**
不是同一层的东西。LLM 自带 = 模型层能力（输出 tool_calls）；自己写 / 框架 = 编排层的两种做法（跑循环）。是组合关系，可以自由搭配。

**Q：直接调 Chat API，tools 是不是没法传？**
恰恰相反，Function Calling 就是 Chat API 的能力，`tools` 在这个请求里传（第 2.2、2.3 节）。只有模型本身不支持原生 function calling 时才走文本解析。

**Q：用框架实现的 loop 是不是就不可控？**
分情况（第 8 节）。托管 Agent 最不可控；LangGraph 的图是显式声明的，可控性接近自己写，还能任意插中断。

**Q：子图（sub-agent）和外层的 flow 会不会打架？**
不会。ReAct sub-agent 就是一个编译好的子图，在父图里当普通 node 用；父图等它内部循环跑完才继续，是嵌套关系，不是两套循环冲突（第 5.1 节）。

**Q：HITL 一定要用 LangGraph 吗？**
不强求，但它几乎是标配。自己实现要搞定状态序列化、暂停恢复、session 隔离、超时和并发控制，容易出一致性 bug；LangGraph 用 checkpointer + interrupt + Command(resume) 三件套就能搞定（第 9 节）。

## 11. 术语对照表

| 术语 | 含义 |
|---|---|
| Function Calling / Tool Use | 模型输出结构化工具调用请求的能力，OpenAI 系叫 Function Calling，Claude 叫 Tool Use |
| `tool_calls` / `tool_use` | 模型返回的"我要调工具"结构化字段 |
| `tool_call_id` | 一次工具调用的唯一 id，回填结果时必须对应 |
| `tool_choice` | 控制模型是否 / 必须 / 指定调哪个工具的参数 |
| ReAct | Reasoning + Acting，思考与行动交替的 agent 范式 |
| Agent Loop | 模型决策 → 执行工具 → 回填 → 再决策的循环 |
| Sub-agent / 子图 | 编译好、作为节点嵌入父图的独立 agent 图 |
| Checkpointer | 持久化图状态的组件，支撑暂停恢复和 HITL |
| HITL | Human in the loop，执行过程中引入人工审批 / 干预 |
| MCP | Model Context Protocol，标准化的工具定义与接入协议 |
| Router / 条件边 | 根据条件决定流程走向的节点 / 边 |
| `recursion_limit` | 图执行的最大步数，防止死循环 |
