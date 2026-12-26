"use strict";
let launch = new URLSearchParams(location.hash.slice(1)).get("token");
history.replaceState(null, "", "/");
const $ = id => document.getElementById(id);
const tabs = [...document.querySelectorAll('[role="tab"]')];
const dialog = document.querySelector("dialog");
let session = sessionStorage.getItem("memcore");
let timer;
let busy = false;
let active = 0;

function el(tag, text, style) {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (style) node.className = style;
  return node;
}
function row(name, value, style) {
  const line = el("div", "", "row");
  line.append(el("span", name), el("span", value, style));
  return line;
}
function button(text, click, style) {
  const b = el("button", text, style);
  b.type = "button";
  b.onclick = click;
  return b;
}
function message(text, failed = false) {
  $("notice").textContent = text;
  $("notice").className = failed ? "FAIL" : "PASS";
}
function stop(text) {
  clearInterval(timer);
  sessionStorage.removeItem("memcore");
  session = null;
  if (dialog.open) dialog.close();
  document.querySelector("main").replaceChildren(el("p", text));
  document.querySelector("header").inert = true;
}
async function api(path, body = {}, poll = false) {
  const headers = {"Content-Type": "application/json"};
  if (session && path !== "session") headers["X-MemCore-Session"] = session;
  if (poll) headers["X-MemCore-Poll"] = "1";
  const response = await fetch("/api/" + path, {
    method: "POST", headers, body: JSON.stringify(body), cache: "no-store", redirect: "error"
  });
  const data = await response.json();
  if (!response.ok) throw Object.assign(new Error(), {status: response.status, code: data.code});
  return data;
}
async function run(action) {
  try {
    await action();
  } catch (err) {
    if (!session && !$("notice")) return;
    if (err.status === 403) return stop("会话已失效或启动链接已使用。请重新运行 memcore ui。");
    if (err.status === 409) {
      message("记录已变化或写入冲突。请核对最新内容后重新确认。", true);
      try { await refresh(); } catch { message("写入冲突，刷新失败，请重新加载。", true); }
    } else {
      message(({400:"请核对输入内容。", 404:"未找到对应记录。", 413:"输入过长，请缩短后重试。"})[err.status]
        || "请求未完成。请检查本地服务并刷新状态。", true);
    }
  }
}

function confirmAction(title, nodes, accept) {
  $("confirm-title").textContent = title;
  $("confirm-body").replaceChildren(...nodes);
  $("accept").textContent = accept;
  return new Promise(resolve => {
    dialog.addEventListener("close", () => {
      const value = dialog.returnValue;
      dialog.returnValue = '';
      $("confirm-body").replaceChildren();
      resolve(value === "confirm");
    }, {once: true});
    dialog.showModal();
  });
}
function field(text, control) {
  const label = el("label", text);
  label.append(control);
  return label;
}
async function write(route, data) {
  if (busy) return;
  busy = true;
  try {
    const result = await api(route, data);
    if (route === "shutdown") return stop("本地服务已关闭，可以关闭此页。");
    const git = result.git;
    $("backup").hidden = git.state !== "persisted_unbacked";
    if (git.state === "persisted_unbacked") message("远端备份未完成，请勿重复提交。", true);
    else if (git.state === "committed_local") message("已提交到本地，尚未推送。");
    else if (git.state === "skipped") message("Git 自动备份已关闭。");
    else message(git.pushed ? "已完成并推送备份。" : "操作已完成。");
    $("hits").replaceChildren();
    $("history").replaceChildren();
    $("trace").replaceChildren();
    await refresh();
    $("notice").scrollIntoView({block: "nearest"});
  } finally { busy = false; }
}

const statusText = {PASS:"通过", WARN:"提醒", FAIL:"异常", active:"有效", retracted:"已撤回", superseded:"已取代", expired:"已过期"};
const labels = {"embed-daemon":"向量服务", "sqlite-index":"索引库", "cursors-backup":"游标备份",
  "client-mismatch":"客户端一致性", "codex-hooks-trust":"Codex 授权", "runtime-surface":"运行环境",
  "recall-logs":"召回记录", "hook-errors":"Hook 错误", "nightly-runs":"夜间任务", "working-md":"工作摘要",
  "profile-freshness":"画像时效", permissions:"文件权限", "git-backup":"Git 备份"};
async function health() {
  let h;
  try {
    h = await api("health", {}, true);
  } catch (err) {
    if (!err.status && session) return stop("与本地服务的连接已断开。请重新运行 memcore ui。");
    throw err;
  }
  $("idle").textContent = "剩余 " + Math.ceil(h.idle_seconds / 60) + " 分钟";
  $("health").replaceChildren(row("向量服务", {online:"在线", offline:"离线", disabled:"已停用"}[h.daemon]),
    row("检索索引", h.index ? "已建立" : "未建立"), row("Git 事务", h.pending_git_tx ? "待恢复" : "无待处理"));
}
async function overview() {
  const [d, w] = await Promise.all([api("overview"), api("working")]);
  $("counts").replaceChildren(...Object.entries(d.counts).map(([key, count]) => {
    const item = el("div", "", key);
    item.append(el("strong", count), el("span", statusText[key]));
    return item;
  }));
  $("checks").replaceChildren(...d.checks.map(c => row(labels[c.name] || c.name, statusText[c.status] || c.status, c.status)));
  $("policy").replaceChildren(row("备份策略", !d.git.auto_commit ? "关闭" : d.git.auto_push ? "自动推送" : "仅本地提交"),
    row("活跃事项", d.working_count));
  $("backup").hidden = !d.sync_pending && !d.pending_git_tx;
  $("review").textContent = "待审提案 · " + d.pending_proposals + "  →";
  $("topics").replaceChildren(...w.items.map(item => el("div", item.topic)));
  if (!w.items.length) $("topics").append(el("p", "暂无活跃事项"));
  $("working").textContent = w.text || "暂无工作摘要";
  await health();
}

const sections = {1:"身份", 3:"目标", 4:"学习与做事方式", 5:"生活", 6:"沟通", 7:"未定项"};
async function judge(p, hash, approve) {
  const select = el("select");
  select.required = true;
  select.add(new Option("请选择写入章节", ""));
  for (const [id, label] of Object.entries(sections)) select.add(new Option("§" + id + " " + label, id));
  const input = el("input");
  const fields = approve ? [field("写入章节", select), field("修订文字（留空采用原文）", input)] : [field("拒绝理由（可选）", input)];
  if (!await confirmAction(approve ? "批准画像提案" : "拒绝画像提案",
      [el("pre", p.content), ...fields], approve ? "确认写入" : "确认拒绝")) return;
  await write(approve ? "proposals/approve" : "proposals/reject", {
    proposal_id:p.proposal_id, expected_profile_sha256:hash,
    ...(approve ? {section:Number(select.value), custom_text:input.value} : {reason:input.value})
  });
}
async function profile() {
  const d = await api("profile");
  $("core").textContent = d.text || "暂无画像";
  $("pending").textContent = "待审提案 · " + d.pending_count;
  $("proposals").replaceChildren(...d.proposals.map(p => {
    const card = el("article", "", "entry");
    const buttons = el("div", "", "actions");
    buttons.append(button("批准", () => run(() => judge(p, d.profile_sha256, true)), "primary"),
      button("拒绝", () => run(() => judge(p, d.profile_sha256, false))));
    card.append(el("h3", p.content), el("p", "证据 · " + p.evidence), el("p", "依据 · " + p.rationale),
      el("p", "风险 · " + p.risk), buttons);
    return card;
  }));
  if (!d.pending_count) $("proposals").append(el("p", "没有待审核的提案。"));
}

async function preview(id) {
  const d = await api("forget/preview", {mem_id:id});
  const reason = el("input");
  const refs = d.possible_references;
  const details = el("details");
  details.append(el("summary", "查看完整影响清单"), el("pre", JSON.stringify(d, null, 2)));
  if (!await confirmAction("撤回记忆", [el("pre", id + " · " + d.target.doc_path),
      row("同源记录", d.same_source.length), row("可能关联的工作项", refs.working.length),
      row("可能关联的提案", refs.profile_proposals.length), details,
      el("p", "仅撤回该条记忆，关联内容保持原样。可从撤回记录恢复。"), field("原因（可选）", reason)], "确认撤回")) return;
  await write("forget", {mem_id:id, expected_impact_digest:d.impact_digest, reason:reason.value});
}
async function records() {
  const d = await api("undo/list");
  $("records").replaceChildren(...d.items.map(item => {
    const line = row(item.ts + " · " + item.mem_id, item.undone ? "已恢复" : item.doc_path);
    if (!item.undone) line.append(button("恢复", () => run(async () => {
      if (await confirmAction("恢复记忆", [el("pre", item.mem_id + " · " + item.doc_path)], "确认恢复"))
        await write("undo", {tx_id:item.tx_id});
    })));
    return line;
  }));
  if (!d.items.length) $("records").append(el("p", "暂无撤回记录"));
}
function renderRows(target, rows, chain) {
  const list = $(target);
  list.replaceChildren(...rows.map(r => {
    const card = el("article", "", "entry");
    card.append(el("div", [r.doc_date, r.mem_id, statusText[r.status], r.retracted_at || r.superseded_at].filter(Boolean).join(" · "), "muted"));
    if (r.title) card.append(el("h3", r.title));
    card.append(el("pre", r.body_redacted ? "正文已隐藏" : r.fact));
    if (chain) {
      for (const [name, map] of [["上游", chain.upstream], ["下游", chain.downstream]]) {
        if (Object.hasOwn(map, r.mem_id)) card.append(el("p", name + " · " + map[r.mem_id].join("、")));
      }
    } else {
      card.append(el("p", ["综合 " + r.fused, "向量 " + r.vec_sim, "BM25 " + r.bm25_norm].join("  ·  ")));
      card.append(button("查看时间线", () => {
        $("filters").reset();
        $("filters").elements.mem_id.value = r.mem_id;
        activate(2);
      }));
    }
    if (r.status !== "retracted") card.append(button("预览撤回", () => run(() => preview(r.mem_id))));
    return card;
  }));
  if (!rows.length) list.append(el("p", "没有符合条件的记录。"));
}
const values = form => Object.fromEntries(new FormData($(form)));
async function search() {
  const args = values("query");
  if (!args.query.trim()) return;
  const d = await api("search", {...args, top_k:Number(args.top_k)});
  const t = d.trace;
  $("trace").replaceChildren(row("召回模式", t.mode + " · " + t.elapsed_ms + " ms"),
    row("查询实体 / 目录实体", [t.query_entities.join("、") || "无", t.cwd_entities.join("、") || "无"].join(" / ")),
    row("分词", t.query_tokens.join(" · ") || "无"), row("策略过滤", t.policy_pruned),
    row("重排", t.reranker_used ? "已使用" : "未使用"), row("跳过原因", t.skip_reason || "无"));
  renderRows("hits", d.hits);
}
async function timeline() {
  const args = values("filters");
  if (!Object.values(args).some(v => v.trim())) return;
  const d = await api("timeline", args);
  renderRows("history", d.items, d);
}
function refresh() { return [overview, search, timeline, profile, records][active](); }
function activate(i) {
  active = i;
  message("");
  tabs.forEach((tab, n) => {
    tab.setAttribute("aria-selected", String(i === n));
    tab.tabIndex = i === n ? 0 : -1;
    $(tab.getAttribute("aria-controls")).hidden = i !== n;
  });
  tabs[i].focus();
  run(refresh);
}
tabs.forEach((tab, i) => {
  tab.onclick = () => activate(i);
  tab.onkeydown = event => {
    if (!["ArrowLeft", "ArrowRight"].includes(event.key)) return;
    event.preventDefault();
    activate((i + (event.key === "ArrowRight" ? 1 : -1) + tabs.length) % tabs.length);
  };
});
$("review").onclick = () => activate(3);
$("refresh").onclick = $("reload").onclick = () => run(refresh);
for (const [id, action] of [["query", search], ["filters", timeline], ["preview", () => preview(values("preview").mem_id)]]) {
  $(id).onsubmit = event => { event.preventDefault(); message(""); run(action); };
}
$("retry").onclick = () => run(async () => {
  if (await confirmAction("重试 Git 备份", [el("p", "将按照当前 Git 配置恢复待处理事务并重试备份。")], "确认重试"))
    await write("git/retry", {});
});
$("exit").onclick = () => run(async () => {
  if (await confirmAction("退出看板", [el("p", "将关闭本地服务及当前会话。")], "退出"))
    await write("shutdown", {});
});
run(async () => {
  if (launch) {
    session = (await api("session", {token:launch})).session;
    sessionStorage.setItem("memcore", session);
  }
  if (!session) return stop("请通过 memcore ui 生成的启动链接打开看板。");
  launch = null;
  timer = setInterval(() => run(health), 15000);
  await overview();
});
