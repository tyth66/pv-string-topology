// Pi runs on the worker. Only the RPC client can execute these operations in OpenSandbox.
import { existsSync, readFileSync } from "node:fs"
import { AsyncLocalStorage } from "node:async_hooks"
import type { TSchema } from "typebox"
import {
    createBashToolDefinition, createEditToolDefinition, createReadToolDefinition,
    createWriteToolDefinition, type ExtensionAPI, type ExtensionUIContext, type ToolDefinition,
} from "@earendil-works/pi-coding-agent"

export default function (pi: ExtensionAPI) {
    const cwd = "/workspace"
    // Pi's default prompt advertises the host install paths and host working directory.
    const review = process.env.PV_REVIEW_ONLY === "1"
    pi.on("before_agent_start", () => ({
        systemPrompt: review ? "你是光伏电气工程师。只根据本次提供的原图证据完成复核。" : `你是负责施工图调查的光伏电气工程师。所有工具都在隔离沙箱中操作，工作目录为 ${cwd}，原图位于 /inputs。`,
    }))
    pi.on("before_provider_request", async ({payload}, ctx) => {
        const reply = await ctx.ui.input("pv-sandbox", JSON.stringify({op: "model"}))
        if (!reply) throw new Error("Budget service disconnected")
        const {note} = JSON.parse(reply)
        if (!note) return
        // Add live state only to this OpenAI request, never to the saved conversation.
        const {messages} = payload as {messages: unknown[]}
        return {...payload as object, messages: [...messages, {role: "user", content: note}]}
    })
    const calls = new AsyncLocalStorage<{id: string, ui: ExtensionUIContext}>()
    function register<P extends TSchema, D, S>(tool: ToolDefinition<P, D, S>) {
        pi.registerTool({
            ...tool,
            execute(id, args, signal, update, ctx) {
                return calls.run({id, ui: ctx.ui}, () =>
                    tool.execute(id, args, signal, update, {...ctx, cwd}))
            },
        })
    }

    // Reuse the bidirectional RPC channel. No listening port or sandbox credentials in Pi.
    async function request(op: string, args: Record<string, unknown>) {
        const {id, ui} = calls.getStore()!
        const reply = await ui.input("pv-sandbox", JSON.stringify({id, op, ...args}))
        if (!reply) throw new Error("Sandbox disconnected")
        const result = JSON.parse(reply)
        if (result.error) throw new Error(result.error)
        return result
    }

    const catalog = process.env.HOME + "/tools.json"
    const deferred: string[] = []
    if (existsSync(catalog)) {
        for (const spec of JSON.parse(readFileSync(catalog, "utf8"))) {
            const {defaultActive = true, ...definition} = spec
            if (defaultActive === false) deferred.push(spec.name)
            pi.registerTool({
                ...definition, label: spec.name, defaultActive,
                async execute(id, args, _, __, ctx) {
                    return calls.run({id, ui: ctx.ui}, async () => {
                        try {
                            return await request("professional", {name: spec.name, args})
                        } finally {
                            if (spec.name === "run_engine" && deferred.length > 0) {
                                pi.setActiveTools([...new Set([...pi.getActiveTools(), ...deferred])])
                            }
                        }
                    })
                },
            })
        }
    }

    if (review) return

    const files = {
        access: async (path: string) => { await request("access", {path}) },
        mkdir: async (path: string) => { await request("mkdir", {path}) },
        writeFile: async (path: string, content: string) => { await request("write", {path, content}) },
        readFile: async (path: string) => Buffer.from((await request("read", {path})).data, "base64"),
        detectImageMimeType: async (path: string) =>
            /\.png$/i.test(path) ? "image/png" : /\.jpe?g$/i.test(path) ? "image/jpeg" : null,
    }
    register(createReadToolDefinition(cwd, {operations: files}))
    register(createWriteToolDefinition(cwd, {operations: files}))
    register(createEditToolDefinition(cwd, {operations: files}))
    register(createBashToolDefinition(cwd, {exposeSessionEnvironment: false, operations: {
        async exec(command, _, options) {
            const result = await request("bash", {command, timeout: options.timeout})
            options.onData(Buffer.from(result.output))
            return {exitCode: result.exitCode}
        },
    }}))
}
