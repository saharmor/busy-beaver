// Busy Beaver for omp (https://github.com/can1357/oh-my-pi): says when a chat works, needs you, finishes or ends.
// scripts/install_omp_extension.py makes omp load this file. Each event goes through beaver_hook.py, which signs it and
// drops it silently when the service is not running. Nothing here waits for it, so omp is never slowed down.
import { spawn } from "node:child_process";
import { dirname, join } from "node:path";
import { fileURLToPath } from "node:url";
import type { ExtensionAPI, ExtensionContext } from "@oh-my-pi/pi-coding-agent";

const HOOK = join(dirname(fileURLToPath(import.meta.url)), "beaver_hook.py");
const MESSAGE_CHARS = 8000; // the end of the reply, where a question is

export default function busyBeaver(pi: ExtensionAPI) {
	let shown: string | undefined; // the chat that has a row on the beaver
	let queue = Promise.resolve(); // one event at a time, so they arrive in order

	const send = (event: object) => {
		queue = queue.then(() => new Promise<void>(done => {
			const hook = spawn("/usr/bin/python3", [HOOK, "omp"], { stdio: ["pipe", "ignore", "ignore"] });
			hook.on("error", () => done()).on("close", () => done());
			hook.stdin.on("error", () => {}).end(JSON.stringify(event));
		}));
	};
	const end = () => {
		if (shown) send({ hook_event_name: "SessionEnd", session_id: shown });
		shown = undefined;
	};
	let closed = false; // a turn still running when omp closes ends after the shutdown event
	const report = (name: string, ctx: ExtensionContext, more: object = {}) => {
		if (closed) return;
		if (ctx.mode !== "tui" || ctx.agent.kind !== "main") return; // not yours to answer: omp -p, helpers
		const id = ctx.sessionManager.getSessionId();
		if (shown !== id) end(); // /new, /resume and forks change the id without a shutdown
		shown = id;
		send({ hook_event_name: name, session_id: id, cwd: ctx.cwd, title: ctx.sessionManager.getSessionName(), ...more });
	};

	const working = (ctx: ExtensionContext) => report("PostToolUse", ctx);
	let asking = 0; // omp's own questions, which can be open next to an approval
	const approval = (ctx: ExtensionContext) => {
		const [open] = ctx.getPendingToolApprovals(); // omp asks for one at a time, oldest first
		if (open || asking) report("PermissionRequest", ctx, { tool_name: open?.toolName ?? "ask" });
		else working(ctx);
	};

	pi.on("agent_start", (_event, ctx) => {
		asking = 0;
		report("UserPromptSubmit", ctx);
	});
	pi.on("turn_end", (_event, ctx) => working(ctx)); // a long run stays on the board, also after a service restart
	pi.on("tool_execution_start", (event, ctx) => {
		if (event.toolName === "ask") {
			asking++;
			approval(ctx);
		}
	});
	pi.on("tool_execution_end", (event, ctx) => {
		if (event.toolName === "ask") {
			asking--;
			if (!ctx.getPendingToolApprovals().length) approval(ctx); // an open one was already reported
		}
	});
	pi.on("tool_approval_requested", (_event, ctx) => {
		if (ctx.getPendingToolApprovals().length === 1) approval(ctx); // the others wait behind it
	});
	pi.on("tool_approval_resolved", (_event, ctx) => approval(ctx));
	pi.on("agent_end", (event, ctx) => {
		if (event.willContinue) return; // a retry, a reminder or a background job goes on by itself
		const last = event.messages.at(-1);
		const reply = last?.role === "assistant" ? last : undefined;
		const text = (reply?.content ?? []).flatMap(part => (part.type === "text" ? [part.text] : [])).join("\n");
		report("Stop", ctx, { stop_reason: reply?.stopReason, last_assistant_message: text.slice(-MESSAGE_CHARS) });
	});
	pi.on("session_switch", end);
	pi.on("session_clear", end); // the same chat, but what it asked is gone
	pi.on("session_tree", end);
	pi.on("session_shutdown", () => {
		end();
		closed = true;
		return Promise.race([queue, new Promise<void>(done => setTimeout(done, 1000))]); // a hung service cannot hold omp
	});
}
