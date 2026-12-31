"""Subclassable HITL handlers shared by native agent, model and tool stages.

Handlers describe business decisions. Middleware owns checkpointed preparation,
interrupts, answer collection and the original tool's execution.
"""

import asyncio
import inspect
import json
from collections import OrderedDict
from collections.abc import AsyncIterator, Callable, Collection
from contextlib import asynccontextmanager
from copy import deepcopy
from dataclasses import dataclass, replace
from functools import partial
from hashlib import sha256
from pathlib import Path
from typing import Annotated, Any, Literal, NotRequired
from uuid import uuid4

from langchain.agents import AgentState
from langchain.agents.middleware import AgentMiddleware
from langchain.agents.middleware.types import PrivateStateAttr, hook_config
from langchain.tools import ToolRuntime
from langchain_core.messages import AIMessage, HumanMessage, RemoveMessage, ToolMessage
from langchain_core.runnables.config import patch_config, set_config_context
from langchain_core.tools import tool
from langgraph._internal._constants import CONFIG_KEY_CALL, CONFIG_KEY_READ, CONFIG_KEY_RESUMING
from langgraph.channels.binop import BinaryOperatorAggregate
from langgraph.channels.delta import DeltaChannel
from langgraph.config import get_config
from langgraph.func import task
from langgraph.graph.message import REMOVE_ALL_MESSAGES
from langgraph.types import Command
from pydantic import BaseModel, ConfigDict, Field, JsonValue, field_validator
from typing_extensions import TypedDict

from dataagent.config.declarations import (
    HITLConfig,
    HITLPolicySpec,
    HITLStage,
    PluginSpec,
)
from dataagent.extensions.hitl_answers import (
    AnswerRequest,
    AnswerService,
    HITLPolicyRecord,
    HITLRecord,
    HITLResumeRecord,
    ModelQuestion,
    PolicyQuestion,
    PolicyRef,
    build_record,
    collect_answer,
    format_hitl_question,
    normalize_question,
    task_query,
    tool_interaction_id,
)
from dataagent.extensions.loading import PythonLoader, contained_path

_HITL_TASK_PREFIXES = (
    "hitl_prepare_",
    "hitl_question_",
    "hitl_answer_request_",
    "hitl_auto_answer_",
    "hitl_resume_",
    "hitl_execute_",
)


class HITLCheckpointIncompatibleError(ValueError):
    """A saved HITL plan cannot be replayed by this version."""

    error_code = "HITL_CHECKPOINT_INCOMPATIBLE"


class HITLTaskEventFilter:
    """Keep checkpoint tasks and private policy work out of one AG-UI stream."""

    def __init__(self):
        self._private_runs: set[str] = set()

    def hidden(self, event: dict) -> bool:
        # A handler or resolver can run its own model. Its callbacks have different
        # names, so match their ancestry rather than guessing from namespace depth.
        if self._private_runs and not self._private_runs.isdisjoint(event.get("parent_ids") or ()):
            return True
        kind = event.get("event")
        if kind not in {"on_chain_start", "on_chain_stream", "on_chain_end"}:
            return False
        name = event.get("name")
        if not (
            isinstance(name, str)
            and name.startswith(_HITL_TASK_PREFIXES)
            and (event.get("metadata") or {}).get("langgraph_node") == name
        ):
            return False

        # hitl_execute wraps the actual tool, including any delegated subagent.
        # Hide only that wrapper and let its children through unchanged.
        run_id = event.get("run_id")
        if run_id and not name.startswith("hitl_execute_"):
            if kind == "on_chain_start":
                self._private_runs.add(run_id)
            elif kind == "on_chain_end":
                self._private_runs.discard(run_id)
        return True


class _Model(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, strict=True)


class TriggerDecision(_Model):
    triggered: bool = True
    reason: str = ""
    payload: dict[str, JsonValue] = Field(default_factory=dict)


class InteractionRequest(_Model):
    question: str = Field(min_length=1)
    options: list[str] = Field(default_factory=list)

    @field_validator("question")
    @classmethod
    def nonblank_question(cls, value):
        if not value.strip():
            raise ValueError("Interaction question must not be blank")
        return value


class ResumeDecision(_Model):
    action: Literal["continue", "replan", "reject"] = "replan"
    message: str | None = None
    # Until a separate response handler is introduced, resume_handler may also
    # propose business updates. Only the middleware commits those updates.
    state_update: dict[str, JsonValue] = Field(default_factory=dict)

    @field_validator("state_update")
    @classmethod
    def business_fields_only(cls, value):
        if {
            "messages",
            "hitl_history",
            "hitl_feedback",
            "hitl_model_redirects",
            "jump_to",
        } & value.keys():
            raise ValueError("HITL handlers cannot update framework state directly")
        return value


@dataclass(frozen=True)
class HITLContext:
    """Detached state and stage-specific data; runtime exposes borrowed host services."""

    state: dict[str, Any]
    runtime: Any
    tool_call: dict[str, Any] | None
    policy_id: str
    event: HITLStage = "before_tool"
    decision: TriggerDecision | None = None
    interaction: InteractionRequest | None = None
    answer: str | None = None
    tool_result: ToolMessage | Command | None = None


class HITLHandler:
    """Override only the required methods, with def or async def.

    Instances are shared across calls: keep interaction state in context/checkpoints,
    not self. Methods must be pure/idempotent because resume handlers can replay.
    """

    def trigger_policy(self, context: HITLContext, *, params: dict) -> TriggerDecision:
        """Every matching invocation triggers unless a subclass decides otherwise."""
        return TriggerDecision()

    def interaction_builder(self, context: HITLContext, *, params: dict) -> InteractionRequest:
        """Use a configured question/options, falling back to a generic question."""
        return InteractionRequest(
            question=params.get("question", "请补充需要确认的信息。"),
            options=params.get("options", []),
        )

    def resume_handler(self, context: HITLContext, *, params: dict) -> ResumeDecision:
        """Feed the answer back to the model without silently changing business state."""
        return ResumeDecision(
            message=f"用户反馈：{context.answer}\n请结合反馈重新推理，再决定后续操作。",
        )


@dataclass(frozen=True)
class HITLPolicy:
    spec: HITLPolicySpec
    handler: HITLHandler
    namespace: str = "main"

    @property
    def id(self):
        return f"{self.namespace}/{self.spec.id}"

    def reference(self) -> PolicyRef:
        return {"policy_id": self.id, "policy_version": self.spec.version, "at": self.spec.at}


def _merge_history(current, updates):
    return {**(current or {}), **updates}


def _merge_feedback(current, updates):
    return {
        key: value for key, value in _merge_history(current, updates).items() if value is not None
    }


def _merge_redirects(current, updates):
    return {key: True for key, active in _merge_history(current, updates).items() if active}


class HITLHistoryState(TypedDict):
    """Completed interactions belong to the session, independent of active policies."""

    hitl_history: NotRequired[Annotated[dict[str, HITLRecord], PrivateStateAttr, _merge_history]]


class HITLState(AgentState, HITLHistoryState):
    hitl_model_redirects: NotRequired[
        Annotated[dict[str, bool], PrivateStateAttr, _merge_redirects]
    ]
    hitl_feedback: NotRequired[Annotated[dict[str, str | None], PrivateStateAttr, _merge_feedback]]


def _feedback_message(identity: str, content: str) -> HumanMessage:
    return HumanMessage(id=identity, content=content, additional_kwargs={"hitl_feedback": True})


def _defer_feedback(messages: list[HumanMessage]) -> dict:
    return {"hitl_feedback": {message.id: message.content for message in messages}}


def _feedback_writes(event, state) -> list[dict]:
    deferred = state.get("hitl_feedback")
    if not deferred or event not in {"before_agent", "before_model"}:
        return []
    feedback = [_feedback_message(identity, text) for identity, text in deferred.items()]
    writes = []
    if event == "before_agent":
        # The new input is already in state. Move it after the previous turn's feedback.
        messages = state["messages"]
        start = len(messages)
        while start and isinstance(messages[start - 1], HumanMessage):
            start -= 1
        incoming = messages[start:]
        if incoming and all(m.id for m in incoming):
            # Reusing IDs in a single add_messages write would replace inputs in place.
            writes.append({"messages": [RemoveMessage(id=m.id) for m in incoming]})
        elif incoming:
            # SDK messages without IDs cannot be moved individually.
            feedback = [RemoveMessage(id=REMOVE_ALL_MESSAGES), *messages[:start], *feedback]
        feedback.extend(incoming)
    # Within a turn, before_model appends feedback after all parallel tool results.
    writes.append({"messages": feedback, "hitl_feedback": dict.fromkeys(deferred)})
    return writes


def _feedback_text(question: PolicyQuestion, answer: str, resume: ResumeDecision) -> str:
    lines = [f"问题：\n{question['message']}"]
    if question["options"]:
        lines.append("候选选项：\n" + "\n".join(question["options"]))
    lines.append(f"用户回答：\n{answer}")
    if resume.message:
        lines.append(f"处理说明：\n{resume.message}")
    return "\n\n".join(lines)


def _skipped_tool(call, action: str) -> ToolMessage:
    return ToolMessage(
        name=call["name"],
        tool_call_id=call["id"],
        status="error",
        content="本次工具调用已被拒绝。"
        if action == "reject"
        else "本次工具调用已取消，请重新规划。",
    )


def _json_data(value):
    return json.loads(json.dumps(value, ensure_ascii=False, allow_nan=False))


def _validate_handler(handler):
    if not isinstance(handler, HITLHandler):
        raise TypeError("HITL handler must inherit HITLHandler")
    if hasattr(handler, "state_schema"):
        raise TypeError(
            "HITLHandler.state_schema is unsupported. Declare plugin state.schema instead"
        )
    for name in ("trigger_policy", "interaction_builder", "resume_handler"):
        method = getattr(handler, name)
        parameters = list(inspect.signature(method).parameters.values()) if callable(method) else []
        if (
            not callable(method)
            or inspect.isgeneratorfunction(method)
            or inspect.isasyncgenfunction(method)
            or len(parameters) != 2
            or parameters[0].kind
            not in {
                inspect.Parameter.POSITIONAL_ONLY,
                inspect.Parameter.POSITIONAL_OR_KEYWORD,
            }
            or parameters[1].name != "params"
            or parameters[1].kind != inspect.Parameter.KEYWORD_ONLY
        ):
            raise TypeError(f"HITL {name} must have signature (context, *, params)")


async def _invoke(handler, name, context, params, expected):
    method = getattr(handler, name)
    if inspect.iscoroutinefunction(method):
        result = await method(context, params=deepcopy(params))
    else:
        result = await asyncio.to_thread(method, context, params=deepcopy(params))
    if not isinstance(result, expected):
        if inspect.iscoroutine(result):
            result.close()
        raise TypeError(f"HITL {name} must return {expected.__name__}")
    return result


@dataclass
class _Outcome:
    updates: list[dict]
    feedback: list[HumanMessage]
    policy_plan: list[PolicyRef]
    action: str = "continue"


async def _durable(func):
    # In the pinned LangGraph release, streaming a functional task can lose its
    # RETURN write. Invoke the task itself normally; model/tool callbacks still
    # stream events to the parent event consumer.
    config = get_config()
    call = config["configurable"][CONFIG_KEY_CALL]
    if isinstance(call, partial) and (call.keywords or {}).get("stream"):
        patched = partial(call.func, *call.args, **{**call.keywords, "stream": False})
        config = patch_config(
            config, configurable={**config["configurable"], CONFIG_KEY_CALL: patched}
        )

        async def invoke():
            return await func()

        with set_config_context(config) as context:
            return await asyncio.create_task(invoke(), context=context)
    return await func()


def _channels():
    # Same native local_read binding used by ToolNode to obtain state channels.
    read = get_config()["configurable"][CONFIG_KEY_READ]
    return read.args[1]


def _writes(updates):
    """Keep every reducer delta; collapse replacement channels to their last write."""
    channels = _channels()
    pairs = [(key, deepcopy(value)) for update in updates for key, value in update.items()]
    last = {key: index for index, (key, _) in enumerate(pairs)}
    return [
        (key, value)
        for index, (key, value) in enumerate(pairs)
        if isinstance(channels.get(key), (BinaryOperatorAggregate, DeltaChannel))
        or index == last[key]
    ]


def _preview(state, updates):
    result = deepcopy(dict(state))
    channels = _channels()
    working = {}
    for key, value in _writes(updates):
        if key not in channels:
            # Native graph updates ignore fields outside their output schema.
            continue
        if key not in working:
            channel = channels[key].copy()
            if key in state:
                if isinstance(channel, DeltaChannel):
                    from langgraph.types import Overwrite

                    channel.update([Overwrite(deepcopy(state[key]))])
                else:
                    channel = channel.from_checkpoint(deepcopy(state[key]))
            working[key] = channel
        working[key].update([value])
        result[key] = working[key].get()
    return result


def _tool_update(result, *, required=True):
    if isinstance(result, ToolMessage):
        return {"messages": [result]}
    if isinstance(result, Command) and result.graph is None and isinstance(result.update, dict):
        return result.update
    if required:
        raise TypeError("Approved tools must return ToolMessage or a local Command(update=dict)")
    return {}


class HITLMiddleware(AgentMiddleware):
    """Run one common HITL lifecycle at six stages, using ainvoke/astream."""

    state_schema = HITLState

    def __init__(
        self,
        policies: list[HITLPolicy],
        *,
        model_feedback=False,
        answer_service: AnswerService[Any] | None = None,
        answer_mode: Literal["human", "auto"] = "human",
        validate_update: Callable | None = None,
    ):
        if answer_mode not in {"human", "auto"}:
            raise ValueError("HITL answer mode must be human or auto")
        if answer_mode == "auto" and answer_service is None:
            raise ValueError("auto HITL requires an answer service")
        self.answer_mode = answer_mode
        self.answer_service = answer_service
        self.validate_update = validate_update
        self._answer_batches = OrderedDict()
        self.model_feedback = model_feedback
        self.tools = []
        if model_feedback:

            @tool
            async def request_human_feedback(
                question: str,
                runtime: ToolRuntime,
                reason: str = "",
                options: list[str] | None = None,
                metadata: dict[str, str] | None = None,
            ) -> Command:
                """Ask for clarification or confirmation and wait for one reply.

                Prefer one decision per call. Wait for the reply before asking the next question.
                Selecting one option immediately submits the entire reply. Provide options only
                for mutually exclusive answers to a single question. If you must ask multiple
                questions together, number them in question, omit options entirely and ask
                the user to answer each item in one free-text reply.

                metadata is optional free-form labels about the question (string
                keys and values, e.g. a classification). Specialized answer
                services may read it to route and answer the question
                deterministically instead of guessing from its wording.
                """
                if not question.strip():
                    raise ValueError("Feedback question must not be blank")
                identity = tool_interaction_id(runtime.state, runtime.tool_call_id)
                item: ModelQuestion = {
                    "type": "human_feedback",
                    "interaction_id": identity,
                    "at": "model_request",
                    "tool_call_id": runtime.tool_call_id,
                    "message": question,
                    "reason": reason,
                    "options": options or [],
                    "metadata": dict(metadata or {}),
                }
                async with self._answer(item, runtime.state, runtime) as record:
                    message = ToolMessage(
                        content=record["answer"],
                        name="request_human_feedback",
                        tool_call_id=runtime.tool_call_id,
                        artifact={"hitl_interaction_id": identity},
                    )
                return Command(update={"messages": [message], "hitl_history": {identity: record}})

            self.tools = [request_human_feedback]
        self.policies = {policy.id: policy for policy in policies}
        if len(self.policies) != len(policies):
            raise ValueError("HITL policy IDs must be unique")
        self._by_stage: dict[HITLStage, list[HITLPolicy]] = {}
        for policy in sorted(policies, key=lambda policy: policy.spec.priority):
            _validate_handler(policy.handler)
            self._by_stage.setdefault(policy.spec.at, []).append(policy)

    @classmethod
    def from_config(cls, config: HITLConfig | dict, *, root: Path, namespace="main", loader=None):
        """Compile a HITL section relative to its source, optionally sharing a plugin loader."""
        config = config if isinstance(config, HITLConfig) else HITLConfig.model_validate(config)
        if not config.enabled:
            return cls([])
        loader = loader or PythonLoader()
        policies = []
        for spec in config.policies:
            handler_type = loader.load(root, spec.handler) if spec.handler else HITLHandler
            if not inspect.isclass(handler_type) or not issubclass(handler_type, HITLHandler):
                raise TypeError("HITL handler must reference an HITLHandler subclass")
            policies.append(HITLPolicy(spec, handler_type(), namespace))
        answer_options = {}
        if config.hitl_auto_resolve:
            if not config.answer_service:
                raise ValueError("auto HITL requires answer_service")
            service_type = loader.load(root, config.answer_service)
            service = service_type(config.model_dump(mode="json"))
            if not callable(getattr(service, "answer", None)):
                raise TypeError("HITL answer service must provide answer(request, context)")
            answer_options = dict(answer_mode="auto", answer_service=service)
        return cls(policies, model_feedback=True, **answer_options)

    @asynccontextmanager
    async def _answer(
        self,
        item: PolicyQuestion | ModelQuestion,
        state,
        runtime,
        *,
        policy_plan: list[PolicyRef] | None = None,
    ) -> AsyncIterator[HITLRecord]:
        """Publish a complete record to sibling resolvers only after policy resume succeeds."""
        identity = item["interaction_id"]
        digest = sha256(identity.encode()).hexdigest()[:24]

        # Freeze the question and answer mode across retries and graph rebuilds.
        @task(name="hitl_answer_request_" + digest)
        async def prepare_answer():
            question = format_hitl_question(item)
            return {
                "mode": self.answer_mode,
                "interrupt": item,
                "question": question,
                "metadata": dict(item.get("metadata") or {}),
                "question_norm": normalize_question(question),
                "query": task_query(state),
            }

        prepared = await _durable(prepare_answer)
        history = dict(state.get("hitl_history", {}))
        if identity in history:
            yield deepcopy(history[identity])
            return

        request: AnswerRequest = {
            "interrupt": prepared["interrupt"],
            "question": prepared["question"],
            "question_norm": prepared["question_norm"],
            "query": prepared["query"],
            "metadata": dict(prepared.get("metadata") or {}),
            "messages": list(state.get("messages", [])),
            "history": history,
        }

        async def resolve():
            return await collect_answer(
                request,
                mode=prepared["mode"],
                service=self.answer_service,
                context=runtime.context,
                policy_plan=policy_plan,
            )

        if prepared["mode"] == "human":
            yield build_record(
                request,
                await resolve(),
                "human",
                secrets=getattr(runtime.context, "redaction_secrets", ()),
            )
            return
        # Siblings in a superstep start with the same state. Give the resolver
        # an ordered view of all recorded answers, including sibling writes.
        key = get_config().get("configurable", {}).get("thread_id", "")
        batch = self._answer_batches.setdefault(key, {"lock": asyncio.Lock(), "records": {}})
        async with batch["lock"]:
            # Preserve checkpoint order and values, appending only new sibling answers.
            for cached_id, cached_record in batch["records"].items():
                history.setdefault(cached_id, cached_record)
            if identity in history:
                yield deepcopy(history[identity])
                return

            @task(name="hitl_auto_answer_" + digest)
            async def auto_answer():
                return await resolve()

            record = build_record(request, await _durable(auto_answer), "auto")
            yield record
            batch["records"][identity] = record
        self._answer_batches.move_to_end(key)
        if len(self._answer_batches) > 128:
            for oldest, cached in list(self._answer_batches.items()):
                if oldest != key and not cached["lock"].locked():
                    del self._answer_batches[oldest]
                    break

    def wrap_tool_call(self, request, handler):
        raise TypeError("HITLMiddleware requires ainvoke/astream")

    def _pending_policy(self, pending):
        policy = self.policies.get(pending["policy_id"])
        if policy is None or not policy.spec.matches_resume(
            version=pending.get("policy_version"), at=pending.get("at")
        ):
            raise ValueError("Pending HITL policy is missing or has an incompatible version")
        return policy

    def _tool_policies(self, event, name):
        return [p for p in self._by_stage.get(event, ()) if p.spec.matcher in (None, name)]

    @staticmethod
    def _resuming():
        # A rebuilt graph may no longer match a pending policy. Replay its saved
        # plan in the original task order so _pending_policy can still validate it.
        return get_config()["configurable"].get(CONFIG_KEY_RESUMING, False)

    async def _interact(
        self, event, policies, state, runtime, call=None, tool_result=None, *, prior_plan=()
    ):
        """Run ordered checks against the accumulated state of this branch."""
        key = event
        if call is not None:
            key += "_" + sha256(call["id"].encode()).hexdigest()[:24]

        @task(name="hitl_prepare_" + key)
        async def prepare_plan():
            return {
                "policies": [
                    {**policy.reference(), "params": policy.spec.params} for policy in policies
                ]
            }

        plan = await _durable(prepare_plan)
        # Older checkpoints stored a list of prepared questions, not a policy plan.
        if isinstance(plan, list):
            raise HITLCheckpointIncompatibleError(
                "当前会话使用了旧版人工确认流程，无法恢复。请新建会话后重试。"
            )
        # Resolve the entire saved order before any resume handler can have side effects.
        checks = [(entry, self._pending_policy(entry)) for entry in plan["policies"]]
        references = list(prior_plan)
        references.extend(policy.reference() for _, policy in checks)
        outcome = _Outcome(updates=[], feedback=[], policy_plan=references)
        for entry, policy in checks:
            item = await self._prepare_question(
                key, entry, policy, _preview(state, outcome.updates), runtime, call, tool_result
            )
            if item is None:
                continue
            if item["tool_call"] != call:
                raise ValueError("Pending HITL interaction does not match the original tool call")
            await self._handle_question(item, policy, outcome, state, runtime, tool_result)
            if outcome.action != "continue":
                break
        return outcome

    async def _prepare_question(self, key, entry, policy, state, runtime, call, tool_result):
        @task(name="hitl_question_" + key + "_" + policy.id)
        async def prepare():
            context = HITLContext(
                state,
                runtime,
                deepcopy(call),
                policy.id,
                event=entry["at"],
                tool_result=deepcopy(tool_result),
            )
            decision = await _invoke(
                policy.handler, "trigger_policy", context, entry["params"], TriggerDecision
            )
            if not decision.triggered:
                return None
            interaction = await _invoke(
                policy.handler,
                "interaction_builder",
                replace(context, decision=decision),
                entry["params"],
                InteractionRequest,
            )
            identity = (
                tool_interaction_id(state, call["id"], policy.id)
                if entry["at"] == "before_tool"
                else f"{key}:{uuid4().hex}:{policy.id}"
            )
            return _json_data(
                {
                    **entry,
                    "interaction_id": identity,
                    "tool_call": call,
                    "decision": decision.model_dump(mode="json"),
                    "interaction": interaction.model_dump(mode="json"),
                }
            )

        return await _durable(prepare)

    async def _handle_question(self, item, policy, outcome, state, runtime, tool_result):
        identity = item["interaction_id"]
        call = item["tool_call"]
        interaction = item["interaction"]
        request: PolicyQuestion = {
            "type": "human_feedback",
            "at": item["at"],
            "interaction_id": identity,
            "policy_id": policy.id,
            "policy_version": item["policy_version"],
            "tool_call_id": call["id"] if call else None,
            "message": interaction["question"],
            "options": interaction["options"],
            "reason": item["decision"]["reason"],
        }
        preview = _preview(state, outcome.updates)
        async with self._answer(
            request, preview, runtime, policy_plan=outcome.policy_plan
        ) as record:
            resume = await self._resume_policy(
                policy, item, preview, runtime, tool_result, record["answer"]
            )
            record["policy"] = self._policy_record(item, resume)

        outcome.updates.append({"hitl_history": {identity: record}})
        outcome.updates.append(_json_data(resume.state_update))
        outcome.feedback.append(
            _feedback_message(
                "hitl_feedback_" + identity, _feedback_text(request, record["answer"], resume)
            )
        )
        outcome.action = resume.action

    @staticmethod
    def _policy_record(item, resume: ResumeDecision) -> HITLPolicyRecord:
        decision: HITLResumeRecord = {"action": resume.action}
        if resume.message is not None:
            decision["message"] = resume.message
        details: HITLPolicyRecord = {
            "id": item["policy_id"],
            "version": item["policy_version"],
            "params": item["params"],
            "payload": item["decision"]["payload"],
            "resume": decision,
        }
        if (call := item["tool_call"]) is not None:
            details["tool_call"] = call
        return details

    async def _resume_policy(self, policy, item, state, runtime, tool_result, answer):
        context = HITLContext(
            state,
            runtime,
            deepcopy(item["tool_call"]),
            policy.id,
            event=item["at"],
            tool_result=deepcopy(tool_result),
            decision=TriggerDecision.model_validate(item["decision"]),
            interaction=InteractionRequest.model_validate(item["interaction"]),
            answer=answer,
        )

        @task(name="hitl_resume_" + sha256(item["interaction_id"].encode()).hexdigest()[:24])
        async def resume_policy():
            decision = await _invoke(
                policy.handler, "resume_handler", context, item["params"], ResumeDecision
            )
            return _json_data(decision.model_dump(mode="json"))

        return ResumeDecision.model_validate(await _durable(resume_policy))

    async def _state_event(self, event, state, runtime):
        routes = {
            key: False for key, active in state.get("hitl_model_redirects", {}).items() if active
        }
        # Native return_direct tools bypass the model. Re-enter it at the exit
        # hook; mixed batches already go to before_model and consume these flags there.
        if routes and event == "after_agent":
            return {"hitl_model_redirects": routes, "jump_to": "model"}
        initial = _feedback_writes(event, state)
        update = {"hitl_model_redirects": routes} if routes and event == "before_model" else {}
        policies = self._by_stage.get(event, ())
        outcome = None
        if policies or self._resuming():
            if initial:
                state = _preview(state, initial)
            outcome = await self._interact(event, policies, state, runtime)
        if not outcome or not outcome.feedback:
            if len(initial) > 1:
                return Command(update=_writes([*initial, update]))
            if initial:
                update.update(initial[0])
            return update or None
        messages = []
        # After-model continuation must leave the planned AIMessage last so the
        # native router still sees its tool calls. Other continuations end or
        # already have a model call ahead of them.
        if outcome.action != "continue" or event.startswith("before_"):
            if event == "after_model" and isinstance(state["messages"][-1], AIMessage):
                messages.extend(
                    _skipped_tool(call, outcome.action) for call in state["messages"][-1].tool_calls
                )
            messages.extend(outcome.feedback)
        else:
            update.update(_defer_feedback(outcome.feedback))
        if outcome.action == "reject":
            messages.append(
                AIMessage(
                    id=outcome.feedback[-1].id + "_rejected",
                    content="本次执行已被拒绝。",
                )
            )
            # after_agent is already on the exit path; jumping to end there
            # would route back to after_agent in the native middleware graph.
            if event != "after_agent":
                update["jump_to"] = "end"
        elif outcome.action == "replan" and event.startswith("after_"):
            update["jump_to"] = "model"
        if outcome.action != "continue" and "structured_response" in state:
            update["structured_response"] = None
        if messages:
            update["messages"] = messages
        command = Command(update=_writes([*initial, *outcome.updates, update]))
        if self.validate_update is not None:
            self.validate_update(state, command)
        return command

    @hook_config(can_jump_to=["end"])
    async def abefore_agent(self, state, runtime):
        return await self._state_event("before_agent", state, runtime)

    @hook_config(can_jump_to=["end"])
    async def abefore_model(self, state, runtime):
        return await self._state_event("before_model", state, runtime)

    @hook_config(can_jump_to=["model", "end"])
    async def aafter_model(self, state, runtime):
        if self.model_feedback and isinstance(state["messages"][-1], AIMessage):
            last = state["messages"][-1]
            feedback = [
                call for call in last.tool_calls if call["name"] == "request_human_feedback"
            ]
            if feedback:
                # Ask before doing any parallel work; discard other proposals
                # and let the model regenerate them after receiving the answer.
                return {"messages": [last.model_copy(update={"tool_calls": feedback[:1]})]}
        return await self._state_event("after_model", state, runtime)

    @hook_config(can_jump_to=["model"])
    async def aafter_agent(self, state, runtime):
        return await self._state_event("after_agent", state, runtime)

    @staticmethod
    def _tool_command(request, updates, action, result=None):
        if action != "continue" and getattr(request.tool, "return_direct", False):
            updates = [*updates, {"hitl_model_redirects": {request.tool_call["id"]: True}}]
        # ToolNode accepts a list of Commands with one terminating ToolMessage.
        # Emit reducer writes separately rather than collapsing or re-reducing them.
        pairs = _writes(updates)
        if len({key for key, _ in pairs}) == len(pairs):
            update = dict(pairs)
            return (
                replace(result, update=update)
                if isinstance(result, Command)
                else Command(update=update)
            )
        commands = [Command(update={key: value}) for key, value in pairs]
        if isinstance(result, Command):
            commands[-1] = replace(result, update=commands[-1].update)
        return commands

    async def awrap_tool_call(self, request, handler):
        call = request.tool_call
        if call["name"] == "request_human_feedback" and self.model_feedback:
            return await handler(request)
        before_policies = self._tool_policies("before_tool", call["name"])
        after_policies = self._tool_policies("after_tool", call["name"])
        if not before_policies and not after_policies and not self._resuming():
            return await handler(request)

        # Keep both plan tasks around execute, even for an after-only gate.
        before = await self._interact(
            "before_tool", before_policies, request.state, request.runtime, call
        )
        if before.action != "continue":
            return self._tool_command(
                request,
                [
                    *before.updates,
                    {"messages": [_skipped_tool(call, before.action)]},
                    _defer_feedback(before.feedback),
                ],
                before.action,
            )

        preview = _preview(request.state, before.updates)
        approved = replace(request, state=preview, runtime=replace(request.runtime, state=preview))
        key = sha256(call["id"].encode()).hexdigest()[:24]

        @task(name="hitl_execute_" + key)
        async def execute():
            return await handler(approved)

        result = await _durable(execute)
        tool_update = _tool_update(result, required=False)
        preview = _preview(preview, [tool_update])
        # Resuming an after_tool question also replays this call's before_tool plan.
        after = await self._interact(
            "after_tool",
            after_policies,
            preview,
            request.runtime,
            call,
            result,
            prior_plan=before.policy_plan,
        )
        if not before.feedback and not after.feedback:
            return result
        _tool_update(result)  # Validate only outputs from tools actually gated by HITL.
        # All parallel ToolMessages must precede the internal feedback, even on rejection.
        updates = [
            *before.updates,
            tool_update,
            *after.updates,
            _defer_feedback([*before.feedback, *after.feedback]),
        ]
        return self._tool_command(request, updates, after.action, result)


def collect_hitl(
    root: Path,
    spec: PluginSpec,
    loader: PythonLoader,
    sources: list[HITLMiddleware],
    prompts: list[str],
) -> None:
    """Collect an enabled plugin's HITL policies, answer service and instructions."""
    if "hitl" not in spec.model_fields_set or not spec.hitl.enabled:
        return
    if spec.hitl.instructions:
        instructions = contained_path(root, spec.hitl.instructions).read_text(encoding="utf-8")
        if instructions.strip():
            prompts.append(instructions)
    sources.append(
        HITLMiddleware.from_config(spec.hitl, root=root, namespace=spec.id, loader=loader)
    )


def compile_hitl(
    sources: list[HITLMiddleware],
    *,
    tool_names: Collection[str],
    validate_update: Callable | None = None,
) -> list[HITLMiddleware]:
    """Merge plugin HITL sources into one middleware with a single answer service."""
    if not sources:
        return []
    if "request_human_feedback" in tool_names:
        raise ValueError("request_human_feedback is reserved for HITL")
    auto_services = [source for source in sources if source.answer_mode == "auto"]
    if len(auto_services) > 1:
        raise ValueError("Only one automatic HITL answer service may be enabled per Agent")
    answer_options = (
        dict(
            answer_mode="auto",
            answer_service=auto_services[0].answer_service,
        )
        if auto_services
        else {}
    )
    policies = [policy for source in sources for policy in source.policies.values()]
    return [
        HITLMiddleware(
            policies, model_feedback=True, validate_update=validate_update, **answer_options
        )
    ]
