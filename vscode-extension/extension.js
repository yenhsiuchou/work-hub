// Opens the PR review queue (served by server.py on localhost) in an editor
// tab, starting the server first when it is not running.
const vscode = require("vscode");
const childProcess = require("child_process");
const crypto = require("crypto");
const fs = require("fs");
const http = require("http");
const os = require("os");
const path = require("path");

const PORT = 8765;
const PAGE_URL = `http://localhost:${PORT}`;
const VIEW_TYPE = "prTriage.queue";
const STATUS_TEXT = "$(checklist) Work Hub";

let panel;
let statusItem;

const expandHome = (p) => (p.startsWith("~") ? path.join(os.homedir(), p.slice(1)) : p);

// toolDir is "" until the user sets prTriage.toolDir.
function settings() {
  const config = vscode.workspace.getConfiguration("prTriage");
  return { toolDir: expandHome(config.get("toolDir") || ""), python: config.get("python") };
}

// The review workspace: prTriage.reviewWorkspace when set, otherwise
// `workspace` in the tool folder's config.local.json; null when neither is set.
function reviewWorkspace() {
  const configured = vscode.workspace.getConfiguration("prTriage").get("reviewWorkspace");
  if (configured) return path.resolve(expandHome(configured));
  const { toolDir } = settings();
  if (!toolDir) return null;
  try {
    const workspace = JSON.parse(fs.readFileSync(path.join(toolDir, "config.local.json"), "utf8")).workspace;
    return typeof workspace === "string" && workspace ? path.resolve(expandHome(workspace)) : null;
  } catch {
    return null;
  }
}

// Resolves true when the server answers its state endpoint.
function ping() {
  return new Promise((resolve) => {
    const req = http.get(
      { host: "127.0.0.1", port: PORT, path: "/api/state", headers: { Host: `localhost:${PORT}` }, timeout: 1500 },
      (res) => {
        res.resume();
        resolve(res.statusCode === 200);
      },
    );
    req.on("error", () => resolve(false));
    req.on("timeout", () => {
      req.destroy();
      resolve(false);
    });
  });
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

async function waitFor(up, timeoutMs) {
  for (let waited = 0; waited < timeoutMs; waited += 250) {
    if ((await ping()) === up) return true;
    await sleep(250);
  }
  return false;
}

// Starts server.py detached, so one server outlives this window and serves
// every VS Code window.
async function ensureServer() {
  if (await ping()) return;
  const { toolDir, python } = settings();
  if (!toolDir) throw new Error("set prTriage.toolDir to the folder that holds server.py");
  const script = path.join(toolDir, "server.py");
  if (!fs.existsSync(script)) throw new Error(`server.py not found in ${toolDir}`);
  const dataDir = path.join(toolDir, "data");
  fs.mkdirSync(dataDir, { recursive: true });
  const log = fs.openSync(path.join(dataDir, "server.log"), "a");
  let spawnError;
  const child = childProcess.spawn(python, [script], { cwd: toolDir, detached: true, stdio: ["ignore", log, log] });
  child.on("error", (err) => (spawnError = err));
  child.unref();
  fs.closeSync(log);
  if (!(await waitFor(true, 10000))) {
    throw new Error(spawnError ? `cannot run ${python}: ${spawnError.message}` : "server did not start; see data/server.log");
  }
}

async function stopServer() {
  const { toolDir } = settings();
  const pidFile = path.join(toolDir, "data", "server.pid");
  if (!toolDir || !fs.existsSync(pidFile)) return !(await ping());
  try {
    process.kill(Number(fs.readFileSync(pidFile, "utf8")), "SIGTERM");
  } catch (err) {
    if (err.code !== "ESRCH") throw err;
  }
  return waitFor(false, 5000);
}

// The page runs in an iframe; this tab relays the page's postMessage calls to
// the extension, accepting only messages from the page's own origin.
function pageHtml() {
  const src = `${PAGE_URL}/?v=${Date.now()}`;
  const nonce = crypto.randomBytes(16).toString("base64");
  return `<!doctype html>
<html><head><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; frame-src ${PAGE_URL}; style-src 'unsafe-inline'; script-src 'nonce-${nonce}';">
<style>html,body,iframe{margin:0;padding:0;width:100%;height:100%;border:0;overflow:hidden;}</style>
</head><body><iframe id="page" src="${src}"></iframe>
<script nonce="${nonce}">
const vscode = acquireVsCodeApi();
const frame = document.getElementById("page");
// Tells the page that this tab relays its messages, so it enables the review buttons.
frame.addEventListener("load", () => frame.contentWindow.postMessage({ source: "pr-triage-host", type: "hello", features: ["openFile", "openSessionPrompt"] }, "${PAGE_URL}"));
window.addEventListener("message", (event) => {
  if (event.origin === "${PAGE_URL}" && event.data && event.data.source === "pr-triage") vscode.postMessage(event.data);
});
</script></body></html>`;
}

const SESSION_ID = /^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$/;
const MAX_PROMPT = 1000;

// A warning when this window cannot start review sessions, otherwise null.
function reviewWorkspaceProblem() {
  const want = reviewWorkspace();
  if (!want) return "set `workspace` in config.local.json (or prTriage.reviewWorkspace) first.";
  const isOpen = (vscode.workspace.workspaceFolders || []).some((f) => path.resolve(f.uri.fsPath) === want);
  return isOpen ? null : `open this from the VS Code window that has ${want} open; review sessions live there.`;
}

// Opens a Claude Code tab: an existing session by id, or a new one with the
// prompt filled in but not sent.
// Opens a Markdown or Python file in an editor tab, for the page's links to
// design docs, review reports, skills, memories, and hook or Work Hub scripts:
// files under the home directory, or review runs in a Claude Code session
// scratchpad.
const SCRATCHPAD = /^\/private\/tmp\/claude-\d+\//;
const OPENABLE_EXTENSIONS = [".md", ".py"];

async function openLocalFile(file) {
  const resolved = path.resolve(file);
  const allowed = resolved.startsWith(os.homedir() + path.sep) || SCRATCHPAD.test(resolved);
  if (!allowed || !OPENABLE_EXTENSIONS.includes(path.extname(resolved)) || !fs.existsSync(resolved)) {
    vscode.window.showWarningMessage(`Work Hub: cannot open ${file}`);
    return;
  }
  await vscode.commands.executeCommand("vscode.open", vscode.Uri.file(resolved));
}

async function handlePageMessage(message) {
  if (message.type === "openFile" && typeof message.path === "string") return openLocalFile(message.path);
  let args;
  if (message.type === "openSession" && SESSION_ID.test(message.sessionId)) {
    const prompt = typeof message.prompt === "string" && message.prompt.length <= MAX_PROMPT ? message.prompt : undefined;
    args = [message.sessionId, prompt];
  } else if (message.type === "startReview" && typeof message.prompt === "string") {
    if (message.prompt.length > MAX_PROMPT) {
      vscode.window.showWarningMessage(`Work Hub: the prompt has ${message.prompt.length} characters; a new Claude tab takes at most ${MAX_PROMPT}.`);
      return;
    }
    args = [undefined, message.prompt];
  } else return;
  const problem = reviewWorkspaceProblem();
  if (problem) {
    vscode.window.showWarningMessage(`Work Hub: ${problem}`);
    return;
  }
  try {
    await vscode.commands.executeCommand("claude-vscode.editor.open", ...args);
  } catch (err) {
    showError(new Error(`could not open a Claude Code tab: ${err.message}`));
  }
}

function attach(newPanel, context) {
  panel = newPanel;
  panel.iconPath = {
    light: vscode.Uri.joinPath(context.extensionUri, "media", "icon-light.svg"),
    dark: vscode.Uri.joinPath(context.extensionUri, "media", "icon-dark.svg"),
  };
  panel.webview.onDidReceiveMessage(handlePageMessage);
  panel.onDidDispose(() => (panel = undefined));
}

async function withBusyStatus(task) {
  statusItem.text = "$(sync~spin) Work Hub";
  try {
    return await task();
  } finally {
    statusItem.text = STATUS_TEXT;
  }
}

async function showError(err) {
  const { toolDir } = settings();
  const choice = await vscode.window.showErrorMessage(`Work Hub: ${err.message}`, ...(toolDir ? ["Open log"] : []));
  if (choice === "Open log") {
    const logUri = vscode.Uri.file(path.join(toolDir, "data", "server.log"));
    vscode.window.showTextDocument(logUri);
  }
}

async function open(context) {
  try {
    await withBusyStatus(ensureServer);
  } catch (err) {
    return showError(err);
  }
  if (panel) {
    panel.reveal();
    return;
  }
  attach(
    vscode.window.createWebviewPanel(VIEW_TYPE, "Work Hub", vscode.ViewColumn.Active, {
      enableScripts: true,
      retainContextWhenHidden: true,
    }),
    context,
  );
  panel.webview.html = pageHtml();
}

async function restartServer() {
  try {
    await withBusyStatus(async () => {
      if (!(await stopServer())) throw new Error("a server without a pid file holds the port; stop it by hand");
      await ensureServer();
    });
  } catch (err) {
    return showError(err);
  }
  if (panel) panel.webview.html = pageHtml();
  vscode.window.setStatusBarMessage("Work Hub: server restarted", 3000);
}

function activate(context) {
  statusItem = vscode.window.createStatusBarItem(vscode.StatusBarAlignment.Left, 50);
  statusItem.text = STATUS_TEXT;
  statusItem.tooltip = "Open the PR review queue";
  statusItem.command = "prTriage.open";
  statusItem.show();

  // The server runs the auto-merge watcher; start it when PRs wait on it.
  const { toolDir } = settings();
  const autoMergeState = path.join(toolDir, "data", "auto_merge.json");
  try {
    if (toolDir && Object.keys(JSON.parse(fs.readFileSync(autoMergeState, "utf8"))).length) ensureServer().catch(showError);
  } catch (err) {
    if (err.code !== "ENOENT") showError(new Error(`cannot read ${autoMergeState}: ${err.message}`));
  }

  context.subscriptions.push(
    statusItem,
    vscode.commands.registerCommand("prTriage.open", () => open(context)),
    vscode.commands.registerCommand("prTriage.restartServer", restartServer),
    vscode.window.registerWebviewPanelSerializer(VIEW_TYPE, {
      async deserializeWebviewPanel(restored) {
        attach(restored, context);
        try {
          await ensureServer();
        } catch (err) {
          showError(err);
        }
        restored.webview.html = pageHtml();
      },
    }),
  );
}

function deactivate() {}

module.exports = { activate, deactivate };
