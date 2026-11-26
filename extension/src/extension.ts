import * as vscode from "vscode";
import { JobEvent, runJob } from "./api";

let output: vscode.OutputChannel;

export function activate(context: vscode.ExtensionContext): void {
  output = vscode.window.createOutputChannel("To-md Sandbox");
  context.subscriptions.push(
    output,
    vscode.commands.registerCommand("tomd.convert", (uri?: vscode.Uri, uris?: vscode.Uri[]) =>
      forEachSelected(uri, uris, ".pdf", convert),
    ),
    vscode.commands.registerCommand("tomd.modify", (uri?: vscode.Uri, uris?: vscode.Uri[]) =>
      forEachSelected(uri, uris, ".md", modify),
    ),
  );
}

export function deactivate(): void {}

async function forEachSelected(
  uri: vscode.Uri | undefined,
  uris: vscode.Uri[] | undefined,
  ext: string,
  fn: (u: vscode.Uri) => Promise<void>,
): Promise<void> {
  const targets = (uris?.length ? uris : uri ? [uri] : []).filter((u) => u.path.toLowerCase().endsWith(ext));
  if (!targets.length) {
    vscode.window.showWarningMessage(`Right-click a ${ext} file to use this command.`);
    return;
  }
  for (const t of targets) await fn(t); // sequential: one sandbox at a time
}

// ---------- Step 1: PDF -> Markdown ----------
async function convert(pdf: vscode.Uri): Promise<void> {
  const bytes = await vscode.workspace.fs.readFile(pdf);
  const form = new FormData();
  form.append("file", new Blob([new Uint8Array(bytes)], { type: "application/pdf" }), basename(pdf));

  const stem = basename(pdf).replace(/\.pdf$/i, "");
  await execute(`To-md: ${basename(pdf)}`, "/jobs/convert", form, () => nextFree(pdf, stem, 1));
}

// ---------- Step 2: modify Markdown with an instruction ----------
async function modify(md: vscode.Uri): Promise<void> {
  const instruction = await vscode.window.showInputBox({
    title: `Modify-md: ${basename(md)}`,
    prompt: "What should the agent change in this Markdown file?",
    placeHolder: "e.g. Turn every bullet list into a table; translate headings to Hindi",
    ignoreFocusOut: true,
    validateInput: (v) => (v.trim() ? undefined : "An instruction is required"),
  });
  if (!instruction) return;

  // Save unsaved edits first so the agent sees what the user sees.
  const open = vscode.workspace.textDocuments.find((d) => d.uri.toString() === md.toString());
  if (open?.isDirty) await open.save();

  const bytes = await vscode.workspace.fs.readFile(md);
  const form = new FormData();
  form.append("file", new Blob([new Uint8Array(bytes)], { type: "text/markdown" }), basename(md));
  form.append("instruction", instruction);

  // foo.md -> foo.v2.md, foo.v2.md -> foo.v3.md, ... never overwrite.
  const m = basename(md).replace(/\.md$/i, "").match(/^(.*?)(?:\.v(\d+))?$/)!;
  const stem = m[1];
  const version = m[2] ? Number(m[2]) + 1 : 2;
  output.appendLine(`instruction: ${instruction}`);
  await execute(`Modify-md: ${basename(md)}`, "/jobs/modify", form, () => nextFree(md, stem, version));
}

// ---------- shared job runner ----------
async function execute(
  title: string,
  path: "/jobs/convert" | "/jobs/modify",
  form: FormData,
  target: () => Promise<vscode.Uri>,
): Promise<void> {
  const serverUrl = vscode.workspace.getConfiguration("tomd").get<string>("serverUrl", "http://localhost:8000");
  output.show(true);
  output.appendLine(`\n━━━ ${title} ━━━  (${new Date().toLocaleTimeString()})`);

  let markdown: string | undefined;
  let failure: string | undefined;

  await vscode.window.withProgress(
    { location: vscode.ProgressLocation.Notification, title, cancellable: true },
    async (progress, token) => {
      const abort = new AbortController();
      token.onCancellationRequested(() => {
        output.appendLine("✖ cancelled by user — server will kill the sandbox");
        abort.abort();
      });
      try {
        await runJob(serverUrl, path, form, (e) => {
          output.appendLine(format(e));
          const status = statusOf(e);
          if (status) progress.report({ message: status });
          if (e.type === "result") markdown = String(e.markdown);
          if (e.type === "error") failure ??= String(e.message);
        }, abort.signal);
      } catch (err) {
        if (!abort.signal.aborted) failure = `cannot reach server at ${serverUrl}: ${(err as Error).message}`;
        else failure = "cancelled";
      }
    },
  );

  if (markdown !== undefined) {
    const uri = await target();
    await vscode.workspace.fs.writeFile(uri, new TextEncoder().encode(markdown));
    output.appendLine(`✔ saved ${uri.fsPath}`);
    await vscode.window.showTextDocument(uri, { preview: false });
  } else if (failure !== "cancelled") {
    const msg = failure ?? "sandbox finished without a result";
    output.appendLine(`✖ ${msg}`);
    vscode.window.showErrorMessage(`${title} failed: ${msg}`, "Show log").then((c) => c && output.show());
  }
}

function format(e: JobEvent): string {
  const line = formatEvent(e);
  return e.agent === "subagent" ? `  ↳ sub-agent ${line}` : line;
}

function formatEvent(e: JobEvent): string {
  switch (e.type) {
    case "lifecycle":
      return `[sandbox] ${e.stage}${e.container ? ` (container ${e.container})` : ""}`;
    case "agent":
      return `[agent] ${e.message}`;
    case "todo": {
      const todos = (e.todos as { content: string; status: string }[]) ?? [];
      const mark: Record<string, string> = { completed: "✔", in_progress: "▶", pending: "○" };
      return "[plan]\n" + todos.map((t) => `    ${mark[t.status] ?? "·"} ${t.content}`).join("\n");
    }
    case "tool_call":
      return `[tool →] ${e.name} ${e.args}`;
    case "tool_result":
      return `[tool ←] ${e.name}: ${String(e.text).split("\n")[0]}`;
    case "message":
      return `[agent says] ${e.text}`;
    case "nudge":
      return `[supervisor] ${e.message}`;
    case "done":
      return `[agent] finished — output ${e.chars} bytes`;
    case "result":
      return `[server] result received in ${e.seconds}s`;
    case "error":
      return `[error] ${e.message}`;
    case "log":
      return `[log] ${e.text}`;
    default:
      return `[${e.type}] ${JSON.stringify(e)}`;
  }
}

function statusOf(e: JobEvent): string | undefined {
  if (e.type === "lifecycle") return `sandbox ${e.stage}`;
  if (e.type === "tool_call") return `agent: ${e.name}`;
  if (e.type === "todo") {
    const active = (e.todos as { content: string; status: string }[]).find((t) => t.status === "in_progress");
    return active ? `agent: ${active.content}` : undefined;
  }
  return undefined;
}

function basename(uri: vscode.Uri): string {
  return uri.path.split("/").pop() ?? "file";
}

/** First non-existing file among stem.md (version 1) or stem.vN.md for N >= version, next to `source`. */
async function nextFree(source: vscode.Uri, stem: string, version: number): Promise<vscode.Uri> {
  const dir = vscode.Uri.joinPath(source, "..");
  for (let v = version; ; v++) {
    const uri = vscode.Uri.joinPath(dir, v === 1 ? `${stem}.md` : `${stem}.v${v}.md`);
    try {
      await vscode.workspace.fs.stat(uri);
    } catch {
      return uri;
    }
  }
}
