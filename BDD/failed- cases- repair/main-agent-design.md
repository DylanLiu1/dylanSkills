# Easy Test Agent · 主 Agent 落地方案（方案 B · 企业级）

> 基于 `diagrams/agent-service-architecture.svg` 双通道架构：事件通道规则直达子 Agent，对话通道经主 Agent 意图路由后编排分发。Tool Registry / State / Audit 为所有 Agent 共用的支撑层。

---

## 1. 模块与架构图的对应关系

| 架构图模块 | 本方案落点 | 说明 |
|---|---|---|
| 事件通道（意图已知） | `POST /agent/event` + `EventMapResolver` | 事件类型查表直达，零 LLM |
| 对话通道（意图未知） | `POST /agent/chat` → RouterService | 唯一需要意图识别的入口 |
| 主 Agent（Router + Orchestrator） | `router/` + `orchestrator/` | 薄分发层，无业务逻辑 |
| 子 Agent × 4 | `subagents/` | 统一 `SubAgent` 契约，双通道共用 |
| Tool Registry | `tools/registry.py` | @tool 注册、权限白名单、审计钩子 |
| State · Redis | `state/session.py` | 会话态：多轮记忆、槽位、澄清状态 |
| State · Postgres | `state/task.py` | 任务态：修复工单状态机、断点恢复 |
| Audit · Trace | 中间件 `TelemetryMiddleware` + structlog | trace_id 全链路贯穿 |

## 2. 技术选型（框架清单）

| 用途 | 框架 | 对应架构图模块 | 选择理由 |
|---|---|---|---|
| Web 框架 | **FastAPI** | 两个入口端点 | 原生 async、Pydantic 集成、自动 OpenAPI 文档 |
| LLM 调用 | **openai** SDK（OpenAI-compatible）或 **litellm** | Router / 子 Agent 的 LLM 徽标 | litellm 可同时接 DeepSeek / Qwen / OpenAI，一套接口切换 provider，重试与超时内置 |
| 数据校验 | **Pydantic v2** | 全部边界 | RouterDecision、Tool 入参出参、配置校验 |
| 会话态 | **redis**（redis-py asyncio） | State · Redis | TTL 原生支持、异步客户端成熟 |
| 任务态 | **SQLAlchemy 2.0 (async) + asyncpg + Alembic** | State · Postgres | 迁移可回滚、乐观锁用 `UPDATE ... WHERE state=` |
| 日志/追踪 | **structlog** | Audit · Trace | 结构化 JSON、contextvars 自动带 trace_id |
| 后台任务 | **FastAPI BackgroundTasks 起步 → arq 进阶** | 修复任务异步执行 | arq 基于 Redis，幂等重试、死信队列，符合长任务诉求 |
| 向量召回 | 既有 KB 向量服务（HTTP 调用） | kb_recall 工具 | 不在 Agent 服务内自建向量库，工具只做转发 |
| 测试 | **pytest + pytest-asyncio**，LLM 层 mock | — | Router 用 golden set 回归，状态机用事务回滚 |

## 3. 项目结构

```
easy-test-agent/
├── main.py                     # FastAPI 入口：/agent/chat、/agent/event、/health
├── config.py                   # pydantic-settings 集中校验环境变量
├── schemas.py                  # Intent / RouterDecision / AgentRequest / AgentResponse
├── router/
│   ├── service.py              # RouterService：resolver 流水线 + 降级链
│   ├── resolvers.py            # EventMap / Rule / SemanticCache / LLM 四级
│   └── rules.yaml              # 关键词规则外置，运营可热更新
├── orchestrator/
│   ├── orchestrator.py         # 中间件链（洋葱模型）+ 上下文装配
│   ├── middlewares.py          # authz / budget / idempotency / telemetry / persist
│   └── clarify.py              # 澄清循环：槽位回填，不重复完整路由
├── subagents/
│   ├── base.py                 # SubAgent 抽象基类（ReAct 循环）
│   ├── smart_fill.py / chat_case.py / repair.py / import.py
├── tools/
│   ├── registry.py             # ToolRegistry + @tool 装饰器
│   ├── kb_recall.py / dsl_patch.py / live_validate.py
│   ├── impact.py / kb_write.py / escalate.py
├── state/
│   ├── session.py              # SessionStore（Redis）
│   └── task.py                 # TaskStore（Postgres 状态机）
├── llm/
│   └── client.py               # litellm 封装：路由用便宜模型，子 Agent 用强模型
└── tests/
    ├── golden_router.jsonl     # 50+ 标注语句，意图回归集
    └── ...
```

## 4. 核心数据模型（schemas.py）

所有跨边界的数据结构集中定义，Router 与 Orchestrator、子 Agent 之间只传这些类型：

```python
from enum import Enum
from pydantic import BaseModel, Field

class Intent(str, Enum):
    SMART_FILL = "smart_fill"
    CHAT_CASE  = "chat_case"
    REPAIR     = "repair"
    IMPORT     = "import"
    CLARIFY    = "clarify"

class RouterDecision(BaseModel):
    intent: Intent
    confidence: float = Field(ge=0, le=1)
    slots: dict[str, str] = {}            # case_id / element_id / 修改要求
    missing_slots: list[str] = []          # 澄清时缺什么
    clarify_question: str | None = None
    resolver: str = ""                     # 哪一级命中的：event/rule/cache/llm（审计用）

class AgentRequest(BaseModel):
    text: str = ""
    source: str | None = None              # smart_fill.ui / runner.failed / import.dsl
    session_id: str
    event_id: str | None = None            # 事件通道幂等键
    evidence: dict | None = None           # 失败事件附带的证据包

class AgentResponse(BaseModel):
    ok: bool
    summary: str = ""
    data: dict = {}                        # 候选元素 / DSL patch / 工单号
    clarify_question: str | None = None
    task_id: str | None = None             # 异步任务（修复）返回
    trace_id: str = ""
```

## 5. 主 Agent 实现

### 5.1 Router：四级 Resolver 流水线

每一级可能失灵，任何一级命中即返回；全链路失守走澄清，**绝不默认选一个意图**：

```python
# router/service.py
class RouteResolver(Protocol):
    name: str
    async def resolve(self, req: AgentRequest, sess: Session) -> RouterDecision | None: ...

class RouterService:
    def __init__(self, resolvers: list[RouteResolver], llm: LLMClient):
        self.pipeline = resolvers          # 顺序即优先级
        self._llm = llm

    async def route(self, req: AgentRequest, sess: Session) -> RouterDecision:
        # 澄清续轮：上一轮在等槽位，本轮只回填，不重新路由
        if sess.awaiting_clarify:
            return await ClarifyLoop.refill(req, sess)

        for r in self.pipeline:
            try:
                d = await asyncio.wait_for(r.resolve(req, sess), timeout=3)
            except asyncio.TimeoutError:
                log.warning("router.resolver_timeout", resolver=r.name); continue
            if d and d.confidence >= CFG.min_confidence:
                if d.missing_slots:        # 意图明确但槽位不足 → 进澄清
                    return ClarifyLoop.begin(d)
                return d
        return RouterDecision(intent=Intent.CLARIFY, confidence=0,
                              clarify_question="我没太理解你的意思，是想查询 case、修改步骤，还是修复失败的用例？",
                              resolver="fallback")
```

四级 Resolver 的职责与实现要点：

| 级 | Resolver | 逻辑 | 成本 |
|---|---|---|---|
| 1 | `EventMapResolver` | `source` 查静态映射表，confidence=1.0 | 零 |
| 2 | `RuleResolver` | 关键词规则从 `rules.yaml` 加载（含版本号，热更新），命中 confidence=0.85 | 零 |
| 3 | `SemanticCacheResolver` | 文本 embedding 与历史路由决策比对，余弦 > 0.95 直接复用 | 一次 embedding |
| 4 | `LLMResolver` | few-shot prompt + `RouterDecision` JSON Schema 约束输出，失败重试 1 次 | 一次 LLM（便宜模型） |

```python
# router/resolvers.py（LLM 级核心）
ROUTER_PROMPT = """你是测试平台的意图路由器。把用户的话分类为以下意图之一：
- smart_fill: 编辑器里补全某个步骤
- chat_case: 查询/解答/修改测试用例
- repair: 修复失败的测试用例或失效元素
- import: 导入录制元素
结合会话历史判断指代（"它/这个case"指什么）。输出 JSON。不确定时 confidence 给低。"""

class LLMResolver:
    name = "llm"
    async def resolve(self, req, sess) -> RouterDecision | None:
        resp = await self._llm.chat(
            model=CFG.router_model,                 # 如 deepseek-chat，便宜
            messages=[{"role": "system", "content": ROUTER_PROMPT},
                      *sess.recent_messages(6),
                      {"role": "user", "content": req.text}],
            response_format=RouterDecision,          # litellm 结构化输出
            temperature=0)
        d = RouterDecision.model_validate_json(resp)
        d.resolver = "llm"
        return d
```

### 5.2 澄清循环（clarify.py）

澄清不是一次性反问，而是一个**有状态的循环**，状态存在 Session 里：

```python
class ClarifyLoop:
    MAX_ROUNDS = 2

    @staticmethod
    async def begin(d: RouterDecision) -> RouterDecision:
        # 意图可信但缺槽位：生成针对性提问，并把意图暂存
        return RouterDecision(intent=Intent.CLARIFY, confidence=d.confidence,
                              missing_slots=d.missing_slots,
                              clarify_question=f"请问{SLOT_QUESTIONS[d.missing_slots[0]]}？",
                              slots=d.slots, resolver=d.resolver)

    @staticmethod
    async def refill(req: AgentRequest, sess: Session) -> RouterDecision:
        # 用户回答了上一轮的问题：只回填槽位，意图沿用暂存值
        answer = await extract_slot(req.text, sess.pending_missing[0])   # 一次小 LLM 调用或规则
        sess.slots[sess.pending_missing[0]] = answer
        sess.clarify_rounds += 1
        if any(s not in sess.slots for s in sess.required_slots):        # 还缺
            if sess.clarify_rounds >= ClarifyLoop.MAX_ROUNDS:
                sess.clear_clarify()
                return RouterDecision(intent=Intent.CLARIFY, confidence=0,
                                      clarify_question="还是不确定，已转人工处理", resolver="clarify_over")
            return ClarifyLoop.begin(RouterDecision(
                intent=sess.pending_intent, confidence=1.0,
                slots=sess.slots, missing_slots=[s for s in sess.required_slots if s not in sess.slots]))
        decision = RouterDecision(intent=sess.pending_intent, confidence=1.0,
                                  slots=sess.slots, resolver="clarify_refill")
        sess.clear_clarify()
        return decision
```

关键点：澄清轮**不重新走完整路由**——用户回答「是登录页那个」时若重新分类，很可能被误判成 `chat_case`。

### 5.3 Orchestrator：中间件链 + 上下文装配

```python
# orchestrator/orchestrator.py
class Middleware(Protocol):
    async def __call__(self, ctx: RunContext, call_next) -> AgentResponse: ...

class Orchestrator:
    def __init__(self, router: RouterService, agents: dict[Intent, SubAgent],
                 session: SessionStore, tasks: TaskStore):
        self._router, self._agents = router, agents
        self._session, self._tasks = session, tasks
        self._chain = self._compose([
            IdempotencyMiddleware(),   # event_id 去重（事件通道）
            AuthzMiddleware(),         # 意图级权限：该用户能触发 repair 吗
            BudgetMiddleware(),        # 会话级 token/调用预算
            TelemetryMiddleware(),     # trace_id 贯穿 + 全链路打点
            PersistMiddleware(tasks),  # repair 意图创建 Task 行，状态机启动
        ])

    async def handle(self, req: AgentRequest) -> AgentResponse:
        sess = await self._session.load(req.session_id)
        decision = await self._router.route(req, sess)
        ctx = RunContext(req=req, sess=sess, decision=decision,
                         trace_id=req.trace_id or new_trace_id())
        resp = await self._chain(ctx, self._invoke_agent)
        await self._session.save(sess)      # 会话回写（含槽位/澄清状态）
        return resp

    def _compose(self, mws) -> Callable:
        async def terminal(ctx): return AgentResponse(ok=True)
        for mw in reversed(mws):
            terminal = functools.partial(self._wrap, mw, terminal)
        return terminal

    async def _invoke_agent(self, ctx: RunContext) -> AgentResponse:
        if ctx.decision.intent is Intent.CLARIFY:
            return AgentResponse(ok=True, clarify_question=ctx.decision.clarify_question,
                                 trace_id=ctx.trace_id)
        if ctx.decision.intent is Intent.REPAIR:      # 修复走异步任务，不同步等
            task_id = await self._tasks.create(ctx)
            return AgentResponse(ok=True, task_id=task_id,
                                 summary="已创建修复工单，完成后通知", trace_id=ctx.trace_id)
        agent = self._agents[ctx.decision.intent]
        return await asyncio.wait_for(agent.run(ctx), timeout=120)
```

中间件示例（每个只干一件事）：

```python
# orchestrator/middlewares.py
class BudgetMiddleware:
    async def __call__(self, ctx, call_next):
        used = await ctx.sess.get_metric("tokens_used")
        if used > CFG.session_budget:
            return AgentResponse(ok=False, summary="本会话额度已用完，请稍后再试")
        return await call_next(ctx)

class PersistMiddleware:
    def __init__(self, tasks): self._tasks = tasks
    async def __call__(self, ctx, call_next):
        resp = await call_next(ctx)
        if ctx.decision.intent is Intent.REPAIR and resp.ok:
            await self._tasks.transit(resp.task_id, TaskState.TRIAGED,
                                      evidence={"decision": ctx.decision.model_dump()})
        return resp
```

## 6. Tool Registry 设计

### 6.1 设计原则

1. **工具 = 强类型函数**：入参出参都是 Pydantic 模型，LLM 幻觉参数在 `model_validate` 处直接拦下，错误信息回给模型重试而非抛异常。
2. **权限双重白名单**：`agent 白名单`（哪个子 Agent 能用哪些工具）+ `writes_db 标记`（写库工具单独管控）。
3. **schema 自动生成**：注册时由 Pydantic 模型自动生成 function calling 定义，杜绝手写 JSON schema 与代码不一致。
4. **调用全审计**：每次调用记录 agent 名、参数、耗时、结果摘要，挂 trace_id。

### 6.2 实现

```python
# tools/registry.py
from dataclasses import dataclass
from pydantic import BaseModel

@dataclass
class Tool:
    name: str
    description: str
    args_model: type[BaseModel]              # 入参模型
    fn: Callable                              # async (args, ctx) -> BaseModel
    writes_db: bool = False                   # 写库工具，受白名单强管控
    timeout: float = 30.0

class ToolRegistry:
    def __init__(self):
        self._tools: dict[str, Tool] = {}

    def register(self, tool: Tool):
        if tool.name in self._tools:
            raise ValueError(f"duplicate tool: {tool.name}")
        self._tools[tool.name] = tool

    def schemas(self, names: list[str]) -> list[dict]:
        """按子 Agent 的白名单生成 function calling 定义"""
        return [{"type": "function", "function": {
                    "name": t.name, "description": t.description,
                    "parameters": t.args_model.model_json_schema()}}
                for n in names if (t := self._tools.get(n))]

    async def call(self, name: str, raw_args: dict, ctx: "RunContext") -> str:
        """统一入口：校验 → 超时 → 执行 → 审计。失败返回错误文本给模型，不抛异常"""
        t = self._tools.get(name)
        if t is None:
            return f"Error: unknown tool {name}"
        if t.writes_db and not ctx.allow_write:      # 写权限在 RunContext 装配时决定
            return "Error: write not permitted for this agent"
        try:
            args = t.args_model.model_validate(raw_args)
            result = await asyncio.wait_for(t.fn(args, ctx), timeout=t.timeout)
            log.info("tool.call", name=name, agent=ctx.agent_name,
                     trace_id=ctx.trace_id, ms=...)
            return result.model_dump_json()
        except ValidationError as e:
            return f"Error: invalid arguments, {e.errors()[:3]}"   # 回给模型修正
        except asyncio.TimeoutError:
            return f"Error: tool {name} timed out"
        except Exception as e:
            log.error("tool.fail", name=name, error=str(e), trace_id=ctx.trace_id)
            return f"Error: {name} failed, try another approach or escalate"
```

### 6.3 工具定义示例

```python
# tools/kb_recall.py
class RecallArgs(BaseModel):
    scope: str = Field(description="page 或 component 名称，如 login")
    semantic: str = Field(description="元素或步骤的语义描述")
    top_k: int = Field(default=8, le=20)

class RecallResult(BaseModel):
    candidates: list[Candidate]     # 每条含 element_id / locator / desc / score

async def kb_recall(args: RecallArgs, ctx: RunContext) -> RecallResult:
    r = await httpx_client.post(f"{CFG.kb_service}/recall", json=args.model_dump())
    return RecallResult.model_validate(r.json())

registry.register(Tool(
    name="kb_recall",
    description="从 Test Case KB 与 UI 元素 KB 双路向量召回候选元素，用于补全、查询、修复对齐",
    args_model=RecallArgs, fn=kb_recall, writes_db=False))

# tools/kb_write.py —— 写库工具：受 agent 白名单 + 字段白名单双重限制
class WriteArgs(BaseModel):
    element_id: str
    new_locators: list[Locator]
    reason: str = Field(description="修改依据，将进入审批单")

registry.register(Tool(
    name="kb_write",
    description="将修复后的定位器写回 UI 元素 KB（走双库事务与审批流）",
    args_model=WriteArgs, fn=kb_write, writes_db=True))
```

### 6.4 白名单装配（与子 Agent 绑定）

```python
AGENT_TOOLS = {
    "smart_fill": ["kb_recall", "dsl_patch"],
    "chat_case":  ["kb_recall", "dsl_patch", "escalate"],     # 无 kb_write：对话不能直写库
    "repair":     ["kb_recall", "live_validate", "kb_write", "escalate"],
    "import":     ["kb_recall", "kb_write", "escalate"],
}
# RunContext.allow_write = "kb_write" in AGENT_TOOLS[agent.name]
```

## 7. 会话（Session）实现

会话态全部放 Redis，Key 为 `session:{session_id}`，**一个 Hash 存结构化状态 + 一个 List 存消息**，整体 TTL 24 小时（每次访问续期）：

```python
# state/session.py
import json
from redis.asyncio import Redis

class Session:
    """内存对象 ↔ Redis Hash 的映射，save() 时整体写回"""
    messages: list[dict]        # [{role, content, ts}]，最多保留最近 30 条
    slots: dict[str, str]       # 跨轮槽位：case_id / element_id ...
    # 澄清状态
    awaiting_clarify: bool
    pending_intent: Intent | None
    pending_missing: list[str]
    clarify_rounds: int
    required_slots: list[str]
    metrics: dict[str, int]     # tokens_used / llm_calls / tool_calls

class SessionStore:
    def __init__(self, redis: Redis): self._r = redis

    async def load(self, sid: str) -> Session:
        raw = await self._r.hgetall(f"session:{sid}")
        if not raw:
            return Session()                        # 新会话
        sess = Session.model_validate_json(raw["state"])
        sess.messages = json.loads(raw.get("messages", "[]"))[-30:]   # 裁剪：防上下文无限膨胀
        return sess

    async def save(self, sid: str, sess: Session):
        async with self._r.pipeline(transaction=True) as p:
            p.hset(f"session:{sid}", mapping={
                "state": sess.model_dump_json(exclude={"messages"}),
                "messages": json.dumps(sess.messages[-30:], ensure_ascii=False)})
            p.expire(f"session:{sid}", 86400)        # 滑动续期
            await p.execute()
```

会话的三个关键机制：

1. **指代解析**：`recent_messages(6)` 随请求进入 Router 的 LLM 上下文，「修一下它」中的「它」由 Router 结合历史解析进 `slots.case_id`；解析结果写回 `sess.slots`，下一轮继续可用。
2. **消息裁剪**：只保留最近 30 条（约 6-10 轮）。超出直接丢弃而不是摘要——测试平台的对话很少超过 5 轮，摘要反而引入噪声。
3. **澄清状态**：`awaiting_clarify / pending_intent / pending_missing` 三个字段构成澄清循环的全部状态，崩溃后从 Redis 恢复，用户无感知。

多轮数据流示意：

```
轮1  「帮我修一下昨天失败的 case」
     → Router(LLM)：intent=repair，slots={time:昨天}，missing=[case_id]
     → 澄清：「是哪个 case？CASE-1023 登录流程吗？」
     → Session: awaiting_clarify=true, pending_intent=repair
轮2  「对，就是那个」
     → ClarifyLoop.refill：slots={case_id:CASE-1023}（从澄清问题里提取的候选）
     → 齐了 → Repair Agent（异步任务）→ 返回 task_id
```

## 8. 端点与修复任务化

```python
# main.py
app = FastAPI()

@app.post("/agent/chat")
async def chat(req: AgentRequest):
    return await orchestrator.handle(req)          # 对话通道

@app.post("/agent/event")
async def event(req: AgentRequest):
    req.source 已含事件类型 → EventMapResolver 直达，零 LLM
    return await orchestrator.handle(req)

@app.post("/agent/task/{task_id}/callback")        # arq worker 完成后回调
async def task_callback(task_id: str, result: dict):
    await tasks.transit(task_id, TaskState.VERIFIED, evidence=result)
```

修复类请求由 `PersistMiddleware` 创建 Task 行后交给 **arq worker** 异步执行（Playwright live 校验 + 隔离回归可能耗时数分钟，不能占用 HTTP worker）。Task 状态机流转全部走 `TaskStore.transit()` 的 CAS 乐观锁：

```python
# state/task.py
ALLOWED = {"FAILED": {"TRIAGED"}, "TRIAGED": {"RECALLED", "ESCALATED"},
           "RECALLED": {"ALIGNED", "ESCALATED"}, ...}

async def transit(self, task_id: str, to: TaskState, evidence: dict):
    res = await self._db.execute(
        update(Task).where(Task.id == task_id,
                           Task.state.in_(ALLOWED_MAP[current]))   # CAS
        .values(state=to))
    if res.rowcount == 0:
        raise ConcurrentTransition(task_id)     # 并发冲突：告警而非覆盖
    await self._audit.append(task_id, to, evidence)
```

## 9. 配置与观测

```python
# config.py（pydantic-settings，启动即校验，缺一个变量 refuse to start）
class CFG(BaseSettings):
    router_model: str = "deepseek-chat"          # 便宜模型做路由
    agent_model: str = "qwen-max"                # 强模型做子 Agent 判断
    min_confidence: float = 0.7
    session_budget: int = 50_000                 # 单会话 token 预算
    kb_service: str
    redis_url: str
    database_url: str
    model_config = SettingsConfigDict(env_file=".env")
```

观测三件套：structlog 输出 JSON 日志（contextvars 自动注入 trace_id）；每次路由决策落一条 `router.decision`（含 resolver、confidence、slots——这是调规则和 prompt 的核心依据）；Prometheus 指标：路由各级命中率、LLM 延迟、工具失败率、修复任务各状态停留时长。

## 10. 测试与交付顺序

| 步骤 | 内容 | 验收 |
|---|---|---|
| 1 | schemas + ToolRegistry + mock LLM | 单测全绿；幻觉参数被校验层拦截 |
| 2 | RouterService 四级 + golden set | `tests/golden_router.jsonl` 50 条标注语句，意图准确率 ≥ 90% |
| 3 | SessionStore + 澄清循环 | 多轮指代用例：轮 2 不被重新路由 |
| 4 | Orchestrator 中间件链 | 预算超限、重复 event_id、无权限三个用例各自短路 |
| 5 | event 通道端到端（Smart Fill，无 LLM） | curl 冒烟通过 |
| 6 | chat 通道 + Repair 任务化 | 集成测试用真实 Postgres + 事务回滚 |

## 11. 演进开关

方案 B 内置了降级路径，投产时可按流量逐步启用：

- 语义缓存（第 3 级 resolver）默认**关**——流量小时省不了几个钱，先攒数据
- 规则外置 `rules.yaml` 第一天就要有——运营加词不该发版
- arq 异步任务在修复链路第一天就要有——同步等 Playwright 必超时
- BudgetMiddleware 阈值先设宽松，观察两周真实消耗再收紧

## 12. Repair 分发与 Reflection 子图（衔接）

main agent 判定 `intent=repair` 后只做分发，修复逻辑全部在 **repair 子 agent** 内：它是父图里的一个子图 node，内部用 **Reflection / Evaluator-Optimizer** 带环图编排，环上挂 HITL 审批门。三种入口汇聚到同一分发点：

- 对话通道：`RouterService(LLM) → intent=repair`（本文件 §5、§7）
- 事件通道：`runner.failed → EventMapResolver`，零 LLM 直达（本文件 §5）
- 查询通道：搜索 failed test case → 得到 case 列表 → **Case Loop**（外层薄循环，顺序逐个调用 repair 子 agent），每 case 独立 `thread_id` + Checkpointer，汇总 `RepairReport`

只有两层循环、没有编排器：外层是确定性 `for` 循环（无状态、不并发、不聚合），内层是单 case 的 Reflection 带环图。串行消除了同一元素的并发写冲突，因此不再需要 `RepairBatch` 状态机、按 `element_id` 聚合、`Send` 分发、分片预算与熔断。

关键约定（完整设计见 `docs/testcase-auto-repair-agent-design.md`，架构图见 `diagrams/testcase-repair-loop.svg`）：

- **runner 是独立 Agent，以 tool 契约暴露**（Agent-as-Tool），且是 Reflection 的 **Evaluator**：内部自主决定怎么执行与采集证据，对外由 `RunVerdict` 固定 schema，不参与修复决策。
- **应用修复后必须再次调用 runner 验证**，`should_continue` 只基于 `verdict_after` 与 `verdict_before` 对比，绝不读修复前的旧 `verdict`。
- **HITL 按规则触发而非常驻**：低风险高置信自动放行，中风险审批，硬边界（改断言 / 环境类失败 / 低置信）直接 `ESCALATED`；审批按单 case `thread_id` 独立触发，`interrupt()` 不阻塞循环，回调用 `Command(resume=...)` 恢复。

因此 §6.4 的白名单需追加 `run_test`（只读、Agent-as-Tool），`repair` 的工具集为 `[run_test, kb_recall, live_validate, impact_analyze, kb_write, escalate]`，其中 `kb_write` 仍受 `writes_db` + 审批闸门双控。
