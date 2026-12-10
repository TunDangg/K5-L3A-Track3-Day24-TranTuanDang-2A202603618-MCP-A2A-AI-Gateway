// Tiny Chrome DevTools Protocol driver for demo screenshots (Node >= 22, no dependencies).
// Usage: node advanced/demo/cdp.mjs <script.json>
// script.json: { "chrome": "...", "width": 1400, "height": 900, "steps": [ ... ] }
//   {"goto": url} | {"wait": ms} | {"eval": js} | {"frameEval": js} | {"shot": "path.png"}
//   {"waitFor": js, "timeout": ms}   (polls js in the page until truthy)
// frameEval runs inside the first child iframe through an isolated world, so it works even
// for a sandboxed srcdoc iframe without allow-same-origin (it can click real buttons).
import { spawn } from "node:child_process";
import { mkdtempSync, readFileSync, writeFileSync, rmSync } from "node:fs";
import { tmpdir } from "node:os";
import { join } from "node:path";

const spec = JSON.parse(readFileSync(process.argv[2], "utf8"));
const chrome = spec.chrome || "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome";
const port = 9300 + Math.floor(Math.random() * 500);
const profile = mkdtempSync(join(tmpdir(), "cdp-"));
const proc = spawn(chrome, ["--headless=new", `--remote-debugging-port=${port}`,
  `--user-data-dir=${profile}`, "--no-first-run", "--hide-scrollbars",
  "--disable-site-isolation-trials", "--disable-features=IsolateOrigins,site-per-process",
  `--window-size=${spec.width || 1400},${spec.height || 900}`, "about:blank"], { stdio: "ignore" });

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
let target;
for (let i = 0; i < 50 && !target; i++) {
  try {
    const list = await (await fetch(`http://127.0.0.1:${port}/json`)).json();
    target = list.find((t) => t.type === "page");
  } catch { await sleep(200); }
}
const ws = new WebSocket(target.webSocketDebuggerUrl);
await new Promise((r) => ws.addEventListener("open", r));
let seq = 0;
const waiting = new Map();
ws.addEventListener("message", (e) => {
  const msg = JSON.parse(e.data);
  if (msg.id && waiting.has(msg.id)) { waiting.get(msg.id)(msg); waiting.delete(msg.id); }
});
const send = (method, params = {}) => new Promise((resolve, reject) => {
  const id = ++seq;
  waiting.set(id, (m) => (m.error ? reject(new Error(method + ": " + m.error.message)) : resolve(m.result)));
  ws.send(JSON.stringify({ id, method, params }));
});

await send("Page.enable");
await send("Runtime.enable");
await send("Emulation.setDeviceMetricsOverride",
  { width: spec.width || 1400, height: spec.height || 900, deviceScaleFactor: 1, mobile: false });

async function evaluate(expression, contextId) {
  const r = await send("Runtime.evaluate", { expression, awaitPromise: true, returnByValue: true,
                                             ...(contextId ? { contextId } : {}) });
  if (r.exceptionDetails) throw new Error(r.exceptionDetails.text + " " + expression);
  return r.result.value;
}
async function frameContext() {
  const tree = await send("Page.getFrameTree");
  const child = (tree.frameTree.childFrames || [])[0];
  if (!child) throw new Error("no iframe");
  const world = await send("Page.createIsolatedWorld", { frameId: child.frame.id, worldName: "demo" });
  return world.executionContextId;
}

try {
  for (const step of spec.steps) {
    if (step.goto) await send("Page.navigate", { url: step.goto });
    if (step.wait) await sleep(step.wait);
    if (step.eval) console.log("eval:", await evaluate(step.eval));
    if (step.frameEval) console.log("frameEval:", await evaluate(step.frameEval, await frameContext()));
    if (step.waitFor) {
      const end = Date.now() + (step.timeout || 15000);
      while (!(await evaluate(step.waitFor).catch(() => false))) {
        if (Date.now() > end) throw new Error("timeout waiting for " + step.waitFor);
        await sleep(200);
      }
    }
    if (step.shot) {
      const { data } = await send("Page.captureScreenshot", { format: "png" });
      writeFileSync(step.shot, Buffer.from(data, "base64"));
      console.log("saved", step.shot);
    }
  }
} finally {
  ws.close();
  proc.kill();
  await sleep(300);
  rmSync(profile, { recursive: true, force: true });
}
