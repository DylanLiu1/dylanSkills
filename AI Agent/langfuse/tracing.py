"""Agent 侧 instrumentation（埋点）：LangGraph 自动埋点 + 业务 span + 跨语言上下文传播。

三种方式（对应 Langfuse 官方 Instrumentation 章节）：
  1) langfuse.langchain.CallbackHandler  → LangGraph 节点/LLM/tool 自动 observation
  2) @observe()                          → 业务函数无侵入记录 input/output/耗时/异常
  3) start_as_current_observation()      → 显式控制范围与嵌套子 span

参考: docs/langfuse-observability-design.md §2.3–§2.7
"""

from __future__ import annotations

from typing import Any

from langfuse import get_client, observe, propagate_attributes
from langfuse.langchain import CallbackHandler
from opentelemetry.propagate import inject

# 一个进程一个 handler，挂到 LangGraph config.callbacks 即可自动埋点
langfuse_handler = CallbackHandler()


def trace_config(loop_run_id: str, case_id: str, thread_id: str,
                 created_by: str, mode: str) -> dict:
    """LangGraph invoke 的 config：callbacks + 业务 metadata + Checkpointer thread。

    langfuse_session_id 把整轮 Case Loop 归到同一个 session；
    其余键是 Langfuse 约定的 metadata 维度，便于过滤与交叉定位。
    """
    return {
        "configurable": {"thread_id": thread_id},
        "callbacks": [langfuse_handler],
        "metadata": {
            "langfuse_session_id": loop_run_id,
            "langfuse_user_id": created_by,
            "langfuse_tags": ["repair", "reflection", f"mode:{mode}"],
            "loop_run_id": loop_run_id,
            "case_id": case_id,
            "thread_id": thread_id,
        },
    }


async def invoke_repair_subgraph(repair_subgraph: Any, initial_state: dict,
                                 *, loop_run_id: str, case_id: str,
                                 thread_id: str, created_by: str,
                                 mode: str = "verify") -> dict:
    """带 trace 属性的子图调用。LangGraph 各 node 自动成为嵌套 observation。"""
    with propagate_attributes(
        trace_name="repair-case",
        session_id=loop_run_id,
        user_id=created_by,
        tags=["repair", f"mode:{mode}"],
    ):
        return await repair_subgraph.ainvoke(
            initial_state, config=trace_config(loop_run_id, case_id, thread_id,
                                               created_by, mode)
        )


# 若使用 LangGraph Server，在声明 graph 时固定挂 handler，省去每次传 callbacks：
# graph = graph_builder.compile().with_config({"callbacks": [langfuse_handler]})


@observe(name="case-loop")
async def run_case_loop(query: Any) -> Any:
    """外层 Case Loop：@observe 自动记录 input/output/耗时/异常。"""
    from subagents.case_loop import build_initial_state  # 既有实现

    lf = get_client()
    outcomes = []
    for case in query.cases:                       # 示意：真实实现是查询 + 去重
        thread_id = f"{query.loop_run_id}:{case.case_id}"
        # 每轮一个子 span，便于看某个 case 的耗时与结果
        with lf.start_as_current_observation(as_type="span", name="repair-case") as span:
            span.update(input={"case_id": case.case_id, "thread_id": thread_id})
            final = await invoke_repair_subgraph(
                repair_subgraph=None, initial_state=build_initial_state(case),
                loop_run_id=query.loop_run_id, case_id=case.case_id,
                thread_id=thread_id, created_by=query.created_by,
            )
            span.update(output={"status": final.get("status", "unknown")})
            outcomes.append(final)
    return {"loop_run_id": query.loop_run_id, "outcomes": outcomes}


@observe(name="run-test-tool")
async def run_test(case_id: str, mode: str, evidence_id: str | None,
                   trace_id: str, runner_client: Any) -> Any:
    """ToolRegistry 的 run_test 工具：与 kb_recall 等工具同构，只多一层观测。"""
    return await runner_client.execute(case_id=case_id, mode=mode,
                                       evidence_id=evidence_id, trace_id=trace_id)


def trace_headers(trace_id: str) -> dict:
    """注入 W3C Trace Context，把 Python 与 TS agent-runner 串成同一条 trace。

    X-Trace-Id 是既有业务链路（见 docs/agent-runner-design.md §6.2）；
    traceparent 由 OTel propagator 写入，TS 侧用 W3CTraceContextPropagator 提取。
    """
    headers = {"X-Trace-Id": trace_id}
    inject(headers)
    return headers


def score_verdict(verdict: Any) -> None:
    """把修复结果记成 score，供误修率 / 无效证据率看板使用。

    只上报结构化结果与 ID，绝不把 dom_neighborhood / 截图 / 原始日志塞进 trace。
    """
    lf = get_client()
    # BOOLEAN 分数必须显式声明 data_type，否则数值会被推断为 NUMERIC
    lf.score_current_trace(name="passed", value=1 if verdict.passed else 0,
                           data_type="BOOLEAN", comment=f"run_id={verdict.run_id}")
    if verdict.is_invalid:
        lf.score_current_trace(name="invalid_evidence", value=1,
                               data_type="BOOLEAN",
                               comment=verdict.error_summary[:200])
