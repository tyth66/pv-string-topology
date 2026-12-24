"""Run a standalone drawing investigation through Pi RPC. No publication privileges."""

import argparse
import asyncio
import base64
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory

from pv_topology.workspace.io import write_json_atomic

from .budget import TaskBudgetExceeded, format_budget_note
from .pi_sandbox import DrawingSandbox, drawing_sandbox
from .pi_workspace import Checkpoint, Workspace
from .settings import AgentSettings

TASK = """在隔离 Linux 沙箱 /workspace 调查只读图纸 {source}。可以自由编写程序、运行命令和阅读图片。
可选用 python -m pv_topology --help 或 from pv_topology import tools，只读源码在 /opt/pv/pv_topology。
最终脚本入口为 analysis.py，可引用工作区内其他 .py 文件。执行 python analysis.py 仅依赖原图、脚本和预装库，
在当前目录生成非空 JSON 对象 candidate.json 和原图证据 evidence.png（单文件不超过 4 MiB）。
必须用 read 查看 evidence.png 后再给出中文结论，区分原图观察、推断和未决项。只交付候选。
调查目标：
"""


def _rejection_key(check):
    digest = check["canonical_candidate_sha256"] if check["stage"] == "source" else check.get("candidate_sha256")
    return check["stage"], digest, check.get("script_sha256"), check["reason"]


async def _conversation(process, sandbox: DrawingSandbox | Workspace, prompt: str, settings: AgentSettings, report: dict,
                        checkpoint: Checkpoint | None = None, *, gateway=None, tools=None, budget=None, audit=None, review=None, deadline=None, progress=None):
    async def send(message):
        process.stdin.write(json.dumps(message, ensure_ascii=False).encode() + b"\n")
        await process.stdin.drain()

    async def save_turn(checkpoint: Checkpoint):
        report["checkpoint"] = await checkpoint.save(sandbox)
        if progress:
            progress.commit(checkpoint.root / "checkpoint.zip", report.get("checks", []),
                            trials=report.get("trials", []))

    await send({"type": "prompt", "message": prompt})
    answer = None
    reads: dict[str, str] = {}
    evidence = None
    started = report.get("tool_calls", 0)
    rejected = {_rejection_key(check) for check in report.get("checks", []) if check["status"] == "rejected"}
    role = "lead" if gateway else "analyst"
    async for line in process.stdout:
        event = json.loads(line)
        kind = event["type"]
        if kind == "response" and not event["success"]:
            raise RuntimeError(event["error"])
        if kind == "extension_ui_request":
            if event["method"] != "input" or event.get("title") != "pv-sandbox":
                raise RuntimeError("Unexpected Pi extension request")
            request = json.loads(event["placeholder"])
            if request["op"] == "professional" and tools:
                result = await tools.invoke(request["name"], request["args"], sandbox)
                if result.get("details"):
                    report.setdefault("trials", []).append(result["details"])
            elif request["op"] == "model":
                if progress:
                    progress.reserve("model_calls")
                if budget is None and report["model_calls"] >= settings.max_model_calls:
                    raise TaskBudgetExceeded("model_calls", limit=settings.max_model_calls,
                                             used=report["model_calls"], detail="Pi model budget exceeded")
                result = {}
                if budget:
                    state, _ = budget.begin_model_call(role)
                    remaining = state["remaining_calls"]
                    result["note"] = format_budget_note(state) if gateway else (
                        f"与主任务共享预算，剩余模型调用 {remaining['model_calls']} 次、"
                        f"工具调用 {remaining['tool_calls']} 次、时间 {state['remaining_seconds']:.0f} 秒。"
                    )
                else:
                    note = (f"本次调查剩余模型调用 {settings.max_model_calls - report['model_calls']} 次（含本次），"
                            f"工具调用 {settings.max_tool_calls - started} 次。")
                    if deadline is not None:
                        seconds = max(0, int(deadline - asyncio.get_running_loop().time()))
                        note += f"剩余时间 {seconds} 秒，含独立复跑。"
                    if "total_tokens" in report:
                        note += f"累计报告 {report['total_tokens']} tokens。"
                    result["note"] = note
            else:
                result = await sandbox.operation(request)
            if request["op"] == "read" and request["path"] == "/workspace/evidence.png" and "data" in result:
                reads[request["id"]] = sha256(base64.b64decode(result["data"])).hexdigest()
            await send({"type": "extension_ui_response", "id": event["id"], "value": json.dumps(result)})
        elif kind == "tool_execution_start":
            if progress:
                progress.reserve("tool_calls")
            if budget:
                budget.reserve_tool_call(role)
            started += 1
            report["tool_calls"] = started
            if budget is None and started > settings.max_tool_calls:
                raise TaskBudgetExceeded("tool_calls", limit=settings.max_tool_calls,
                                         used=started, detail="Pi tool budget exceeded")
        elif kind == "tool_execution_end":
            image = any(block["type"] == "image" for block in event["result"]["content"])
            if image and not event["isError"] and event["toolCallId"] in reads:
                evidence = reads[event["toolCallId"]]
            name = event["toolName"]
            report["tools"].append({"tool": name, "error": event["isError"], "image": image})
            if audit and (not gateway or name not in tools.tools):
                audit.record(role, name, failed=event["isError"])
            if gateway and gateway.delivery:
                report["conclusion"] = gateway.delivery.decision
                return None
        elif kind == "message_start" and event["message"]["role"] == "assistant":
            report["model_calls"] += 1
            if budget is None and report["model_calls"] > settings.max_model_calls:
                raise TaskBudgetExceeded("model_calls", limit=settings.max_model_calls,
                                             used=report["model_calls"], detail="Pi model budget exceeded")
        elif kind == "message_end" and event["message"]["role"] == "assistant":
            answer = event["message"]
            usage = answer.get("usage") or {}
            if usage.get("totalTokens"):
                report["total_tokens"] = report.get("total_tokens", 0) + usage["totalTokens"]
            if audit:
                counts = {}
                if usage.get("totalTokens"):
                    counts = dict(input_tokens=usage["input"] + usage["cacheRead"] + usage["cacheWrite"],
                                  output_tokens=usage["output"], total_tokens=usage["totalTokens"])
                reason = answer["stopReason"]
                audit.record("runtime", "model_error" if reason in {"error", "aborted"} else "model_call",
                             model=settings.vlm_model, agent_role=role, agent_kind="main" if gateway else "subagent",
                             finish_reason=reason, **counts)
        elif kind == "turn_end" and checkpoint and event["message"]["stopReason"] == "toolUse":
            await save_turn(checkpoint)
            if gateway:
                await gateway._commit_workspace(effective_progress=False)
        elif kind == "agent_settled":
            if gateway and answer and answer["stopReason"] == "length" and not event["aborted"]:
                report["conclusion"] = "Pi response reached its token limit before delivery"
                gateway.gaps = [*gateway.gaps, {"type": "incomplete", "reason": "model_output_limit",
                                                               "detail": report["conclusion"], "retryable": True}]
                return None
            if event["aborted"] or not answer or answer["stopReason"] != "stop":
                raise RuntimeError((answer or {}).get("errorMessage", "Pi did not finish the investigation"))
            conclusion = "\n".join(b["text"] for b in answer["content"] if b["type"] == "text").strip()
            check = {"stage": "submission", "model_calls": report["model_calls"], "evidence_sha256": evidence}
            try:
                if not gateway and not evidence:
                    raise ValueError("Pi did not inspect evidence.png")
                if not conclusion:
                    raise ValueError("Pi returned no conclusion")
                result = await review(evidence, check) if review else evidence
            except ValueError as exc:
                if not review:
                    raise
                reason = str(exc)[:1200]
                check.update(status="rejected", reason=reason)
                report.setdefault("checks", []).append(check)
                key = _rejection_key(check)
                if key in rejected:
                    raise
                rejected.add(key)
                if checkpoint:
                    await save_turn(checkpoint)
                answer = evidence = None
                reads.clear()
                await send({"type": "prompt", "message": (
                    f"本次提交未通过 {check['stage']} 核验。诊断数据 {json.dumps(reason, ensure_ascii=False)}。"
                    "在原工作区调查原因、修改程序、重新运行并用 read 查看新的 evidence.png，再提交结论。"
                    "证据不足时保留未决。相同错误与产物重复提交将停止调查。")})
                continue
            if review:
                check.update(status="accepted")
                report.setdefault("checks", []).append(check)
            if checkpoint:
                report["checkpoint"] = await checkpoint.save(sandbox)
            report["conclusion"] = conclusion
            return result
    raise RuntimeError(f"Pi exited before agent_settled (exit {await process.wait()})")


async def _run_pi(executable, settings, sandbox, prompt, output, report, checkpoint, *,
                  gateway=None, tools=None, budget=None, audit=None, review=None, deadline=None, progress=None):
    with TemporaryDirectory(prefix="pv-pi-") as home:
        provider = {
            "baseUrl": settings.vlm_base_url, "api": "openai-completions", "apiKey": "$PV_VLM_API_KEY",
            "models": [{"id": settings.vlm_model, "input": ["text", "image"], "maxTokens": settings.vlm_max_tokens}],
        }
        write_json_atomic(Path(home) / "models.json", {"providers": {"pv": provider}})
        if tools:
            write_json_atomic(Path(home) / "tools.json", tools.schemas)
        process = await asyncio.create_subprocess_exec(
            executable, *(["--fork", str(output / "parent.jsonl")] if "restored" in report else []),
            "--mode", "rpc", "--offline", "--no-builtin-tools", "--no-extensions",
            "--no-mcp", "--no-skills", "--no-context-files", "--no-prompt-templates", "--no-approve",
            "--extension", str(Path(__file__).with_name("pi_tools.ts").resolve()),
            "--agent-dir", home, "--session-dir", str(output / "sessions"), "--thinking", "off",
            "--provider", "pv", "--model", settings.vlm_model,
            cwd=home, env={"HOME": home, "PATH": os.environ["PATH"],
                           "PV_VLM_API_KEY": settings.vlm_api_key.get_secret_value()},
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, limit=16 * 1024 * 1024,
        )
        try:
            return await _conversation(process, sandbox, prompt, settings, report, checkpoint,
                                       gateway=gateway, tools=tools, budget=budget, audit=audit, review=review, deadline=deadline, progress=progress)
        finally:
            if process.returncode is None:
                process.kill()
            await process.communicate()


def pi_executable(settings: AgentSettings) -> str:
    if not settings.sandbox_domain or not settings.vlm_api_key or not settings.task_timeout_seconds:
        raise ValueError("Pi requires PV_SANDBOX_DOMAIN, PV_VLM_API_KEY and a positive PV_TASK_TIMEOUT_SECONDS")
    executable = shutil.which("pi")
    if not executable:
        raise RuntimeError("Install Pi and add its bin directory to PATH")
    return str(Path(executable).absolute())


async def replay_scripts(settings, data, source, record, scripts, script, candidate, image=None, *, references=None):
    async with drawing_sandbox(settings, data, source, record, references=references) as replay:
        await replay.restore(scripts)
        if script != await replay.read("analysis.py"):
            raise ValueError("Replay entry script changed")
        code, log = await replay.command("python analysis.py")
        if code:
            raise ValueError(f"Replay failed: {log}")
        if candidate != await replay.read("candidate.json"):
            raise ValueError("Clean replay changed candidate.json")
        if image is not None and image != await replay.read("evidence.png"):
            raise ValueError("Clean replay changed evidence.png")


async def run_experiment(drawing: Path, output: Path, prompt: str, settings: AgentSettings, *,
                         resume_from: Path | None = None, budget=None, audit=None, references=None,
                         validate_candidate=None, tools=None, progress=None) -> dict:
    executable = pi_executable(settings)
    suffix = drawing.suffix.lower()
    if suffix not in {".pdf", ".dxf", ".dwg"}:
        raise ValueError("Expected PDF, DXF or DWG")
    source = "/inputs/drawing" + suffix
    data = drawing.read_bytes()
    output = output.resolve()
    output.mkdir(mode=0o700, parents=True, exist_ok=False)
    report: dict = {
        "status": "failed", "prompt": prompt, "model": settings.vlm_model, "image": settings.sandbox_image,
        "drawing_sha256": sha256(data).hexdigest(), "tools": [], "model_calls": 0, "investigation": {}, "replay": {},
    }
    if progress:
        state = progress.state
        report.update(model_calls=state["model_calls"], tool_calls=state["tool_calls"],
                      recovery_round=state["round"], checks=list(state["checks"]), trials=list(state["trials"]))
    checkpoint = Checkpoint(output, report["drawing_sha256"], source, settings.sandbox_image, references)
    if references:
        paths = {key: path for key, (path, _) in references.items()}
        prompt = "只读参考图 " + json.dumps(paths, ensure_ascii=False) + "\n" + prompt
    records: list[dict] = []

    def create(record):
        return drawing_sandbox(settings, data, source, record, references=references)

    try:
        async with asyncio.timeout(settings.task_timeout_seconds) as timeout:
            async with Workspace(create, records, settings.sandbox_idle_seconds) as sandbox:
                if resume_from:
                    report["restored"] = await checkpoint.restore(resume_from, sandbox)
                    prompt = "已恢复上次工作区和会话。接续调查，复查产物并重新查看最终 evidence.png。\n" + prompt
                    if report.get("checks"):
                        prompt += "\n上次提交核验反馈：" + report["checks"][-1]["reason"]

                async def review(evidence, check):
                    image = await sandbox.read("evidence.png")
                    if not image.startswith(b"\x89PNG\r\n\x1a\n") or sha256(image).hexdigest() != evidence:
                        raise ValueError("Final evidence differs from the PNG inspected by Pi")
                    check["stage"] = "candidate.json"
                    candidate = await sandbox.read("candidate.json")
                    check["candidate_sha256"] = sha256(candidate).hexdigest()
                    obj = json.loads(candidate)
                    if not isinstance(obj, dict) or not obj:
                        raise ValueError("Expected nonempty candidate.json object")
                    canonical = json.dumps(obj, sort_keys=True, allow_nan=False).encode()
                    if validate_candidate:
                        check["stage"] = "source"
                        check["canonical_candidate_sha256"] = sha256(canonical).hexdigest()
                        note = validate_candidate(obj)
                        if (note and not any(c["stage"] == "coverage" for c in report.get("checks", []))
                                and settings.max_model_calls - report["model_calls"] >= 2
                                and report.get("tool_calls", 0) < settings.max_tool_calls):
                            check["stage"] = "coverage"
                            raise ValueError(note)
                    check["stage"] = "replay"
                    script = await sandbox.read("analysis.py")
                    check["script_sha256"] = sha256(script).hexdigest()
                    scripts = await sandbox.snapshot(scripts_only=True)
                    await sandbox.suspend()
                    replay: dict = {}
                    check["replay"] = report["replay"] = replay
                    await replay_scripts(settings, data, source, replay, scripts, script, candidate, image,
                                         references=references)
                    return script, scripts, candidate, image

                script, scripts, candidate, image = await _run_pi(
                    executable, settings, sandbox, TASK.format(source=source) + prompt,
                    output, report, checkpoint, tools=tools, budget=budget, audit=audit, review=review, deadline=timeout.when(),
                    progress=progress)
            (output / "analysis.py").write_bytes(script)
            (output / "scripts.tar.gz").write_bytes(scripts)
            (output / "candidate.json").write_bytes(candidate)
            (output / "evidence.png").write_bytes(image)
            report.update(
                status="experiment_reproduced", evidence_sha256=sha256(image).hexdigest(),
                script_sha256=sha256(script).hexdigest(), scripts_sha256=sha256(scripts).hexdigest(),
                candidate_sha256=sha256(candidate).hexdigest(),
            )
    finally:
        if records:
            report["investigation"] = records[0]
            if len(records) > 1:
                report["resumed_sandboxes"] = records[1:]
        write_json_atomic(output / "report.json", report)
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("drawing", type=Path)
    parser.add_argument("--output", required=True, type=Path)
    parser.add_argument("--prompt", required=True)
    parser.add_argument("--resume-from", type=Path, help="Previous investigation directory")
    args = parser.parse_args()
    result = asyncio.run(run_experiment(args.drawing, args.output, args.prompt, AgentSettings(), resume_from=args.resume_from))
    print(json.dumps(result, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
