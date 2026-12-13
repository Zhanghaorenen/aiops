"""The platform entry point. Business keys and credentials are never graph state."""

from langgraph.graph import END, START, StateGraph

from ..telemetry import graph_config, traced
from .graph_agent import GraphAgent
from .multi_agent.budget import Budget, BudgetExceeded
from .multi_agent.schemas import AgentResult
from .multi_agent.state import SupervisorState
from .multi_agent.supervisor import MultiAgentSupervisor


class DispatchState(SupervisorState, total=False):
    monitoring: AgentResult
    workload: AgentResult
    knowledge: AgentResult


class DurableBudget(Budget):
    def __init__(self, seconds, saver):
        super().__init__(seconds)
        self.saver = saver

    async def claim(self):
        async with self.lock, self.saver.locked() as db:
            row = await db.require(
                "SELECT tool_calls FROM ai_graph_thread WHERE thread_id=:t",
                t=self.saver.thread,
            )
            if row["tool_calls"] >= 12 or self.remaining() <= 0.001:
                raise BudgetExceeded("REQUEST_BUDGET_EXHAUSTED")
            self.total = row["tool_calls"] + 1
            await db.run(
                "UPDATE ai_graph_thread SET tool_calls=:n WHERE thread_id=:t",
                n=self.total,
                t=self.saver.thread,
            )


def compile_supervisor(supervisor, saver):
    """Independent channels allow LangGraph to retain successful siblings on retry."""
    supervisor.durable_budget = True
    supervisor.budget = (
        DurableBudget(supervisor.timeout, saver)
        if saver
        else Budget(supervisor.timeout)
    )
    graph = StateGraph(DispatchState)

    async def plan(state):
        update = await supervisor.plan(state)
        if not update["plan"].clarification:
            ctx = await supervisor.agent_context(state)
            update["private_preferences"] = ctx.get("untrusted_preferences", [])
        return update

    def dispatch(state):
        if state["plan"].clarification:
            return "clarification"
        names = [
            t.agent + "_agent" for t in state["plan"].tasks if not state.get(t.agent)
        ]
        if not names:
            return "collect"
        return names if state["execution_mode"] == "parallel" else names[0]

    def node(name):
        async def execute(state):
            tasks = state["plan"].tasks
            task = next(t for t in tasks if t.agent == name)
            context = {
                "question": state["question"],
                "history": state["history"][-10:],
                "untrusted_preferences": state.get("private_preferences", []),
            }
            if state["execution_mode"] == "sequential":
                context["previous_results"] = [
                    state[t.agent].model_dump() for t in tasks if state.get(t.agent)
                ]
            result = await supervisor.execute_one(task, context)
            return {name: result}

        return execute

    async def collect(state):
        results = {t.agent: state[t.agent] for t in state["plan"].tasks}
        total = supervisor.budget.total
        if saver:
            async with saver.locked() as db:
                total = (
                    await db.require(
                        "SELECT tool_calls FROM ai_graph_thread WHERE thread_id=:t",
                        t=saver.thread,
                    )
                )["tool_calls"]
        return {"agent_results": results, "tool_calls_total": total}

    graph.add_node("plan", traced("supervisor.plan")(plan))
    graph.add_edge(START, "plan")
    graph.add_conditional_edges("plan", dispatch)
    for name in ("monitoring", "workload", "knowledge"):
        graph.add_node(name + "_agent", node(name))
        graph.add_conditional_edges(
            name + "_agent",
            lambda s: "collect" if s["execution_mode"] == "parallel" else dispatch(s),
        )
    graph.add_node("collect", collect)
    for name in (
        "clarification",
        "merge_results",
        "synthesize",
        "validate",
        "finalize",
    ):
        graph.add_node(name, traced("supervisor." + name)(getattr(supervisor, name)))
    graph.add_edge("clarification", END)
    for source, target in zip(
        ("collect", "merge_results", "synthesize", "validate", "finalize"),
        ("merge_results", "synthesize", "validate", "finalize", END),
    ):
        graph.add_edge(source, target)
    return graph.compile()


def main_graph(chat, incident, saver=None):
    def route(state):
        kind = state["kind"]
        if saver and saver.lease.kind != kind:
            raise ValueError("Graph lease mismatch")
        return kind

    graph = StateGraph(dict)
    graph.add_node("chat", chat)
    graph.add_node("incident", incident)
    graph.add_conditional_edges(START, route, {"CHAT": "chat", "INCIDENT": "incident"})
    graph.add_edge("chat", END)
    graph.add_edge("incident", END)
    return graph.compile(checkpointer=saver, name="AIOps")


class Workflow:
    def __init__(self, chat, incident, saver):
        self.chat = chat
        self.saver = saver
        if isinstance(chat, MultiAgentSupervisor):
            child = compile_supervisor(chat, saver)
        elif isinstance(chat, GraphAgent):
            child = chat.graph
        else:
            # The adaptive router already implements its own escalation and streaming policy.
            from langgraph.config import get_stream_writer

            async def adaptive(state):
                if not state["streaming"]:
                    return {
                        "final_answer": await chat.answer(
                            state["question"], state["history"]
                        )
                    }
                writer = get_stream_writer()
                tokens = []
                async for event in chat.astream(state["question"], state["history"]):
                    if event.get("type") == "token":
                        tokens.append(event["text"])
                    writer(event)
                return {"final_answer": "".join(tokens)}

            child = (
                StateGraph(dict)
                .add_node("adaptive", adaptive)
                .add_edge(START, "adaptive")
                .add_edge("adaptive", END)
                .compile()
            )
        self.graph = main_graph(child, incident.graph, saver)
        self.config = graph_config(
            "AIOps", {"recursion_limit": 48, **(saver.config() if saver else {})}
        )

    async def prepare(self, state):
        if self.saver:
            if self.saver.lease.kind != state["kind"]:
                raise ValueError("Graph lease mismatch")
            if await self.saver.aget_tuple(self.config):
                snap = await self.graph.aget_state(self.config)
                if not snap.next:
                    return None, snap.values
                return None, None
            if state["kind"] == "INCIDENT":
                legacy = await self.saver.aget_tuple(self.saver.config("legacy"))
                if legacy:
                    await self.graph.ainvoke(
                        state,
                        self.config,
                        interrupt_before=["incident"],
                        durability="sync",
                    )
                    return None, None
        return state, None

    async def investigate(self, **fields):
        data, done = await self.prepare({"kind": "INCIDENT", **fields})
        result = done or await self.graph.ainvoke(data, self.config, durability="sync")
        return result["report"]

    async def prepare_chat(self, question, history, streaming):
        if isinstance(self.chat, MultiAgentSupervisor):
            state = self.chat.initial(question, history)
        elif isinstance(self.chat, GraphAgent):
            state = self.chat._initial_state(question, history, streaming)
        else:
            state = {"question": question, "history": history, "streaming": streaming}
        return await self.prepare({"kind": "CHAT", **state})

    @staticmethod
    def text(result):
        return (
            result["final_answer"]
            if "final_answer" in result
            else result["messages"][-1].content
        )

    async def answer(self, question, history):
        data, done = await self.prepare_chat(question, history, False)
        result = done or await self.graph.ainvoke(data, self.config, durability="sync")
        return self.text(result)

    async def astream(self, question, history):
        data, done = await self.prepare_chat(question, history, True)
        if done:
            yield {"type": "token", "text": self.text(done)}
            return
        emitted = False
        async for path, event in self.graph.astream(
            data, self.config, stream_mode="custom", subgraphs=True, durability="sync"
        ):
            if len(path) > 1 or event.get("type") == "token" and "agent" in event:
                continue
            emitted |= event.get("type") == "token"
            yield event
        if not emitted and self.saver:
            snap = await self.graph.aget_state(self.config)
            yield {"type": "token", "text": self.text(snap.values)}
