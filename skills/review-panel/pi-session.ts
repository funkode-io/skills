// The one extension a review-panel session on pi loads; review-panel.py starts pi with every
// other extension off and names this session's file in REVIEW_PANEL_SESSION. pi has no sandbox,
// no permission rule and no output schema, so this file gives a session the three:
// - every shell command runs inside `srt`, which holds what it may read, write and reach;
// - `read`, the one file tool, is held to the same two read lists as the shell;
// - the session's JSON schema is the parameters of `answer`, the tool that ends the session.
import {
	createBashTool,
	createReadTool,
	detectSupportedImageMimeTypeFromFile,
	type ExtensionAPI,
} from "@earendil-works/pi-coding-agent";
import { readFileSync, realpathSync, writeFileSync } from "node:fs";
import { readFile } from "node:fs/promises";

export default function (pi: ExtensionAPI) {
	const session = JSON.parse(readFileSync(process.env.REVIEW_PANEL_SESSION!, "utf8"));
	const { denyRead, allowRead } = JSON.parse(readFileSync(session.srt, "utf8")).filesystem;
	const cwd = process.cwd();
	const within = (path: string, folder: string) => path === folder || path.startsWith(folder + "/");

	// The system prompt as the model gets it, on record beside the session's stream.
	pi.on("before_agent_start", (event) => {
		writeFileSync(session.system, event.systemPrompt);
	});

	// pi rewrites the path it is given (`@`, `~`, `file://`) before it opens the file, and opens
	// it only through these operations: the check is made here, on the file the path leads to.
	const open = (path: string) => {
		const file = realpathSync(path);
		const closed = denyRead.some((folder: string) => within(file, folder));
		if (closed && !allowRead.some((folder: string) => within(file, folder)))
			throw new Error(session.refusal + ": this session may not open " + path);
		return file;
	};
	const read = createReadTool(cwd, {
		operations: {
			access: async (path) => void open(path),
			readFile: (path) => readFile(open(path)),
			detectImageMimeType: (path) => detectSupportedImageMimeTypeFromFile(open(path)),
		},
	});
	pi.registerTool({ ...read, execute: (id, params, signal, onUpdate) => read.execute(id, params, signal, onUpdate) });

	// Registered under the built-in's name, as `read` is, so it stands in for it. A command that
	// `srt` cannot wrap fails: there is no way from here to a shell outside it.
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
