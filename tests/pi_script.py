"""Drive the real Pi RPC loop with scripted messages and tool calls, without provider credentials."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from langchain_core.messages import AIMessage, HumanMessage, ToolMessage

from pv_agent import pi_runtime, runtime, station_runtime
from pv_agent.model_errors import classify_model_error


def run_engine():
    return AIMessage(content="", tool_calls=[dict(name="run_engine", args={}, id="request-engine")])


def _active_tools(tools, *, engine_active=False):
    schemas = list(getattr(tools, "schemas", ()))
    if not schemas:
        return list(tools.tools.values())
    available = getattr(tools, "tools", {})
    return [
        available.get(schema["name"], SimpleNamespace(name=schema["name"]))
        for schema in schemas
        if engine_active or schema.get("defaultActive", True)
    ]


def script(model):
    async def run(executable, settings, sandbox, prompt, output, report, checkpoint, *, tools, **kwargs):
        messages = [HumanMessage(content=prompt)]
        engine_active = False
        model.bind_tools(_active_tools(tools))
        sent = []

        def rpc(op, **fields):
            return dict(type="extension_ui_request", method="input", title="pv-sandbox",
                        id="request", placeholder=json.dumps(dict(op=op, **fields)))

        async def events():
            nonlocal engine_active
            while True:
                yield rpc("model")
                note = json.loads(sent[-1]["value"]).get("note")
                yield dict(type="message_start", message={"role": "assistant"})
                try:
                    answer = await model.ainvoke(messages + ([HumanMessage(content=note)] if note else []))
                except Exception as exc:
                    failure = classify_model_error(exc)
                    if failure is None:
                        raise
                    code = failure.status_code or 408
                    yield dict(type="message_end", message=dict(
                        role="assistant", stopReason="error", errorMessage=f"{code}: hidden provider body"))
                    yield dict(type="agent_settled", aborted=False)
                    return
                messages.append(answer)
                reason = "toolUse" if answer.tool_calls else "stop"
                usage = {}
                if answer.usage_metadata:
                    usage = dict(input=answer.usage_metadata["input_tokens"], output=answer.usage_metadata["output_tokens"],
                                 totalTokens=answer.usage_metadata["total_tokens"], cacheRead=0, cacheWrite=0)
                if answer.response_metadata.get("finish_reason") == "length" or usage.get("output") == settings.vlm_max_tokens:
                    reason = "length"
                yield dict(type="message_end", message=dict(
                    role="assistant", stopReason=reason, usage=usage, content=[dict(type="text", text=answer.text)]))
                if not answer.tool_calls:
                    yield dict(type="agent_settled", aborted=False)
                    messages.append(HumanMessage(content=sent[-1]["message"]))
                    continue
                for call in answer.tool_calls:
                    name = call["name"]
                    yield dict(type="tool_execution_start")
                    yield rpc("professional", name=name, args=call["args"])
                    result = json.loads(sent[-1]["value"])
                    blocks = result.get("content") or [dict(type="text", text=result["error"])]
                    text = blocks[0]["text"] if len(blocks) == 1 and blocks[0]["type"] == "text" else blocks
                    messages.append(ToolMessage(content=text, name=name, tool_call_id=call["id"]))
                    yield dict(type="tool_execution_end", toolName=name, toolCallId=call["id"],
                               isError="error" in result, result=dict(content=blocks))
                    if name == "run_engine" and not engine_active:
                        engine_active = True
                        model.bind_tools(_active_tools(tools, engine_active=True))

        async def stream():
            async for event in events():
                yield json.dumps(event).encode() + b"\n"

        process = SimpleNamespace(stdin=SimpleNamespace(write=lambda data: sent.append(json.loads(data)),
                                                        drain=AsyncMock()), stdout=stream())
        return await pi_runtime._conversation(process, sandbox, prompt, settings, report, tools=tools, **kwargs)
    return run


async def booklet(*args, model, **kwargs):
    with patch("pv_agent.pi_booklet.pi_executable", return_value="pi"), \
            patch("pv_agent.pi_booklet._run_pi", script(model)), \
            patch.object(pi_runtime, "pi_executable", return_value="pi"), \
            patch.object(pi_runtime, "_run_pi", script(model)):
        return await runtime.run_station_agent(*args, **kwargs)


async def station(*args, model, **kwargs):
    with patch.object(pi_runtime, "pi_executable", return_value="pi"), \
            patch.object(pi_runtime, "_run_pi", script(model)):
        return await station_runtime.run_booklet_pipeline(*args, **kwargs)
