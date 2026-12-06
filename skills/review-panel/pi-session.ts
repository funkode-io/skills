// The one extension a review-panel session on pi loads; review-panel.py starts pi with every
// other extension off and names this session's file in REVIEW_PANEL_SESSION. pi has no sandbox,
// no permission rule and no output schema, so this file gives a session the three:
// - every shell command runs inside `srt`, which holds what it may read, write and reach;
// - a file tool is held to the same two read lists: a path inside a closed folder, or above
//   one, is refused unless it is inside an open one;
// - the session's JSON schema is the parameters of `answer`, the tool that ends the session.
import { createBashTool, type ExtensionAPI } from "@earendil-works/pi-coding-agent";
import { readFileSync, realpathSync, writeFileSync } from "node:fs";
import { homedir } from "node:os";
import { resolve } from "node:path";

export default function (pi: ExtensionAPI) {
	const session = JSON.parse(readFileSync(process.env.REVIEW_PANEL_SESSION!, "utf8"));
	const { denyRead, allowRead } = JSON.parse(readFileSync(session.srt, "utf8")).filesystem;
	const cwd = process.cwd();
	const real = (path: string) => {
		const absolute = resolve(cwd, path.replace(/^~(?=\/|$)/, homedir()));
		try {
			return realpathSync(absolute);
		} catch {
			return absolute;
		}
	};
	const within = (path: string, folder: string) => path === folder || path.startsWith(folder + "/");

	// The system prompt as the model gets it, on record beside the session's stream.
	pi.on("before_agent_start", (event) => {
		writeFileSync(session.system, event.systemPrompt);
	});

	pi.on("tool_call", (event) => {
		const asked = (event.input as { path?: unknown }).path;
		if (typeof asked !== "string") return undefined;
		const path = real(asked);
		const closed = denyRead.some((folder: string) => within(path, folder) || within(folder, path));
		if (closed && !allowRead.some((folder: string) => within(path, folder)))
			return { block: true, reason: session.refusal + ": this session may not open " + asked };
		return undefined;
	});

	// Registered under the built-in's name, so it stands in for it. A command that `srt` cannot
	// wrap fails: there is no way from here to a shell outside it.
	const bash = createBashTool(cwd, {
		exposeSessionEnvironment: false,
		spawnHook: ({ command, cwd, env }) => ({
			command: 'exec srt --settings "$REVIEW_PANEL_SRT" -c "$REVIEW_PANEL_COMMAND"',
			cwd,
			env: {
				...env,
				REVIEW_PANEL_SRT: session.srt,
				REVIEW_PANEL_COMMAND: command,
				CLAUDE_CODE_TMPDIR: session.tmp, // `srt` hands it to the command as TMPDIR
			},
		}),
	});
	pi.registerTool({ ...bash, execute: (id, params, signal, onUpdate) => bash.execute(id, params, signal, onUpdate) });

	pi.registerTool({
		name: "answer",
		label: "Answer",
		description: "Give your final answer. Call it once, as your last action.",
		parameters: session.schema,
		async execute(_id, params) {
			return { content: [{ type: "text", text: "Answer recorded." }], details: params, terminate: true };
		},
	});
}
