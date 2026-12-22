import fs from "node:fs";
import vm from "node:vm";

const htmlPath = process.argv[2];
if (!htmlPath) {
  console.log("FAIL S0 未给 HTML 文件路径");
  process.exit(2);
}
const html = fs.readFileSync(htmlPath, "utf8");
const scriptMatch = /<script>([\s\S]*?)<\/script>/.exec(html);
if (!scriptMatch) {
  console.log("FAIL S0 页面里找不到 script");
  process.exit(2);
}
const code = scriptMatch[1];

const printed = [];
function P(name, cond, detail = "") {
  const line = `${cond ? "PASS" : "FAIL"} ${name}${detail ? " " + detail : ""}`;
  printed.push(line);
  console.log(line);
}

function parseHTML(source, parent) {
  const re = /<(\/?)([a-zA-Z0-9]+)([^>]*)>/g;
  const stack = [parent];
  let last = 0;
  let mm;
  while ((mm = re.exec(source))) {
    const text = source.slice(last, mm.index);
    if (text) stack[stack.length - 1]._text += text;
    last = re.lastIndex;
    if (mm[1] === "/") {
      if (stack.length > 1) stack.pop();
      continue;
    }
    const el = new El(mm[2]);
    const attrs = mm[3] || "";
    const im = /id="([^"]*)"/.exec(attrs);
    if (im) el.id = im[1];
    const cm = /class="([^"]*)"/.exec(attrs);
    if (cm) el.className = cm[1];
    stack[stack.length - 1].appendChild(el);
    if (!/\/>$/.test(mm[0])) stack.push(el);
  }
  const tail = source.slice(last);
  if (tail) stack[stack.length - 1]._text += tail;
}

function descendants(el, out = []) {
  for (const c of el.children) {
    out.push(c);
    descendants(c, out);
  }
  return out;
}

function matches(el, part) {
  if (part.startsWith("#")) return el.id === part.slice(1);
  if (part.startsWith(".")) return el.className.split(/\s+/).includes(part.slice(1));
  return el.tagName === part.toUpperCase();
}

function queryAll(root, selector) {
  const parts = String(selector).trim().split(/\s+/);
  let cur = [root];
  for (const part of parts) {
    const next = [];
    for (const base of cur) {
      for (const d of descendants(base)) {
        if (matches(d, part)) next.push(d);
      }
    }
    cur = next;
  }
  return cur;
}

class El {
  constructor(tag) {
    this.tagName = String(tag).toUpperCase();
    this.children = [];
    this.parentNode = null;
    this.id = "";
    this.className = "";
    this._text = "";
    this.disabled = false;
    this.hidden = false;
    this.value = "";
    this.onclick = null;
  }
  appendChild(c) {
    c.parentNode = this;
    this.children.push(c);
    return c;
  }
  set textContent(v) {
    this._text = String(v);
    this.children = [];
  }
  get textContent() {
    return this._text + this.children.map((c) => c.textContent).join("");
  }
  set innerHTML(v) {
    this.children = [];
    this._text = "";
    parseHTML(String(v), this);
  }
  get innerHTML() {
    return this._text + this.children.map((c) => c.outerHTML()).join("");
  }
  outerHTML() {
    const t = this.tagName.toLowerCase();
    const cls = this.className ? ` class="${this.className}"` : "";
    return `<${t}${cls}>${this.innerHTML}</${t}>`;
  }
  querySelector(sel) {
    return queryAll(this, sel)[0] || null;
  }
  querySelectorAll(sel) {
    return queryAll(this, sel);
  }
}

const docRoot = new El("#document");
const byId = new Map();
const document = {
  body: new El("body"),
  getElementById(id) {
    let el = byId.get(id);
    if (!el) {
      el = new El("div");
      el.id = id;
      byId.set(id, el);
      docRoot.appendChild(el);
    }
    return el;
  },
  createElement(tag) {
    return new El(tag);
  },
  querySelectorAll(sel) {
    return queryAll(docRoot, sel);
  },
  querySelector(sel) {
    return queryAll(docRoot, sel)[0] || null;
  },
};

const tick = () => new Promise((r) => setTimeout(r, 5));
const jsonResp = (payload, httpOk = true) => ({ ok: httpOk, json: async () => payload });

let feedbackMode = "ok";
let resolveFb = null;
let pendingFb = [];
let routePayload = null;
const fetchLog = [];
function fetchImpl(path, opt) {
  fetchLog.push({ path, opt });
  if (path === "/api/route") return Promise.resolve(jsonResp(routePayload));
  if (path === "/api/status") return Promise.resolve(jsonResp({ ok: true, counts: { nodes: 0, runs: 0, events: 0 }, schema_version: 10, integrity: "ok", database: "stub" }));
  if (path === "/api/feedback") {
    if (feedbackMode === "throw") return Promise.reject(new Error("网络断了"));
    if (feedbackMode === "okfalse") return Promise.resolve(jsonResp({ ok: false, error: "run 未结算" }));
    if (feedbackMode === "defer") return new Promise((res) => { pendingFb.push(res); resolveFb = res; });
    return Promise.resolve(jsonResp({ ok: true }));
  }
  return Promise.resolve(jsonResp({
    ok: true,
    counts: { nodes: 0, runs: 0, events: 0 },
    schema_version: 10,
    integrity: "ok",
    database: "stub",
  }));
}

const payload = {
  ok: true,
  run_id: 7,
  nodes: [
    { id: 11, title: "甲", trigger: "a", body: "正文A", tool: "", pheromone: 1.0, score: 0.9 },
    { id: 12, title: "乙", trigger: "b", body: "正文B", tool: "", pheromone: 0.8, score: 0.7 },
    { id: 13, title: "丙", trigger: "c", body: "正文C", tool: "", pheromone: 0.6, score: 0.5 },
  ],
};

async function main() {
  const sandbox = {
    document,
    fetch: fetchImpl,
    console,
    alert: () => {},
    setTimeout,
    clearTimeout,
    navigator: { clipboard: { writeText: async () => {} } },
  };
  sandbox.window = sandbox;
  sandbox.globalThis = sandbox;
  vm.createContext(sandbox);
  vm.runInContext(code, sandbox, { filename: "launcher_inline.js" });
  await tick();

  const renderWith = async (data) => {
    routePayload = data;
    vm.runInContext("route()", sandbox);
    await tick();
    await tick();
  };
  const buttons = () => document.querySelectorAll("#results .result button");
  const badBtn = () => buttons().filter((b) => b.textContent.includes("这条不对"));
  const goodBtn = () => buttons().filter((b) => b.textContent.includes("这条有用"));
  const fbCalls = () => fetchLog.filter((c) => c.path === "/api/feedback");

  await renderWith(payload);
  const first = buttons();
  P("S1 每条结果两个按钮（3 条共 6 个）",
    first.length === 6 && badBtn().length === 3 && goodBtn().length === 3,
    `按钮数=${first.length} 这条不对=${badBtn().length} 这条有用=${goodBtn().length}`);

  feedbackMode = "defer";
  resolveFb = null;
  const beforeS2 = fbCalls().length;
  let p2 = null;
  if (badBtn().length) p2 = badBtn()[1].onclick();
  const afterClick = buttons();
  const allDisabledNow = afterClick.length === 6 && afterClick.every((b) => b.disabled === true);
  const s2Calls = fbCalls().slice(beforeS2);
  const body2 = s2Calls.length ? JSON.parse(s2Calls[0].opt.body) : null;
  P("S2 点这条不对后 await 前全部按钮禁用且提交 score=0",
    !!p2 && allDisabledNow && s2Calls.length === 1 && !!body2 && body2.score === 0
      && JSON.stringify(body2.used_ids) === JSON.stringify([12]) && body2.run_id === 7,
    `已传${p2 ? "调用" : "未调用"} 全禁=${allDisabledNow} 请求数=${s2Calls.length} body=${JSON.stringify(body2)}`);

  if (p2 && resolveFb) {
    resolveFb(jsonResp({ ok: true }));
    await p2;
    await tick();
  }
  const msg3 = document.getElementById("routeMsg");
  const held = buttons();
  P("S3 响应 ok===true 后保持禁用并显示反馈已记录",
    !!p2 && held.length === 6 && held.every((b) => b.disabled === true)
      && msg3.textContent === "反馈已记录",
    `禁用=${held.length === 6 && held.every((b) => b.disabled)} 文案=${JSON.stringify(msg3.textContent)}`);

  feedbackMode = "okfalse";
  await renderWith(payload);
  let p4 = null;
  if (badBtn().length) p4 = badBtn()[0].onclick();
  if (p4) await p4;
  await tick();
  const h4 = buttons();
  const msg4 = document.getElementById("routeMsg");
  P("S4 响应 ok:false 时恢复可点并显示错误且不提示成功",
    !!p4 && h4.length === 6 && h4.every((b) => !b.disabled)
      && !msg4.textContent.includes("反馈已记录") && String(msg4.className).includes("error"),
    `可点=${h4.length === 6 && h4.every((b) => !b.disabled)} 文案=${JSON.stringify(msg4.textContent)} class=${msg4.className}`);

  feedbackMode = "throw";
  await renderWith(payload);
  let p5 = null;
  if (badBtn().length) p5 = badBtn()[0].onclick();
  if (p5) await p5;
  await tick();
  const h5 = buttons();
  const msg5 = document.getElementById("routeMsg");
  P("S5 网络错误时恢复可点且不提示成功",
    !!p5 && h5.length === 6 && h5.every((b) => !b.disabled)
      && !msg5.textContent.includes("反馈已记录"),
    `可点=${h5.length === 6 && h5.every((b) => !b.disabled)} 文案=${JSON.stringify(msg5.textContent)}`);

  feedbackMode = "ok";
  await renderWith(payload);
  let p6 = null;
  if (badBtn().length) p6 = badBtn()[0].onclick();
  if (p6) await p6;
  await tick();
  const h6 = buttons();
  const lockedOk = h6.length === 6 && h6.every((b) => b.disabled === true);
  await renderWith(payload);
  const h6b = buttons();
  P("S6 成功后新一次查询重新可点（旧锁不带走）",
    !!p6 && lockedOk && h6b.length === 6 && h6b.every((b) => !b.disabled),
    `成功后禁用=${lockedOk} 新结果可点=${h6b.length === 6 && h6b.every((b) => !b.disabled)}`);

  feedbackMode = "defer";
  resolveFb = null;
  const beforeS7 = fbCalls().length;
  await renderWith(payload);
  let p7a = null;
  let p7b = null;
  if (badBtn().length) {
    const target = badBtn()[0];
    p7a = target.onclick();
    p7b = target.onclick();
  }
  const s7Calls = fbCalls().length - beforeS7;
  if (resolveFb) resolveFb(jsonResp({ ok: true }));
  if (p7a) await p7a;
  if (p7b) await p7b;
  await tick();
  const h7 = buttons();
  P("S7 连点两次只发出一个请求且仍保持禁用",
    s7Calls === 1 && h7.length === 6 && h7.every((b) => b.disabled === true),
    `请求数=${s7Calls} 保持禁用=${h7.length === 6 && h7.every((b) => b.disabled)}`);

  feedbackMode = "ok";
  await renderWith(payload);
  let p8 = null;
  if (goodBtn().length) p8 = goodBtn()[0].onclick();
  if (p8) await p8;
  await tick();
  const s8Calls = fbCalls();
  const body8 = s8Calls.length ? JSON.parse(s8Calls[s8Calls.length - 1].opt.body) : null;
  P("S8 点这条有用提交 score=1",
    !!p8 && !!body8 && body8.score === 1 && JSON.stringify(body8.used_ids) === JSON.stringify([11]),
    `body=${JSON.stringify(body8)}`);

  const payloadB = {
    ok: true,
    run_id: 8,
    nodes: [
      { id: 21, title: "丁", trigger: "d", body: "正文D", tool: "", pheromone: 1.0, score: 0.9 },
      { id: 22, title: "戊", trigger: "e", body: "正文E", tool: "", pheromone: 0.8, score: 0.7 },
    ],
  };

  feedbackMode = "defer";
  pendingFb = [];
  resolveFb = null;
  await renderWith(payload);
  let p9a = null;
  if (badBtn().length) p9a = badBtn()[0].onclick();
  const old9Sent = fbCalls().length;
  await renderWith(payloadB);
  const h9new = buttons();
  const new9Enabled = h9new.length === 4 && h9new.every((b) => !b.disabled);
  if (pendingFb.length) pendingFb[0](jsonResp({ ok: true }));
  if (p9a) await p9a;
  await tick();
  const h9 = buttons();
  const msg9 = document.getElementById("routeMsg");
  P("S9 旧反馈未返回时发起新查询：旧请求成功不回写新结果",
    !!p9a && old9Sent >= 1 && new9Enabled
      && h9.length === 4 && h9.every((b) => !b.disabled)
      && !msg9.textContent.includes("反馈已记录") && msg9.textContent.includes("找到"),
    `新查询可点=${new9Enabled} 新按钮数=${h9.length} 旧成功后新按钮禁用=${h9.length > 0 && h9.every((b) => b.disabled)} 文案=${JSON.stringify(msg9.textContent)}`);

  feedbackMode = "defer";
  pendingFb = [];
  resolveFb = null;
  await renderWith(payload);
  let p10a = null;
  if (badBtn().length) p10a = badBtn()[0].onclick();
  await renderWith(payloadB);
  let p10b = null;
  if (badBtn().length) p10b = badBtn()[0].onclick();
  const h10lock = buttons();
  const locked10 = h10lock.length === 4 && h10lock.every((b) => b.disabled === true);
  if (pendingFb.length) pendingFb[0](jsonResp({ ok: false, error: "run 未结算" }));
  if (p10a) await p10a;
  await tick();
  const h10mid = buttons();
  const msg10 = document.getElementById("routeMsg");
  const stillLocked = h10mid.length === 4 && h10mid.every((b) => b.disabled === true);
  const notPolluted = !String(msg10.className).includes("error") && !msg10.textContent.includes("未结算");
  if (pendingFb.length > 1) pendingFb[1](jsonResp({ ok: true }));
  if (p10b) await p10b;
  await tick();
  const h10end = buttons();
  P("S10 旧反馈失败不改新结果按钮与提示（新反馈锁不被旧请求解开）",
    !!p10a && !!p10b && locked10 && stillLocked && notPolluted
      && h10end.length === 4 && h10end.every((b) => b.disabled === true)
      && msg10.textContent === "反馈已记录",
    `新锁=${locked10} 旧失败后仍锁=${stillLocked} 提示未被污染=${notPolluted} 终态=${JSON.stringify(msg10.textContent)}`);

  const failCount = printed.filter((l) => l.startsWith("FAIL")).length;
  console.log(`通过 ${printed.length - failCount} 失败 ${failCount}`);
  process.exit(failCount ? 1 : 0);
}

main().catch((err) => {
  console.log(`FAIL S9 DOM 桩执行异常 ${err && err.stack ? String(err.stack).split("\n")[0] : err}`);
  process.exit(1);
});
