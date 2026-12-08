// Screenshot helper: drives headless Chrome over CDP.
// usage: node shot.js <url> <outfile> [waitMs] [evalJs]
const { spawn } = require("child_process");
const fs = require("fs");
const http = require("http");

const [,, url, outfile, waitMs = "4000", evalJs = ""] = process.argv;
const CHROME = "C:\\Program Files\\Google\\Chrome\\Application\\chrome.exe";
const PORT = 9333 + Math.floor(Math.random() * 100);

const chrome = spawn(CHROME, [
  "--headless=new", "--no-sandbox", "--disable-gpu", "--remote-allow-origins=*",
  `--remote-debugging-port=${PORT}`,
  "--user-data-dir=" + process.cwd() + "/profile_" + Date.now(),
  "--window-size=1920,1080",
  "about:blank",
], { stdio: "ignore" });

function get(path) {
  return new Promise((res, rej) => {
    http.get({ host: "127.0.0.1", port: PORT, path }, (r) => {
      let b = ""; r.on("data", (c) => b += c); r.on("end", () => res(JSON.parse(b)));
    }).on("error", rej);
  });
}

const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

(async () => {
  let target;
  for (let i = 0; i < 40; i++) {
    try { const list = await get("/json"); target = list.find(t => t.type === "page"); if (target) break; } catch {}
    await sleep(250);
  }
  if (!target) throw new Error("no CDP target");
  const ws = new WebSocket(target.webSocketDebuggerUrl);
  let id = 0; const pending = new Map();
  const send = (method, params = {}) => new Promise((res) => {
    const mid = ++id; pending.set(mid, res);
    ws.send(JSON.stringify({ id: mid, method, params }));
  });
  ws.onmessage = (ev) => {
    const msg = JSON.parse(ev.data);
    if (msg.id && pending.has(msg.id)) { pending.get(msg.id)(msg.result); pending.delete(msg.id); }
  };
  await new Promise((r) => ws.onopen = r);
  await send("Page.enable");
  await send("Emulation.setDeviceMetricsOverride", { width: 1920, height: 1080, deviceScaleFactor: 1, mobile: false });
  await send("Page.navigate", { url });
  await sleep(parseInt(waitMs));
  if (evalJs) {
    await send("Runtime.evaluate", { expression: evalJs });
    await sleep(1500);
  }
  const shot = await send("Page.captureScreenshot", { format: "png" });
  fs.writeFileSync(outfile, Buffer.from(shot.data, "base64"));
  console.log("wrote", outfile);
  ws.close(); chrome.kill();
  process.exit(0);
})().catch((e) => { console.error(e.message); chrome.kill(); process.exit(1); });