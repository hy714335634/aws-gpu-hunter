/* GPU 容量管理控制台。原生 JS，不依赖任何外部资源。
   页面只读写状态；实例申请、调度和通知都在 AWS 里运行，关闭页面不影响。 */
(function () {
  "use strict";

  var S = { session: null, view: null, arg: null, frame: null, summary: null, timer: null, lastLoad: 0,
            lastSummary: 0, cache: {}, data: {}, inflight: {}, loading: {}, writes: 0, writing: 0, shown: null, fresh: false };
  var $ = function (id) { return document.getElementById(id); };
  var store = {
    get: function (k, d) { try { var v = localStorage.getItem("gh-" + k); return v == null ? d : JSON.parse(v); } catch (e) { return d; } },
    set: function (k, v) { try { localStorage.setItem("gh-" + k, JSON.stringify(v)); } catch (e) { /* 无痕模式 */ } }
  };

  /* ---------- DOM ---------- */
  function h(tag, attrs) {
    var el = document.createElement(tag), k, i;
    for (k in attrs || {}) {
      var v = attrs[k];
      if (v == null || v === false) continue;
      if (k === "class") el.className = v;
      else if (k === "style") Object.assign(el.style, v);
      else if (k === "dataset") Object.assign(el.dataset, v);
      else if (k.slice(0, 2) === "on") el.addEventListener(k.slice(2), v);
      else if (k === "value" || k === "checked" || k === "disabled" || k === "indeterminate") el[k] = v;
      else el.setAttribute(k, v === true ? "" : v);
    }
    for (i = 2; i < arguments.length; i++) append(el, arguments[i]);
    return el;
  }
  function append(el, child) {
    if (child == null || child === false) return;
    if (Array.isArray(child)) child.forEach(function (c) { append(el, c); });
    else el.append(child);
  }
  function fill(el) {
    el.textContent = "";
    for (var i = 1; i < arguments.length; i++) append(el, arguments[i]);
    return el;
  }
  var PATHS = {
    grid: "M4 4h6v6H4zM14 4h6v6h-6zM4 14h6v6H4zM14 14h6v6h-6z",
    list: "M9 6h11M9 12h11M9 18h11M4 6h.01M4 12h.01M4 18h.01",
    server: "M4 4h16v7H4zM4 13h16v7H4zM8 7.5h.01M8 16.5h.01",
    chip: "M7 7h10v10H7zM10 3v4M14 3v4M10 17v4M14 17v4M3 10h4M3 14h4M17 10h4M17 14h4",
    file: "M6 3h8l4 4v14H6zM14 3v4h4M9 12h6M9 16h6",
    gauge: "M4 18a8 8 0 1 1 16 0M12 18l4-5",
    sliders: "M4 7h10M18 7h2M4 17h4M12 17h8M16 5v4M10 15v4",
    copy: "M9 9h11v11H9zM5 15H4V4h11v1",
    refresh: "M20 11a8 8 0 0 0-14.9-3.9M4 4v4h4M4 13a8 8 0 0 0 14.9 3.9M20 20v-4h-4",
    alert: "M12 4l9 16H3zM12 10v4M12 17h.01",
    check: "M5 12.5l4.5 4.5L19 7.5",
    x: "M6 6l12 12M18 6L6 18",
    search: "M11 4a7 7 0 1 1 0 14 7 7 0 0 1 0-14zM20 20l-4-4",
    pause: "M9 5v14M15 5v14",
    play: "M8 5l11 7-11 7z",
    more: "M5 11a1 1 0 1 0 0 2 1 1 0 1 0 0-2zM12 11a1 1 0 1 0 0 2 1 1 0 1 0 0-2zM19 11a1 1 0 1 0 0 2 1 1 0 1 0 0-2z",
    back: "M15 5l-7 7 7 7",
    plus: "M12 5v14M5 12h14",
    download: "M12 4v11M7 11l5 5 5-5M5 20h14",
    power: "M12 4v8M7 7a7 7 0 1 0 10 0",
    lock: "M6 11h12v9H6zM9 11V8a3 3 0 0 1 6 0v3"
  };
  function icon(name) {
    var svg = document.createElementNS("http://www.w3.org/2000/svg", "svg");
    svg.setAttribute("viewBox", "0 0 24 24"); svg.setAttribute("class", "i"); svg.setAttribute("aria-hidden", "true");
    var path = document.createElementNS("http://www.w3.org/2000/svg", "path");
    path.setAttribute("d", PATHS[name]); svg.append(path);
    return svg;
  }
  function btn(label, onclick, cls, ic) {
    return h("button", { type: "button", class: "btn " + (cls || ""), onclick: onclick }, ic ? icon(ic) : null, label);
  }
  function iconBtn(name, label, onclick) {
    return h("button", { type: "button", class: "btn icon", "aria-label": label, title: label, onclick: function (e) { e.stopPropagation(); onclick(e); } }, icon(name));
  }

  /* ---------- 格式化 ---------- */
  function money(n, digits) { return n == null ? "—" : "$" + Number(n).toLocaleString("en-US", { maximumFractionDigits: digits == null ? 2 : digits, minimumFractionDigits: digits == null ? 2 : digits }); }
  function epoch(v) { return typeof v === "number" ? v * 1000 : Date.parse(v); }
  function ago(v) {
    if (!v) return "—";
    var s = Math.max(0, Math.round((Date.now() - epoch(v)) / 1000));
    return s < 90 ? s + " 秒前" : s < 5400 ? Math.round(s / 60) + " 分钟前" : s < 172800 ? Math.round(s / 3600) + " 小时前" : Math.round(s / 86400) + " 天前";
  }
  function dur(hours) {
    var m = Math.round(hours * 60);
    return m < 60 ? m + " 分钟" : m < 2880 ? Math.floor(m / 60) + " 小时 " + (m % 60) + " 分" : Math.floor(m / 1440) + " 天 " + Math.floor((m % 1440) / 60) + " 小时";
  }
  function clock(v) {
    var d = new Date(epoch(v)), t = d.toLocaleTimeString("zh-CN", { hour12: false });
    return d.toDateString() === new Date().toDateString() ? t : (d.getMonth() + 1) + "-" + d.getDate() + " " + t.slice(0, 5);
  }
  /* 48xlarge 是这里的常规规格，只写系列名；其他规格写全称，避免同系列两个机型看起来一样 */
  function short(t) { var p = t.split("."); return p[1] === "48xlarge" ? p[0] : t; }
  function chip(kind, label, live) { return h("span", { class: "chip " + kind }, live ? h("span", { class: "live" }) : null, label); }
  var REQ = { running: ["run", "进行中"], paused: ["warn", "已暂停"], satisfied: ["ok", "已满足"], cancelled: ["", "已取消"], expired: ["", "已过期"] };
  var LIVE = { starting: ["run", "启动中"], hunting: ["run", "申请中"], launching: ["ok", "实例启动中"], confirming: ["run", "确认中"], throttled: ["warn", "限流退避"], quota: ["warn", "配额不足"], error: ["bad", "配置错误"], waiting: ["", "等待实例启动"], idle: ["", "空闲"], start_error: ["bad", "启动失败"] };
  var NODE = { running: ["ok", "运行中"], pending: ["run", "启动中"], stopping: ["warn", "停止中"], stopped: ["warn", "已停止"], "shutting-down": ["", "释放中"], terminated: ["", "已终止"] };
  var CELL = { no_capacity: "容量不足", launched: "已开通", quota: "配额不足", error: "配置错误", throttled: "限流", confirming: "确认中" };
  var CODE = { InsufficientInstanceCapacity: "容量不足", RequestLimitExceeded: "API 限流", VcpuLimitExceeded: "vCPU 配额不足", InstanceLimitExceeded: "实例配额不足", Launched: "已开通", Unsupported: "可用区不支持", UnauthorizedOperation: "权限不足", NotConfigured: "缺模板或子网" };
  var PRI = { 1: "高", 2: "中", 3: "低" };
  function status(map, key, live) { var v = map[key] || ["", key || "—"]; return chip(v[0], v[1], live); }
  function pri(p) { return h("span", { class: "pri p" + (p || 2), title: "优先级" }, PRI[p || 2]); }

  /* ---------- 接口 ---------- */
  function key() { return sessionStorage.getItem("gh-key") || ""; }
  /* background：要跑很久、又没有先改页面的写操作，期间别的页面照常轮询 */
  function api(method, path, body, background) {
    var write = method !== "GET" && path !== "preflight";
    if (write) { forget(); if (!background) S.writing++; }
    return fetch("api/" + path, { method: method, headers: { "x-gpu-token": key(), "x-gpu-actor": encodeURIComponent(store.get("actor", "")), "content-type": "application/json" }, body: body ? JSON.stringify(body) : undefined })
      .then(function (r) {
        return r.json().catch(function () { return {}; }).then(function (data) {
          if (r.status === 401) { showLogin(); var e = new Error("访问令牌不正确"); e.silent = true; throw e; }
          if (r.status === 409 && data.error === "还没有连接到平台") { start(); var c = new Error(data.error); c.silent = true; throw c; }
          if (!r.ok) throw new Error(data.error || ("请求失败 " + r.status));
          return data;
        });
      }).finally(function () { if (write) { if (!background) S.writing--; forget(); } });
  }

  /* ---------- 页面数据：切换时先显示上次读到的，再刷新 ---------- */
  function forget() { S.writes++; S.data = {}; }   // 有写入后旧数据不再可信
  function viewKey(name, arg) { return name + "/" + (arg || ""); }
  /* 同一页面的数据同时只请求一次；读的过程中有写入，结果不留 */
  function fetchView(name, arg) {
    var id = viewKey(name, arg), writes = S.writes, running = S.inflight[id];
    if (running && running.writes === writes) return running.promise;
    var promise = VIEWS[name].load().then(function (d) {
      if (writes === S.writes) S.data[id] = { data: d, at: new Date() };
      return d;
    }).finally(function () { if (S.inflight[id] && S.inflight[id].promise === promise) delete S.inflight[id]; });
    S.inflight[id] = { promise: promise, writes: writes };
    return promise;
  }
  /* 进来后趁空闲把各页面先读一遍，第一次切过去也不用等。设置页的表单只建一次，不用缓存 */
  function warm() {
    NAV.reduce(function (chain, item) {
      var name = item[0];
      return chain.then(function () {
        if (VIEWS[name].keep === false || S.data[viewKey(name)] || !S.session.connected || document.hidden) return null;
        return fetchView(name).catch(function () {});
      });
    }, Promise.resolve());
  }
  var toastBox = $("toasts");
  /* 弹层在浏览器的最上层，会挡住页面上的提示，所以提示框跟着挪进当前弹层 */
  function placeToasts() {
    var host = $("ask").open ? $("ask") : $("drawer").open ? $("drawer") : document.body;
    if (toastBox.parentNode !== host) host.append(toastBox);
  }
  /* 点一下关掉；鼠标停在上面时不消失，长的报错看得完 */
  function toast(text, bad) {
    var timer, d = h("div", { class: bad ? "bad" : "", title: "点击关闭", onclick: function () { d.remove(); },
      onmouseenter: function () { clearTimeout(timer); }, onmouseleave: later }, text);
    function later() { clearTimeout(timer); timer = setTimeout(function () { d.remove(); }, bad ? 10000 : 3500); }
    placeToasts();
    toastBox.append(d);
    later();
  }
  function fail(e) { if (!e.silent) toast(e.message, true); }
  /* 按钮在请求完成前保持忙碌状态，避免重复提交 */
  function act(button, promise, done) {
    if (button) { button.disabled = true; button.classList.add("busy"); }
    return promise.then(function (d) { if (done) done(d); return d; }).catch(fail).finally(function () {
      if (button) { button.disabled = false; button.classList.remove("busy"); }
    });
  }
  function refreshNow() { S.lastLoad = 0; S.lastSummary = 0; tick(); }
  /* 接口一次最多 size 个：分批依次提交，各批结果里的数组拼接、对象合并。中途出错时说明前面处理了多少 */
  function inBatches(list, size, send) {
    var merged = {}, done = 0;
    function next() {
      var part = list.slice(done, done + size);
      if (!part.length) return Promise.resolve(merged);
      return send(part).then(function (d) {
        Object.keys(d).forEach(function (k) {
          var v = d[k];
          merged[k] = Array.isArray(v) ? (merged[k] || []).concat(v) : v && typeof v === "object" ? Object.assign(merged[k] || {}, v) : v;
        });
        done += part.length;
        return next();
      }, function (e) {
        if (done && !e.silent) e.message = "前 " + done + " 个已提交，之后出错：" + e.message;
        throw e;
      });
    }
    return next();
  }
  /* 列表只给了一部分时说清楚，并能一次取全 */
  function moreRows(text, load) {
    return h("div", { class: "row more" }, h("span", { class: "hint grow" }, text),
      btn("加载全部", function (e) { e.currentTarget.disabled = true; e.currentTarget.classList.add("busy"); load(); }, "small"));
  }
  /* 页面上的选项改了要取的数据：丢掉旧的缓存，马上重读 */
  function reload(name, arg) { delete S.data[viewKey(name, arg)]; refreshNow(); }
  /* 操作先按预期结果改页面，接口返回后以服务端为准；失败时重新读取还原 */
  function preview(change) { if (S.frame && S.frame.patch) S.frame.patch(change); }
  function patchNodes(ids, change) {
    preview(function (d) { (d.nodes || []).forEach(function (n) { if (ids.indexOf(n.instance_id) > -1) change(n); }); });
  }

  /* ---------- 对话框、抽屉、菜单、复制 ---------- */
  /* 面板里各控件的当前值，用来判断用户有没有改过 */
  function formState(box) {
    return JSON.stringify([].map.call(box.querySelectorAll("input,select,textarea,[aria-pressed]"), function (el) {
      if (el.type === "checkbox" || el.type === "radio") return el.checked;
      return el.hasAttribute("aria-pressed") ? el.getAttribute("aria-pressed") : el.value;
    }));
  }
  function changed(box) { return formState(box) !== box.initialState; }
  /* 点遮罩关闭。按下和松开都在面板外才算，拖选文字时在外面松手不会关掉 */
  function onBackdrop(box, dismiss) {
    var pressed = false;
    function outside(e) {
      var r = box.getBoundingClientRect();
      return e.target === box && (e.clientX < r.left || e.clientX > r.right || e.clientY < r.top || e.clientY > r.bottom);
    }
    // 在遮罩上按下鼠标时，让焦点留在原来的输入框里
    box.addEventListener("mousedown", function (e) { pressed = outside(e); if (pressed) e.preventDefault(); });
    box.addEventListener("click", function (e) { if (pressed && outside(e)) dismiss(); pressed = false; });
  }
  function ask(opts) {
    return new Promise(function (resolve) {
      var box = $("ask"), ok, back, input;
      function close(v) { box.close(); resolve(v); }
      if (opts.requireText) input = h("input", { type: "text", "aria-label": "确认文字", autocomplete: "off", oninput: function () { ok.disabled = input.value.trim() !== opts.requireText; } });
      ok = btn(opts.confirm || "确定", function () { close(true); }, "primary " + (opts.danger ? "danger solid" : ""));
      back = btn(opts.back || "返回", function () { close(false); });
      if (input) ok.disabled = true;
      fill(box, h("div", { class: "d-head" }, h("h2", { id: "ask-title" }, opts.title)),
        h("div", { class: "d-body" }, opts.body, input ? h("label", { class: "field" }, h("span", {}, "输入 " + opts.requireText + " 确认"), input) : null),
        h("div", { class: "d-foot" }, back, ok));
      box.initialState = formState(box);
      box.oncancel = function () { resolve(false); };
      /* 点遮罩等于“返回”；填过文字的对话框（keepTyped）不因误点丢内容 */
      box.dismiss = function () { if (!(opts.keepTyped && changed(box))) close(false); };
      box.onkeydown = function (e) {
        if (e.key === "Enter" && !e.isComposing && !opts.danger && e.target.matches("input:not([type=checkbox])")) { e.preventDefault(); ok.click(); }
      };
      box.showModal();
      placeToasts();
      /* 危险操作默认停在“返回”上，连按回车不会误删 */
      (input || (opts.danger ? back : box.querySelector(".d-body input:not([type=checkbox])") || ok)).focus();
    });
  }
  var drawerSeq = 0;
  function drawer(title, body, foot) {
    var d = $("drawer");
    delete d.dataset.node;
    fill(d, h("div", { class: "d-head" }, h("h2", { id: "drawer-title" }, title), iconBtn("x", "关闭", function () { d.close(); })),
      h("div", { class: "d-body" }, body), foot ? h("div", { class: "d-foot" }, foot) : null);
    if (!d.open) d.showModal();
    placeToasts();
    d.initialState = formState(d);
    drawerSeq++;
    return d;
  }
  /* 点遮罩或按 Esc：没改过直接关，改过先问一句。右上角的 × 总是直接关 */
  function dismissDrawer() {
    var d = $("drawer");
    if (!changed(d)) return d.close();
    ask({ title: "放弃已填写的内容？", confirm: "放弃", back: "继续编辑", danger: true, body: h("p", {}, "关闭面板后，这次填写和修改的内容不会保留。") })
      .then(function (yes) { if (yes) d.close(); });
  }
  /* 先打开面板显示加载中，数据到了再填；期间关掉或换了内容就丢弃结果 */
  function loadDrawer(title, request, render) {
    var d = drawer(title, skeleton()), seq = drawerSeq;
    function current() { return d.open && seq === drawerSeq; }
    request.then(function (data) { if (current()) render(data); }).catch(function (e) {
      if (!current()) return;
      if (e.silent) d.close(); else drawer(title, h("div", { class: "alert error" }, icon("alert"), h("span", {}, e.message)));
    });
  }
  var openMenu = null;
  function closeMenu() { if (openMenu) { openMenu.remove(); openMenu = null; } }
  function menu(anchor, items) {
    closeMenu();
    var box = h("div", { class: "menu", role: "menu" }, items.filter(Boolean).map(function (it) {
      return h("button", { type: "button", role: "menuitem", onclick: function (e) { e.stopPropagation(); closeMenu(); it[1](); } }, it[2] ? icon(it[2]) : null, it[0]);
    }));
    var host = anchor.closest("dialog") || document.body;
    host.append(box);
    var r = anchor.getBoundingClientRect(), w = box.offsetWidth, hgt = box.offsetHeight;
    box.style.left = Math.max(8, Math.min(r.right - w, window.innerWidth - w - 8)) + "px";
    box.style.top = (r.bottom + hgt + 8 > window.innerHeight ? r.top - hgt - 4 : r.bottom + 4) + "px";
    box.anchor = anchor;
    openMenu = box;
    box.querySelector("button").focus();
  }
  /* 触发按钮自己的点击会冒泡到这里，不能因此把刚打开的菜单关掉 */
  document.addEventListener("click", function (e) { if (openMenu && !openMenu.contains(e.target) && !openMenu.anchor.contains(e.target)) closeMenu(); });
  document.addEventListener("keydown", function (e) { if (e.key === "Escape") closeMenu(); });
  window.addEventListener("scroll", closeMenu, true);

  function copy(text, what) {
    function done() { toast("已复制" + (what ? "：" + what : "")); }
    function fallback() {
      var host = $("drawer").open ? $("drawer") : document.body, a = h("textarea", { style: { position: "fixed", opacity: "0" } });
      a.value = text; host.append(a); a.select();
      var ok = false; try { ok = document.execCommand("copy"); } catch (e) { ok = false; }
      a.remove();
      if (ok) done(); else drawer("手动复制", h("textarea", { rows: 16, value: text }));
    }
    if (navigator.clipboard && window.isSecureContext) navigator.clipboard.writeText(text).then(done, fallback); else fallback();
  }
  function copyCell(text, what) {
    if (!text) return "—";
    return h("span", { class: "copyable" }, h("span", { class: "mono" }, text), iconBtn("copy", "复制" + what, function () { copy(text, text); }));
  }

  /* ---------- 节点交接信息 ---------- */
  var bastion = { host: "", user: "ec2-user" };
  function sshCmd(n) { // 这条命令会被粘到终端里执行，不合法的值不拼进去
    function safe(v, re, other) { return re.test(String(v || "")) ? v : other; }
    var host = safe(bastion.host, /^[A-Za-z0-9.\-]+$/, "");
    return "ssh " + (host ? "-J " + safe(bastion.user, /^[a-z_][a-z0-9_-]*$/, "ec2-user") + "@" + host + " " : "") +
      safe(n.ssh_user, /^[a-z_][a-z0-9_-]*$/, "ubuntu") + "@" + safe(n.private_ip, /^[0-9.]+$/, "<私网IP>");
  }
  function handoff(n) {
    return ["【GPU 节点】" + n.instance_type + " · " + n.region + "（" + n.az + "）" + (n.gpu ? " · " + n.gpu : ""),
      "实例 ID: " + n.instance_id, "私网 IP: " + n.private_ip, "用户名: " + n.ssh_user, "密钥对: " + (n.key_name || "—"),
      "登录: " + sshCmd(n), "启动时间: " + new Date(n.launched_at).toLocaleString("zh-CN", { hour12: false }) + "（已运行 " + dur(n.hours) + "）",
      n.price_hour ? "单价: " + money(n.price_hour) + "/小时" : null,
      n.reservation && n.reservation.state === "active" ? "容量预留: " + n.reservation.reservation_id + (n.reservation.end_at ? "（到 " + new Date(n.reservation.end_at).toLocaleString("zh-CN", { hour12: false }) + "）" : "") : null,
      "申请人: " + (n.owner || "—") + (n.assignee ? "    使用人: " + n.assignee : ""), n.note ? "备注: " + n.note : null,
      "使用完毕后请在控制台释放。请勿“停止”实例，停止后可能无法再次启动。"].filter(Boolean).join("\n");
  }
  /* 导出时去掉利用率曲线和预留日志 */
  function plain(n) {
    var out = Object.assign({}, n);
    if (out.probe) out.probe = Object.assign({}, out.probe, { history: undefined });
    if (out.reservation) out.reservation = Object.assign({}, out.reservation, { log: undefined });
    return out;
  }
  function csv(rows) {
    var cols = ["instance_id", "instance_type", "region", "az", "private_ip", "ssh_user", "key_name", "state", "launched_at", "hours", "price_hour", "cost", "owner", "assignee", "request_id", "note", "reservation_id"];
    function q(v) { v = v == null ? "" : String(v); if (/^[=+\-@]/.test(v)) v = "'" + v; return /[",\n]/.test(v) ? '"' + v.replace(/"/g, '""') + '"' : v; }
    return cols.join(",") + "\n" + rows.map(function (n) { return cols.map(function (c) { return q(c === "reservation_id" ? (n.reservation || {}).reservation_id : n[c]); }).join(","); }).join("\n");
  }
  function copyMenu(anchor, list) {
    var one = list.length === 1;
    menu(anchor, [
      ["交接信息（发给同事）", function () { copy(list.map(handoff).join("\n\n"), list.length + " 台的交接信息"); }, "copy"],
      ["SSH 登录命令", function () { copy(list.map(sshCmd).join("\n"), "登录命令"); }],
      ["私网 IP", function () { copy(list.map(function (n) { return n.private_ip; }).join("\n"), "私网 IP"); }],
      one ? ["密钥对名称", function () { copy(list[0].key_name, list[0].key_name); }] : null,
      ["表格（CSV）", function () { copy(csv(list), "CSV"); }],
      ["配置信息（JSON）", function () { copy(JSON.stringify(list.map(plain), null, 2), "JSON"); }]
    ]);
  }
  function release(list, button) {
    var live = list.filter(function (n) { return n.state !== "terminated" && n.state !== "shutting-down"; });
    if (!live.length) return toast("选中的节点都已经释放", true);
    var hourly = live.reduce(function (a, n) { return a + Number(n.price_hour || 0); }, 0);
    var held = live.filter(function (n) { return holding(n.reservation); });
    var drop = h("input", { type: "checkbox", checked: true });
    ask({ title: "释放 " + live.length + " 台实例", danger: true, confirm: "终止实例", requireText: String(live.length),
      body: h("div", { class: "stack" }, h("p", {}, "实例会被终止，本地盘和根盘数据删除，不能恢复。释放后每小时少花 " + money(hourly) + "。"),
        h("div", { class: "tw" }, h("table", {}, h("tbody", {}, live.map(function (n) {
          return h("tr", {}, h("td", { class: "mono" }, n.instance_id), h("td", {}, n.instance_type), h("td", {}, n.region), h("td", {}, n.assignee || n.owner || "—"));
        })))), held.length ? h("label", { class: "row" }, drop, "同时取消这几台的容量预留（" + held.length + " 个，不取消会继续按小时计费）") : null) })
      .then(function (yes) {
        if (!yes) return;
        var ids = live.map(function (n) { return n.instance_id; });
        var sent = inBatches(ids, 100, function (part) {
          return api("POST", "nodes/release", { ids: part, confirm: part.length, cancel_reservation: held.length > 0 && drop.checked });
        });
        patchNodes(ids, function (n) { n.state = "shutting-down"; });
        act(button, sent, function (d) {
          var failed = Object.keys(d.failed || {});
          toast("已释放 " + d.released.length + " 台" + (failed.length ? "；" + failed.join("、") + " 失败" : ""), failed.length > 0);
        }).finally(refreshNow);
      });
  }
  function assign(list) {
    var who = h("input", { value: list.length === 1 ? list[0].assignee || "" : "", placeholder: "同事姓名或团队", maxlength: 200 });
    var note = h("input", { value: list.length === 1 ? list[0].note || "" : "", placeholder: "用途、归还时间等", maxlength: 200 });
    ask({ title: "分配 " + list.length + " 台实例", confirm: "保存", keepTyped: true,
      body: h("div", { class: "stack" }, h("label", { class: "field" }, h("span", {}, "使用人"), who), h("label", { class: "field" }, h("span", {}, "备注"), note)) })
      .then(function (yes) {
        if (!yes) return;
        var sent = Promise.all(list.map(function (n) { return api("PATCH", "nodes/" + n.instance_id, { assignee: who.value, note: note.value }); }));
        patchNodes(list.map(function (n) { return n.instance_id; }), function (n) { n.assignee = who.value; n.note = note.value; });
        sent.then(function () { toast("已保存"); }).catch(fail).finally(refreshNow);
      });
  }

  /* ---------- 超额实例：开通台数超过需求时，要在确认时间内点“确认保留”，否则自动释放 ---------- */
  function extraPending(n) { return !!n.overflow && n.overflow.state === "pending" && n.state !== "terminated" && n.state !== "shutting-down"; }
  function countdown(deadline) { var s = Math.max(0, Math.round(deadline - Date.now() / 1000)); return Math.floor(s / 60) + ":" + ("0" + s % 60).slice(-2); }
  function extraMark(n) {
    if (extraPending(n)) return h("span", { class: "sub extra" }, chip("warn", "超额 · " + countdown(n.overflow.deadline) + " 后释放"),
      btn("确认保留", function (e) { keep([n], e.currentTarget); }, "small primary"));
    return n.overflow && n.overflow.state === "kept" ? h("span", { class: "sub" }, "超额，已由 " + (n.overflow.by || "—") + " 确认保留") : null;
  }
  function keep(list, button) {
    var ids = list.filter(extraPending).map(function (n) { return n.instance_id; });
    if (!ids.length) return toast("所选节点没有待确认的超额实例", true);
    var sent = inBatches(ids, 100, function (part) { return api("POST", "nodes/confirm", { ids: part }); });
    patchNodes(ids, function (n) { n.overflow = Object.assign({}, n.overflow, { state: "kept", by: store.get("actor", "") || "未署名" }); });
    act(button, sent, function (d) {
      toast("已确认保留 " + d.confirmed.length + " 台" + (d.skipped.length ? "；" + d.skipped.length + " 台已在释放中" : ""), d.skipped.length > 0);
    }).finally(refreshNow);
  }

  /* ---------- GPU 闲置与容量预留 ---------- */
  var RESV = { queued: ["run", "排队中"], creating: ["run", "创建中"], waiting_capacity: ["warn", "等待容量"], binding: ["run", "绑定中"], active: ["ok", "已预留"], failed: ["bad", "预留失败"], cancelled: ["", "已取消"], ended: ["", "已结束"] };
  var PROBE = { busy: ["ok", "使用中"], quiet: ["", "空闲"], idle: ["warn", "闲置"], waiting: ["", "等待探针"], no_data: ["", "无数据"], no_gpu: ["", "无 GPU"] };
  var STEPS = ["提交", "创建预留", "绑定实例", "生效"];
  var idleConf = { enabled: true, threshold: 5, minutes: 60 };
  function holding(r) { return !!r && ["queued", "creating", "waiting_capacity", "binding", "active"].indexOf(r.state) > -1; }
  function maxUtil(p) { var k = (p.util || []).filter(function (u) { return u >= 0; }); return k.length ? Math.max.apply(null, k) : null; }
  function idleFor(p) { return p.idle_since && p.sample_at ? dur((p.sample_at - p.idle_since) / 3600) : ""; }
  function probeLabel(p) {
    var u = maxUtil(p);
    if (p.state === "busy") return u == null ? "使用中" : "使用中 " + u + "%";
    if (p.state === "idle" || p.state === "quiet") return PROBE[p.state][1] + " " + idleFor(p);
    return (PROBE[p.state] || ["", p.state])[1];
  }
  function probeCell(n) {
    if (n.state !== "running") return h("span", { class: "hint" }, "—");
    var p = n.probe || { state: "waiting" }, util = p.util || [];
    return h("button", { type: "button", class: "cellbtn", title: "查看各卡利用率", onclick: function () { nodeDrawer(n); } },
      chip((PROBE[p.state] || [""])[0], probeLabel(p)),
      util.length ? h("span", { class: "gpubars " + p.state, "aria-label": util.length + " 张卡，利用率 " + util.join("、") }, util.map(function (u) { return h("i", { style: { height: Math.max(2, Math.round(Math.max(u, 0) * 0.16)) + "px" } }); })) : null);
  }
  function stepDots(step, bad) {
    return h("span", { class: "steps", "aria-label": "第 " + (step + 1) + " 步，" + STEPS[step] }, STEPS.map(function (_, i) { return h("i", { class: i < step ? "done" : i === step ? (bad ? "bad" : "now") : "" }); }));
  }
  function reservationCell(n) {
    var r = n.reservation;
    if (!r || r.state === "cancelled" || r.state === "ended") {
      if (n.state !== "running") return h("span", { class: "hint" }, r ? RESV[r.state][1] : "—");
      return [btn("创建预留", function () { reserve([n]); }, "small", "lock"), r ? h("span", { class: "sub" }, "上一个" + RESV[r.state][1]) : null];
    }
    var chipFor, note = null;
    if (r.cancel_requested) chipFor = chip("", "取消中", true);
    else if (r.state === "active") {
      chipFor = chip(r.in_use ? "ok" : "bad", r.in_use ? "已预留" : "空置计费中");
      note = (r.end_at ? "到 " + clock(r.end_at) : "不设结束时间") + (r.match === "open" ? " · 开放匹配" : "");
    } else if (r.state === "failed") {
      chipFor = chip("bad", "预留失败");
      note = r.message;
    } else {
      chipFor = chip(RESV[r.state][0], RESV[r.state][1], true);
      if (r.state === "waiting_capacity") note = "第 " + r.attempts + " 次，" + clock(r.next_at) + " 重试";
    }
    return [h("button", { type: "button", class: "cellbtn", title: "查看预留进度", onclick: function () { nodeDrawer(n); } }, chipFor,
      r.state !== "active" && !r.cancel_requested ? stepDots(r.step || 0, r.state === "failed") : null),
      note ? h("span", { class: "sub clip", title: note }, note) : null];
  }
  /* 列表里不带利用率历史和预留日志：打开详情时读一次，节点有新数据时再读 */
  var details = {};
  function nodeDetail(n) {
    var p = n.probe || {}, r = n.reservation || {};
    var mark = [p.sample_at, p.state, r.state, r.step, r.attempts, r.cancel_requested, r.message].join("|");
    var have = details[n.instance_id];
    if (have && have.mark === mark) return have;
    var entry = details[n.instance_id] = { mark: mark, history: have && have.history, log: have && have.log };
    api("GET", "nodes/" + n.instance_id).then(function (d) {
      if (details[n.instance_id] !== entry) return;
      entry.history = (d.node.probe || {}).history || [];
      entry.log = (d.node.reservation || {}).log || [];
      var box = $("drawer");
      if (box.open && box.dataset.node === n.instance_id) nodeDrawer(box.node);
    }).catch(function (e) { delete details[n.instance_id]; fail(e); });
    return entry;
  }
  function nodeDrawer(n) {
    var d = $("drawer"), same = d.open && d.dataset.node === n.instance_id, keep = same ? d.querySelector(".d-body").scrollTop : 0;
    var more = nodeDetail(n);
    var shown = JSON.stringify([n.state, n.private_ip, n.price_hour, n.assignee, n.owner, n.probe, n.reservation, n.overflow, more.history, more.log]);
    d.node = n;
    if (same && d.shown === shown) return;  // 内容没变就不重画，免得焦点和选中的文字丢掉
    var p = Object.assign({ state: "waiting" }, n.probe, { history: more.history });
    var r = n.reservation && Object.assign({}, n.reservation, { log: more.log }), running = n.state === "running";
    var gpu = h("section", { class: "panel" }, h("header", {}, h("h2", {}, "GPU 利用率"), running ? chip((PROBE[p.state] || [""])[0], probeLabel(p)) : status(NODE, n.state)), h("div", { class: "body stack" }, gpuBody(n, p)));
    var resv = h("section", { class: "panel" }, h("header", {}, h("h2", {}, "按需容量预留（ODCR）"), r ? chip(RESV[r.state][0], r.cancel_requested ? "取消中" : RESV[r.state][1]) : null,
      holding(r) && !r.cancel_requested ? btn("取消预留", function () { unreserve([n]); }, "small") : null,
      running && !holding(r) ? btn(r && r.state === "failed" ? "重试" : "创建容量预留", function () { reserve([n]); }, "small primary", "lock") : null), h("div", { class: "body stack" }, reservationBody(n, r)));
    var extra = extraPending(n) ? h("section", { class: "panel" }, h("header", {}, h("h2", {}, "超出需求"), chip("warn", clock(n.overflow.deadline) + " 前确认"),
      btn("确认保留", function (e) { keep([n], e.currentTarget); }, "small primary")), h("div", { class: "body stack" },
      h("p", {}, n.overflow.reason), h("p", { class: "hint" }, "到时不确认，平台会终止实例，数据随之删除。"))) : null;
    drawer(n.instance_type + " · " + n.az, [h("p", { class: "hint" }, h("span", { class: "mono" }, n.instance_id), " · " + n.private_ip + (n.price_hour ? " · " + money(n.price_hour) + "/小时" : "") + (n.assignee ? " · 使用人 " + n.assignee : " · 申请人 " + (n.owner || "—"))), extra, gpu, resv]);
    d.dataset.node = n.instance_id;
    d.shown = shown;
    d.querySelector(".d-body").scrollTop = keep;
  }
  function gpuBody(n, p) {
    if (n.state !== "running") return h("p", { class: "hint" }, "实例不在运行，不再检测。");
    var out = [];
    if (p.state === "waiting") out.push(h("p", { class: "hint" }, "实例启动后几分钟探针开始上报，控制器每 5 分钟读一次。点击“立即核对”可立即读取。"));
    if (p.state === "no_data") out.push(h("div", { class: "alert warn" }, icon("alert"), h("span", {}, p.sample_at ? "超过 15 分钟没有新数据（最后一条 " + clock(p.sample_at) + "）。探针可能已停止，或实例无响应。" : "没有收到探针数据。该实例启动时可能未安装探针，请经堡垒机登录后执行安装命令。")),
      btn("复制安装命令", function (e) { act(e.currentTarget, api("GET", "probe"), function (x) { copy("sudo bash <<'PROBE_INSTALL'\n" + x.script + "PROBE_INSTALL", "探针安装命令"); }); }, "small", "copy"));
    if (p.state === "no_gpu") out.push(h("p", { class: "hint" }, "该实例上无法运行 nvidia-smi（未配备 GPU 或未安装驱动）。"));
    if (p.util && p.util.length) out.push(h("div", { class: "tw" }, h("table", { class: "gpus" }, h("thead", {}, h("tr", {}, h("th", {}, "卡"), h("th", {}, "利用率"), h("th", { class: "num" }, "显存占用"))),
      h("tbody", {}, p.util.map(function (u, i) {
        return h("tr", {}, h("td", { class: "mono" }, "GPU " + i), h("td", {}, h("span", { class: "meter" }, h("i", { style: { width: Math.max(u, 0) + "%" } })), h("span", { class: "pct" }, u < 0 ? "读不到" : u + "%")), h("td", { class: "num" }, (p.mem || [])[i] != null ? p.mem[i] + "%" : "—"));
      })))));
    if (p.sample_at) out.push(h("dl", { class: "kv" }, h("dt", {}, "占用 GPU 的进程"), h("dd", {}, p.procs), h("dt", {}, "最后一次上报"), h("dd", {}, clock(p.sample_at)),
      h("dt", {}, "最近使用时间"), h("dd", {}, p.last_busy_at ? clock(p.last_busy_at) : "记录里没有"), p.idle_since ? [h("dt", {}, "闲置开始"), h("dd", {}, clock(p.idle_since) + "（" + idleFor(p) + "）")] : null));
    if (p.history && p.history.length > 1) out.push(h("div", {}, h("p", { class: "label" }, "每 5 分钟取各卡最高值；虚线是闲置阈值 " + idleConf.threshold + "%"), historyChart(p.history),
      h("div", { class: "axis" }, h("span", {}, clock(p.history[0][0])), h("span", {}, clock(p.history[p.history.length - 1][0] + 300)))));
    return out;
  }
  function historyChart(rows) {
    var w = 580, ht = 90, ns = "http://www.w3.org/2000/svg", svg = document.createElementNS(ns, "svg");
    svg.setAttribute("viewBox", "0 0 " + w + " " + ht); svg.setAttribute("class", "history"); svg.setAttribute("role", "img");
    svg.setAttribute("aria-label", "利用率曲线，最高 " + Math.max.apply(null, rows.map(function (x) { return x[1]; })) + "%");
    var first = rows[0][0], span = Math.max(3600, rows[rows.length - 1][0] - first + 300), bw = Math.max(2, w * 300 / span - 1);
    function el(name, attrs) { var e = document.createElementNS(ns, name); for (var k in attrs) e.setAttribute(k, attrs[k]); svg.append(e); }
    rows.forEach(function (x) { var hh = Math.max(1, x[1] / 100 * (ht - 6)); el("rect", { x: (x[0] - first) / span * w, y: ht - hh, width: bw, height: hh, class: x[1] > idleConf.threshold ? "busy" : "low" }); });
    var ty = ht - Math.max(1, idleConf.threshold / 100 * (ht - 6));
    el("line", { x1: 0, x2: w, y1: ty, y2: ty, class: "threshold-case" });  // 白色衬线，深色柱子上也看得见阈值线
    el("line", { x1: 0, x2: w, y1: ty, y2: ty, class: "threshold" });
    return svg;
  }
  function reservationBody(n, r) {
    if (!r) return h("p", { class: "hint" }, "为该实例创建按需容量预留（ODCR）：实例停止后再启动，容量仍有保证。预留按 On-Demand 价格计费，直到取消或到期。");
    var at = r.state === "active" ? 3 : r.step || 0;
    var facts = h("dl", { class: "kv" }, r.reservation_id ? [h("dt", {}, "预留 ID"), h("dd", {}, copyCell(r.reservation_id, "预留 ID"))] : null,
      r.match ? [h("dt", {}, "匹配方式"), h("dd", {}, r.match === "targeted" ? "定向：只给这台实例用" : "开放：同一可用区的同机型实例都可能占用")] : null,
      h("dt", {}, "有效期"), h("dd", {}, r.end_at ? "到 " + clock(r.end_at) : r.days ? r.days + " 天" : "不设结束时间"),
      h("dt", {}, "计费"), h("dd", {}, (r.price_hour ? money(r.price_hour) + "/小时" : "按需价") + "，停止实例期间照常计费"),
      h("dt", {}, "申请人"), h("dd", {}, r.requested_by || "—"));
    return [h("ol", { class: "stepline" }, STEPS.map(function (s, i) { return h("li", { class: r.state === "active" || i < at ? "done" : i === at ? (r.state === "failed" ? "bad" : r.state === "cancelled" || r.state === "ended" ? "" : "now") : "" }, s); })),
      r.state === "active" && !r.in_use ? h("div", { class: "alert error" }, icon("alert"), h("span", {}, "没有实例占用这个预留，仍在计费。如不再需要，请取消预留。")) : null,
      r.message && r.state !== "active" ? h("div", { class: "alert " + (r.state === "failed" ? "error" : "warn") }, icon("alert"), h("span", {}, r.message)) : null,
      facts, h("ul", { class: "timeline" }, (r.log || []).slice().reverse().map(function (e) { return h("li", {}, h("time", {}, clock(e.at)), h("span", {}, e.text)); }))];
  }
  function reserve(list) {
    var ok = list.filter(function (n) { return n.state === "running" && !holding(n.reservation); });
    if (!ok.length) return toast("所选实例均无法创建预留：未在运行，或已有预留", true);
    var hourly = ok.reduce(function (a, n) { return a + Number(n.price_hour || 0); }, 0);
    var tight = ok.filter(function (n) { return n.reserve_quota_ok === false; });
    var days = "0";
    var pick = select([["0", "不设结束时间（手动取消）"], ["1", "1 天后自动结束"], ["7", "7 天后自动结束"], ["30", "30 天后自动结束"]], days, function (v) { days = v; }, "有效期");
    ask({ title: "为 " + ok.length + " 台实例创建按需容量预留（ODCR）", confirm: "创建预留", body: h("div", { class: "stack" },
      h("p", {}, "实例照常运行，不重启。预留建好后按 On-Demand 价计费" + (hourly ? "（这几台合计 " + money(hourly) + "/小时）" : "") + "，实例停着也收，直到取消或到期。"),
      tight.length ? h("div", { class: "alert warn" }, icon("alert"), h("span", {}, tight.length + " 台所在区域的 vCPU 配额余量可能不够：建预留时这台还没算进预留，配额要能再放下一台。先到“配额”页申请。")) : null,
      h("label", { class: "field" }, h("span", {}, "有效期"), pick),
      h("div", { class: "tw" }, h("table", {}, h("tbody", {}, ok.map(function (n) { return h("tr", {}, h("td", { class: "mono" }, n.instance_id), h("td", {}, n.instance_type), h("td", {}, n.az), h("td", {}, n.reserve_quota_ok === false ? chip("warn", "配额紧") : null)); }))))) })
      .then(function (yes) {
        if (!yes) return;
        var ids = ok.map(function (n) { return n.instance_id; });
        var sent = inBatches(ids, 100, function (part) { return api("POST", "nodes/reserve", { ids: part, days: Number(days) }); });
        patchNodes(ids, function (n) { n.reservation = { state: "queued", step: 0, days: Number(days), price_hour: n.price_hour }; });
        sent.then(function (d) {
          var skipped = Object.keys(d.skipped || {});
          toast("已提交 " + d.queued.length + " 台，进度在“容量预留”列" + (skipped.length ? "；" + skipped.length + " 台跳过" : ""), false);
        }).catch(fail).finally(refreshNow);
      });
  }
  function unreserve(list) {
    var have = list.filter(function (n) { return holding(n.reservation); });
    if (!have.length) return;
    ask({ title: "取消 " + have.length + " 个容量预留", danger: true, confirm: "取消预留",
      body: h("p", {}, "取消后预留停止计费。实例继续运行，但停止后不保证能够再次启动。") })
      .then(function (yes) {
        if (!yes) return;
        var ids = have.map(function (n) { return n.instance_id; });
        var sent = inBatches(ids, 100, function (part) { return api("POST", "nodes/unreserve", { ids: part }); });
        patchNodes(ids, function (n) { n.reservation = Object.assign({}, n.reservation, { cancel_requested: true }); });
        sent.then(function () { toast("已提交取消"); }).catch(fail).finally(refreshNow);
      });
  }
  /* ---------- 通用组件 ---------- */
  function progress(req, type, big) {
    var need = req.need[type], held = req.held[type] || 0, fly = (req.in_flight || {})[type] || 0;
    var pct = function (v) { return (need ? Math.min(100, v / need * 100) : 0) + "%"; };
    return h("div", { class: "prog" + (big ? " big" : "") }, h("span", { class: "t" }, big ? type : short(type)),
      h("span", { class: "track", role: "progressbar", "aria-label": type + " 进度", "aria-valuenow": held, "aria-valuemin": 0, "aria-valuemax": need },
        h("span", { class: "held", style: { width: pct(held) } }), h("span", { class: "fly", style: { width: pct(fly) } })),
      h("span", { class: "n" }, held + "/" + need + (big && fly ? "，" + fly + " 启动中" : "") + (big && (req.extra || {})[type] ? "，超额 " + req.extra[type] : "")));
  }
  function timeline(events, withRequest) {
    if (!events.length) return h("div", { class: "empty" }, "尚无事件。容量不足属正常情况，仅计入请求次数。");
    return h("ul", { class: "timeline" }, events.map(function (e) {
      return h("li", {}, h("time", { datetime: e.at }, clock(e.at)), h("span", { class: e.level }, e.message,
        withRequest && e.request_id ? h("a", { href: "#/requests/" + e.request_id, class: "sub" }, e.request_id) : null));
    }));
  }
  function alerts(items) {
    if (!items.length) return null;
    return h("div", { class: "alerts" }, items.map(function (p) {
      return h("div", { class: "alert " + p.level, role: p.level === "error" ? "alert" : null }, icon("alert"), h("span", { class: "grow" }, p.text),
        p.href ? h("a", { href: p.href }, p.link) : p.request_id ? h("a", { href: "#/requests/" + p.request_id }, "查看任务") : null);
    }));
  }
  function panel(title, tools, body) {
    return h("section", { class: "panel" }, h("header", {}, h("h2", {}, title), tools), body);
  }
  function skeleton() { return h("div", { class: "panel" }, h("div", { class: "body stack" }, [80, 100, 90, 60].map(function (w) { return h("div", { class: "skeleton", style: { width: w + "%" } }); }))); }
  function searchBox(value, placeholder, onInput) {
    return h("label", { class: "search" }, icon("search"), h("span", { class: "sr-only" }, placeholder),
      h("input", { type: "search", value: value, placeholder: placeholder, oninput: function (e) { onInput(e.target.value); } }));
  }
  function segmented(options, value, onPick, label) {
    var box = h("div", { class: "seg", role: "group", "aria-label": label });
    options.forEach(function (o) {
      box.append(h("button", { type: "button", "aria-pressed": String(o[0] === value), onclick: function (e) {
        box.querySelectorAll("button").forEach(function (b) { b.setAttribute("aria-pressed", "false"); });
        e.currentTarget.setAttribute("aria-pressed", "true"); onPick(o[0]);
      } }, o[1]));
    });
    return box;
  }
  function select(options, value, onChange, label) {
    var s = h("select", { "aria-label": label, onchange: function (e) { onChange(e.target.value); } },
      options.map(function (o) { return h("option", { value: o[0] }, o[1]); }));
    s.value = value;
    return s;
  }
  function keepScroll(container, render) {
    var marks = [].map.call(container.querySelectorAll(".tw,.timeline"), function (el) { return [el.scrollLeft, el.scrollTop]; });
    render();
    [].forEach.call(container.querySelectorAll(".tw,.timeline"), function (el, i) { if (marks[i]) { el.scrollLeft = marks[i][0]; el.scrollTop = marks[i][1]; } });
  }

  /* ================================================================ 总览 */
  var overview = {
    title: "总览", poll: 5000,
    load: function () { return api("GET", "overview"); },
    mount: function (root) {
      var parts = { figures: h("dl", { class: "figures" }), alerts: h("div"), matrix: h("div"), requests: h("div"), events: h("div"), chart: h("div") };
      var only = store.get("matrixOnly", true), sort = store.get("matrixSort", "activity"), last = null, allAlerts = false;
      var tools = [segmented([["activity", "按活跃度"], ["weight", "按权重"], ["name", "按名称"]], sort, function (v) { sort = v; store.set("matrixSort", v); draw(); }, "排序"),
        h("label", { class: "row" }, h("input", { type: "checkbox", checked: only, onchange: function (e) { only = e.target.checked; store.set("matrixOnly", only); draw(); } }), "仅显示支持的区域")];
      var legend = h("div", { class: "legend", style: { padding: "8px 14px 12px" } }, [["var(--a-tint)", "容量不足，持续重试"], ["var(--ok-tint)", "已开通"], ["var(--warn-tint)", "配额或限流"], ["var(--bad-tint)", "配置错误"], ["#fff", "空闲"]].map(function (x) {
        return h("span", {}, h("i", { style: { background: x[0] } }), x[1]); }), h("span", {}, "w = 权重，绿色数字 = 运行中台数"));
      fill(root, parts.alerts, parts.figures,
        panel("区域 × 机型", h("div", { class: "toolbar" }, tools), [parts.matrix, legend]),
        h("div", { class: "split" },
          h("div", { class: "stack" }, panel("进行中的任务", h("a", { href: "#/requests" }, "全部任务"), parts.requests), panel("近 24 小时请求", h("div", { class: "legend" }, h("span", {}, h("i", { style: { background: "#b9c6f3" } }), "请求次数"), h("span", {}, h("i", { style: { background: "var(--ok)" } }), "开通数量")), parts.chart)),
          panel("最近事件", null, parts.events)));
      function draw() {
        if (!last) return;
        var d = last, k = d.kpi;
        keepScroll(root, function () {
          fill(parts.figures, figure("运行节点", k.nodes, k.vcpus + " vCPU"), figure("当前费用", money(k.hourly), "/小时"), figure("近 24 小时费用", money(k.spend_24h, 0)),
            k.idle != null && k.nodes ? figure("GPU 闲置", k.idle, k.idle ? money(k.idle_hourly) + "/小时" : "台") : null,
            k.reserved ? figure("容量预留", k.reserved, k.reserved_unused ? k.reserved_unused + " 个空置" : "个") : null,
            figure("进行中任务", k.active, k.waiting ? "尚缺 " + k.waiting + " 台" : ""), figure("区域循环", k.loops, "个活动"), figure("近 24 小时请求", k.attempts_24h.toLocaleString(), "开通 " + k.launched_24h + " 台" + (k.throttled_24h ? "，限流 " + k.throttled_24h + " 次" : "")));
          fill(parts.alerts, alerts(allAlerts ? d.problems : d.problems.slice(0, 20)), d.problems.length > 20 ? h("div", { class: "row end" },
            btn(allAlerts ? "收起提醒" : "展开全部 " + d.problems.length + " 条提醒", function () { allAlerts = !allAlerts; draw(); }, "ghost small")) : null);
          drawMatrix(d);
          fill(parts.requests, d.requests.length ? h("div", { class: "tw" }, h("table", {}, h("tbody", {}, d.requests.map(function (r) {
            return h("tr", { class: "click", onclick: function (e) { rowGo(e, "requests/" + r.request_id); } }, h("td", {}, pri(r.priority)),
              h("td", {}, h("a", { href: "#/requests/" + r.request_id, class: "mono" }, r.request_id), h("span", { class: "sub" }, r.owner + (r.title ? " · " + r.title : ""))),
              h("td", { class: "grow" }, Object.keys(r.need).map(function (t) { return progress(r, t); })), h("td", { class: "num" }, ago(r.created_at)));
          })))) : h("div", { class: "empty" }, "现在没有进行中的任务。", btn("新建任务", newRequest, "primary", "plus")),
            k.active > d.requests.length ? h("p", { class: "hint more" }, "这里列出前 " + d.requests.length + " 个，另有 " + (k.active - d.requests.length) + " 个在",
              h("a", { href: "#/requests" }, "任务页"), "。") : null);
          fill(parts.events, timeline(d.events, true));
          fill(parts.chart, chart(d.series, parts.chart.clientWidth));
        });
      }
      function drawMatrix(d) {
        var rows = d.matrix.filter(function (r) { return !only || d.types.some(function (t) { return r.types[t].offered; }); });
        var score = function (r) { return (r.live.running ? 100 : 0) + d.types.reduce(function (a, t) { return a + r.types[t].nodes * 10; }, 0) + Math.max.apply(null, [0].concat(d.types.map(function (t) { return Number(r.types[t].weight); }))); };
        rows.sort(function (a, b) {
          if (sort === "name") return a.region < b.region ? -1 : 1;
          if (sort === "weight") return Math.max.apply(null, d.types.map(function (t) { return Number(b.types[t].weight); })) - Math.max.apply(null, d.types.map(function (t) { return Number(a.types[t].weight); }));
          return score(b) - score(a);
        });
        if (!d.types.length) return fill(parts.matrix, h("div", { class: "empty" }, "机型目录是空的。", h("a", { href: "#/catalog" }, "去添加机型")));
        fill(parts.matrix, h("div", { class: "tw", style: { maxHeight: "460px" } }, h("table", { class: "matrix" },
          h("thead", {}, h("tr", {}, h("th", {}, "区域"), d.types.map(function (t) { return h("th", {}, t); }))),
          h("tbody", {}, rows.map(function (r) {
            return h("tr", { class: r.enabled ? "" : "off" }, h("td", {}, h("span", { class: "mono" }, r.region), " ",
              !r.enabled ? chip("", "已停用") : !r.deployed ? chip("", "未部署") : r.live.running ? status(LIVE, r.live.state, true) : null),
              d.types.map(function (t) { return h("td", {}, cell(r, t)); }));
          })))));
      }
      function cell(r, t) {
        var c = r.types[t];
        if (!c.offered) return h("span", { class: "cell none" }, h("span", { class: "s" }, "无此机型"));
        var state = r.live.running && (c.wanted || c.state === "launched") ? c.state : "";  // 没有任务要这个机型时不显示上一轮的结果
        var label = CELL[state] || (r.live.running && c.wanted ? "申请中" : "空闲");
        return h("button", { type: "button", class: "cell " + state + (!state && c.nodes ? " has" : ""), title: (c.code ? (CODE[c.code] || c.code) + "，" + ago(c.at) + "。" : "") + (c.price ? money(c.price) + "/小时，" : "") + c.offered + " 个可用区", onclick: function () { regionDrawer(r.region); } },
          h("span", { class: "s" }, label), c.nodes ? h("span", { class: "nodes" }, c.nodes) : null, h("span", { class: "w" }, "w " + Number(c.weight).toFixed(2)));
      }
      return { update: function (d) { last = d; draw(); } };
    }
  };
  function figure(label, value, extra) { return h("div", {}, h("dt", {}, label), h("dd", {}, value, extra ? h("small", {}, extra) : null)); }
  function chart(series, width) {
    /* 按容器实际宽度画，缩放会让手机上的字小到看不清 */
    var NS = "http://www.w3.org/2000/svg", W = Math.max(300, (width || 740) - 28), H = 170, L = 40, B = 22, T = 14;
    var attempts = series.map(function (s) { return Object.keys(s.types).reduce(function (a, t) { return a + (s.types[t].attempts || 0); }, 0); });
    var got = series.map(function (s) { return Object.keys(s.types).reduce(function (a, t) { return a + (s.types[t].launched || 0); }, 0); });
    var max = Math.max(10, Math.max.apply(null, attempts.concat(got)));
    var svg = document.createElementNS(NS, "svg");
    svg.setAttribute("viewBox", "0 0 " + W + " " + H); svg.setAttribute("class", "chart"); svg.setAttribute("role", "img");
    svg.setAttribute("aria-label", "近 24 小时共请求 " + attempts.reduce(function (a, b) { return a + b; }, 0) + " 次，开通 " + got.reduce(function (a, b) { return a + b; }, 0) + " 台");
    function el(tag, attrs, text) { var e = document.createElementNS(NS, tag); for (var k in attrs) e.setAttribute(k, attrs[k]); if (text != null) e.textContent = text; svg.append(e); return e; }
    [0, 0.5, 1].forEach(function (f) { var y = T + (H - B - T) * (1 - f); el("line", { x1: L, x2: W, y1: y, y2: y, class: "grid" }); el("text", { x: L - 6, y: y + 4, "text-anchor": "end" }, Math.round(max * f)); });
    var step = (W - L) / series.length;
    series.forEach(function (s, i) {
      var x = L + i * step + 2, base = H - B, ha = attempts[i] / max * (H - B - T), hg = got[i] ? Math.max(3, got[i] / max * (H - B - T)) : 0;
      var a = el("rect", { x: x, y: base - ha, width: step - 5, height: ha, class: "att", rx: 1.5 });
      var t = document.createElementNS(NS, "title"); t.textContent = clock(s.hour + ":00:00Z") + " 请求 " + attempts[i] + " 次，开通 " + got[i] + " 台"; a.append(t);
      if (hg) { el("rect", { x: x + (step - 5) / 4, y: base - hg, width: (step - 5) / 2, height: hg, class: "got", rx: 1 }); el("text", { x: x + (step - 5) / 2, y: base - Math.max(hg, ha) - 3, "text-anchor": "middle" }, got[i]); }
      if (i % (W < 500 ? 6 : 4) === 3) el("text", { x: x + (step - 5) / 2, y: H - 6, "text-anchor": "middle" }, new Date(s.hour + ":00:00Z").getHours() + " 时");
    });
    return h("div", { style: { padding: "10px 14px" } }, svg);
  }
  function regionDrawer(name) {
    loadDrawer(name, Promise.all([api("GET", "catalog"), api("GET", "overview")]), function (res) {
      var cat = res[0], row = res[1].matrix.filter(function (r) { return r.region === name; })[0];
      var config = cat.regions.filter(function (r) { return r.region === name; })[0];
      if (!row || !config) return $("drawer").close();
      var enabled = h("input", { type: "checkbox", checked: config.enabled }), inputs = {};
      var types = res[1].types;
      var body = [h("dl", { class: "kv" }, h("dt", {}, "区域循环"), h("dd", {}, row.live.running ? status(LIVE, row.live.state, true) : "空闲（有任务时自动启动）"),
        h("dt", {}, "VPC"), h("dd", { class: "mono" }, config.vpc_id || "—"), h("dt", {}, "启动模板"), h("dd", {}, config.template.id ? config.template.name + "，版本 " + config.template.version : "未配置"),
        h("dt", {}, "密钥对"), h("dd", {}, config.key_name || "—"), h("dt", {}, "子网可用区"), h("dd", { class: "mono" }, config.subnets.map(function (s) { return s.az_id; }).join(" ") || "—")),
        h("label", { class: "row" }, enabled, "在该区域申请"),
        h("div", { class: "tw" }, h("table", {}, h("thead", {}, h("tr", {}, ["机型", "可用区", "单价", "最近结果", "权重"].map(function (c) { return h("th", {}, c); }))),
          h("tbody", {}, types.map(function (t) {
            var c = row.types[t];
            inputs[t] = c.offered ? h("input", { type: "number", class: "weight", min: 0, max: 1, step: 0.01, value: Number(c.weight), "aria-label": t + " 权重" }) : null;
            var last = (row.live.types || {})[t];
            return h("tr", {}, h("td", {}, t), h("td", {}, c.offered || "—"), h("td", {}, money(c.price)), h("td", {}, last ? (CODE[last.code] || last.code) + "，" + ago(last.at) : "—"), h("td", {}, inputs[t] || "—"));
          })))),
        h("div", { class: "row" }, h("a", { href: "#/templates", onclick: function () { $("drawer").close(); } }, "编辑启动模板"), h("a", { href: "#/quotas", onclick: function () { $("drawer").close(); } }, "查看配额"))];
      var save = btn("保存", function (e) {
        var weights = {};
        for (var t in inputs) if (inputs[t]) { var v = Number(inputs[t].value); if (inputs[t].value === "" || !(v >= 0 && v <= 1)) return toast("权重必须在 0 到 1 之间", true); weights[t] = v; }
        act(e.currentTarget, api("PATCH", "regions/" + name, { enabled: enabled.checked, weights: weights }), function () { toast(name + " 已保存"); $("drawer").close(); refreshNow(); });
      }, "primary");
      drawer(name, body, [save]);
    });
  }

  /* ================================================================ 任务列表 */
  var requestsView = {
    title: "任务", poll: 5000,
    load: function () { return api("GET", "requests" + (S.cache.requests && S.cache.requests.all ? "?all=1" : "")); },
    mount: function (root) {
      var ui = S.cache.requests || (S.cache.requests = { status: "open", q: "", sort: "created" });
      var table = h("div"), count = h("span", { class: "hint" }), last = null;
      fill(root, h("div", { class: "toolbar" },
        segmented([["open", "进行中和暂停"], ["all", "全部"], ["satisfied", "已满足"], ["cancelled", "已取消"], ["expired", "已过期"]], ui.status, function (v) { ui.status = v; draw(); }, "状态筛选"),
        searchBox(ui.q, "搜任务号、申请人、标题", function (v) { ui.q = v; draw(); }),
        select([["created", "最新提交在前"], ["priority", "优先级高在前"], ["left", "缺口多在前"]], ui.sort, function (v) { ui.sort = v; draw(); }, "排序"), count),
        h("section", { class: "panel" }, table));
      function left(r) { return Object.keys(r.need).reduce(function (a, t) { return a + r.need[t] - (r.held[t] || 0); }, 0); }
      function draw() {
        if (!last) return;
        var q = ui.q.trim().toLowerCase();
        var list = last.requests.filter(function (r) {
          if (ui.status === "open" && r.status !== "running" && r.status !== "paused") return false;
          if (ui.status !== "open" && ui.status !== "all" && r.status !== ui.status) return false;
          return !q || [r.request_id, r.owner, r.title || ""].join(" ").toLowerCase().indexOf(q) > -1;
        });
        list.sort(function (a, b) {
          if (ui.sort === "priority") return (a.priority || 2) - (b.priority || 2) || (a.created_at < b.created_at ? -1 : 1);
          if (ui.sort === "left") return left(b) - left(a);
          return a.created_at < b.created_at ? 1 : -1;
        });
        count.textContent = list.length + " 个任务";
        keepScroll(root, function () {
          fill(table, list.length ? h("div", { class: "tw" }, h("table", {}, h("thead", {}, h("tr", {}, ["优先级", "任务", "申请人", "进度", "区域", "排队", "状态", "提交", ""].map(function (c) { return h("th", {}, c); }))),
            h("tbody", {}, list.map(row)))) : h("div", { class: "empty" }, last.requests.length ? "没有符合条件的任务。" : "尚无任务。提交后各区域自动开始申请。", btn("新建任务", newRequest, "primary", "plus")),
            /* 进行中和暂停的总是全的，只有看历史时才需要说明 */
            last.truncated && ui.status !== "open" ? moreRows("已结束的任务只列出最近 " + last.truncated + " 个，搜索和筛选也只在这些里找。", function () { ui.all = true; reload("requests"); }) : null);
        });
      }
      function row(r) {
        var ahead = Object.keys(r.ahead || {}).map(function (t) { return r.ahead[t] ? short(t) + " 前 " + r.ahead[t] + " 个" : ""; }).filter(Boolean);
        return h("tr", { class: "click", onclick: function (e) { rowGo(e, "requests/" + r.request_id); } },
          h("td", {}, pri(r.priority)),
          h("td", {}, h("a", { href: "#/requests/" + r.request_id, class: "mono" }, r.request_id), r.title ? h("span", { class: "sub" }, r.title) : null),
          h("td", {}, r.owner), h("td", {}, Object.keys(r.need).map(function (t) { return progress(r, t); })),
          h("td", {}, r.regions[0] === "*" ? "全部" : r.regions.length + " 个"), h("td", {}, r.status === "running" ? (ahead.join("，") || "队列首位") : "—"),
          h("td", {}, status(REQ, r.status, r.status === "running")), h("td", {}, ago(r.created_at)),
          h("td", {}, r.status === "running" ? iconBtn("pause", "暂停", function (e) { stateAction(r.request_id, "pause", e.currentTarget); }) : null,
            r.status === "paused" ? iconBtn("play", "继续", function (e) { stateAction(r.request_id, "resume", e.currentTarget); }) : null,
            r.status === "running" || r.status === "paused" ? iconBtn("x", "取消任务", function () { cancelRequest(r.request_id); }) : null));
      }
      return { update: function (d) { last = d; draw(); }, patch: function (change) { if (last) { change(last); draw(); } } };
    }
  };
  function stateAction(id, action, button) {
    var sent = api("POST", "requests/" + id + "/" + action), next = { pause: "paused", resume: "running", cancel: "cancelled" }[action];
    preview(function (d) { [d.request].concat(d.requests || []).forEach(function (r) { if (r && r.request_id === id) r.status = next; }); });
    act(button, sent, function () { toast({ pause: "已暂停", resume: "已继续", cancel: "已取消" }[action]); }).finally(refreshNow);
  }
  function cancelRequest(id) {
    ask({ title: "取消任务", danger: true, confirm: "取消任务", body: h("p", {}, "停止为任务 " + id + " 申请实例。已开通的实例保留，可在“节点”页释放；启动中的实例仍会记录。") })
      .then(function (yes) { if (yes) stateAction(id, "cancel"); });
  }

  /* ================================================================ 任务详情 */
  var requestView = {
    title: "任务详情", poll: 4000,
    load: function () { return api("GET", "requests/" + encodeURIComponent(S.arg) + (S.cache.allEvents === S.arg ? "?all=1" : "")); },
    mount: function (root) {
      var parts = { head: h("div"), bars: h("div"), board: h("div"), nodes: h("div"), events: h("div") }, only = "all", last = null;
      var filter = segmented([["all", "全部区域"], ["active", "活跃"], ["problem", "有问题"]], only, function (v) { only = v; draw(); }, "区域筛选");
      fill(root, parts.head, panel("进度", null, parts.bars), panel("各区域", filter, parts.board),
        h("div", { class: "split" }, panel("已开通实例", null, parts.nodes), panel("事件", null, parts.events)));
      function draw() {
        if (!last) return;
        var d = last, r = d.request, open = r.status === "running" || r.status === "paused";
        $("title").textContent = r.title || r.request_id;
        keepScroll(root, function () {
          fill(parts.head, h("div", { class: "toolbar" }, btn("任务列表", function () { go("requests"); }, "ghost small", "back"), pri(r.priority), h("b", { class: "mono" }, r.request_id), status(REQ, r.status, r.status === "running"),
            h("span", { class: "grow hint" }, r.owner + " · " + ago(r.created_at) + "提交 · " + (r.regions[0] === "*" ? "全部区域" : r.regions.length + " 个区域") + (r.max_price ? " · 单价≤" + money(r.max_price) : "") + (r.expires_at ? " · " + clock(r.expires_at) + " 过期" : "") + " · 间隔 " + (r.interval_seconds || "默认") + (r.interval_seconds ? " 秒" : "")),
            r.status === "running" ? btn("暂停", function (e) { stateAction(r.request_id, "pause", e.currentTarget); }, "", "pause") : null,
            r.status === "paused" ? btn("继续", function (e) { stateAction(r.request_id, "resume", e.currentTarget); }, "primary", "play") : null,
            r.status === "running" ? btn("立即调度", function (e) { act(e.currentTarget, api("POST", "dispatch"), function () { toast("已通知控制器"); }); }, "", "refresh") : null,
            r.status !== "cancelled" && r.status !== "expired" ? btn("修改", function () { editRequest(r); }) : null,
            open ? btn("取消任务", function () { cancelRequest(r.request_id); }, "danger") : null));
          fill(parts.bars, h("div", { class: "body stack" }, Object.keys(r.need).map(function (t) {
            var left = r.need[t] - (r.held[t] || 0);
            var extra = (r.extra || {})[t];
            var waiting = d.nodes.filter(function (n) { return n.instance_type === t && extraPending(n); }).length;
            return h("div", {}, progress(r, t, true), h("span", { class: "sub" }, left <= 0 ? "已全部开通" + (extra ? "，超出 " + extra + " 台" + (waiting ? "，其中 " + waiting + " 台需在节点上确认保留" : "（已确认保留）") : "") : "尚缺 " + left + " 台" + (r.ahead[t] ? "；排在 " + r.ahead[t] + " 个任务后面" : r.status === "running" ? "；队列首位" : "")));
          })));
          board(d);
          fill(parts.nodes, d.nodes.length ? nodeTable(d.nodes) : h("div", { class: "empty" }, "尚未开通实例。开通后这里显示 IP、登录命令和费用。"));
          fill(parts.events, timeline(d.events), d.truncated ? moreRows("只列出最近 " + d.truncated + " 条事件。", function () { S.cache.allEvents = r.request_id; reload("request", r.request_id); }) : null);
        });
      }
      function board(d) {
        var rows = d.regions.filter(function (x) {
          if (only === "active") return x.live.running || x.attempts;
          if (only === "problem") return !x.ok || x.live.state === "quota" || x.live.state === "error" || x.live.state === "throttled" || x.live.state === "start_error";
          return true;
        });
        rows.sort(function (a, b) { return (b.live.running - a.live.running) || (b.attempts - a.attempts) || (a.region < b.region ? -1 : 1); });
        var types = Object.keys(d.request.need);
        fill(parts.board, rows.length ? h("div", { class: "tw", style: { maxHeight: "420px" } }, h("table", {},
          h("thead", {}, h("tr", {}, ["区域", "状态"].concat(types.map(function (t) { return short(t); }), ["本任务请求", "最近结果", "更新"]).map(function (c, i) { return h("th", { class: i === 2 + types.length ? "num" : "" }, c); }))),
          h("tbody", {}, rows.map(function (x) {
            var waitText = x.live.next_tick_at && x.live.running ? "下一轮 " + Math.max(0, Math.round(x.live.next_tick_at - Date.now() / 1000)) + " 秒后" : "";
            return h("tr", { class: x.ok ? "" : "off" }, h("td", { class: "mono" }, x.region),
              h("td", {}, !x.ok ? chip("", x.issues[0] || types.map(function (t) { return x.types[t].why; }).filter(Boolean)[0] || "不可用") : x.live.running ? status(LIVE, x.live.state, d.request.status === "running") : chip("", "空闲"), h("span", { class: "sub" }, waitText)),
              types.map(function (t) {
                var c = x.types[t];
                return h("td", {}, !c.offered ? "—" : c.ok ? money(c.price) : h("span", { class: "hint" }, c.why), c.quota_fits != null && c.offered ? h("span", { class: "sub" }, "配额可开通 " + c.quota_fits) : null);
              }),
              h("td", { class: "num" }, x.attempts), h("td", { class: "wrap", title: x.last_message }, x.last_code ? CODE[x.last_code] || x.last_code : "—"), h("td", {}, x.last_at ? ago(x.last_at) : "—"));
          })))) : h("div", { class: "empty" }, "没有符合条件的区域。"));
      }
      return { update: function (d) { last = d; draw(); }, patch: function (change) { if (last) { change(last); draw(); } } };
    }
  };
  function nodeTable(nodes) {
    return h("div", { class: "tw" }, h("table", {}, h("thead", {}, h("tr", {}, ["实例", "私网 IP", "运行", "费用", ""].map(function (c) { return h("th", {}, c); }))),
      h("tbody", {}, nodes.map(function (n) {
        return h("tr", {}, h("td", {}, h("span", { class: "mono" }, n.instance_id), h("span", { class: "sub" }, n.instance_type + " · " + n.az + " · " + (NODE[n.state] || ["", n.state])[1]), extraMark(n)),
          h("td", {}, copyCell(n.private_ip, "私网 IP")), h("td", {}, dur(n.hours)), h("td", {}, money(n.cost)),
          h("td", {}, iconBtn("copy", "复制", function (e) { copyMenu(e.currentTarget, [n]); }),
            n.state === "running" || n.state === "pending" || n.state === "stopped" ? iconBtn("power", "释放", function () { release([n]); }) : null));
      }))));
  }
  function editRequest(r) {
    loadDrawer("修改任务", api("GET", "catalog"), function (cat) {
      var enabled = cat.types.filter(function (t) { return t.enabled; }).map(function (t) { return t.type; });
      var types = Object.keys(r.need).concat(enabled.filter(function (t) { return !(t in r.need); })), inputs = {};
      var prio = select([["1", "高"], ["2", "中"], ["3", "低"]], String(r.priority || 2), function () {}, "优先级");
      var price = h("input", { type: "number", min: 0, step: 0.01, value: r.max_price || "", placeholder: "不限" });
      var interval = h("input", { type: "number", min: 1, max: 600, value: r.interval_seconds || "", placeholder: "默认" });
      var expire = h("input", { type: "number", min: 0, max: 720, value: "", placeholder: r.expires_at ? "保持 " + clock(r.expires_at) : "不过期" });
      var title = h("input", { value: r.title || "", maxlength: 80 });
      var scope = regionPicker(cat, r.regions);
      var save = btn("保存", function (e) {
        var body = { priority: Number(prio.value), max_price: price.value || null, interval_seconds: interval.value || null, title: title.value, regions: scope.value() };
        if (expire.value !== "") body.expire_hours = Number(expire.value);
        var need = {}, changed = false;
        types.forEach(function (t) { var v = Number(inputs[t].value || 0); if (v !== (r.need[t] || 0)) { need[t] = v; changed = true; } });
        if (changed) body.need = need;
        if (!scope.value().length) return toast("请至少选一个区域", true);
        act(e.currentTarget, api("PATCH", "requests/" + r.request_id, body), function (d) { toast(d.reopened ? "已追加，继续申请" : "已保存"); $("drawer").close(); refreshNow(); });
      }, "primary");
      drawer("修改任务", [h("div", { class: "form-grid" }, types.map(function (t) {
        inputs[t] = h("input", { type: "number", min: 0, max: 64, value: r.need[t] || "", placeholder: "0" });
        var held = r.need[t] ? r.need[t] - (r.remaining[t] || 0) : 0;
        return h("label", { class: "field" }, h("span", {}, t + " 台数"), inputs[t], held ? h("small", {}, "已开通和启动中 " + held + " 台，不能低于此数") : null);
      })), h("div", { class: "form-grid" }, h("label", { class: "field" }, h("span", {}, "优先级"), prio), h("label", { class: "field" }, h("span", {}, "单价上限（美元/小时）"), price),
        h("label", { class: "field" }, h("span", {}, "轮询间隔（秒）"), interval), h("label", { class: "field" }, h("span", {}, "从现在起有效（小时，0 为不过期）"), expire),
        h("label", { class: "field wide" }, h("span", {}, "标题"), title)), scope.el], [save]);
    });
  }
  function regionPicker(cat, current, onChange) {
    var all = !current || current[0] === "*", boxes = [];
    var deployed = cat.regions.filter(function (r) { return r.deployed; });
    var list = h("div", { class: "picker", hidden: all }, deployed.map(function (r) {
      var box = h("input", { type: "checkbox", value: r.region, checked: all || current.indexOf(r.region) > -1, onchange: onChange || null });
      boxes.push(box);
      return h("label", {}, box, h("span", { class: "mono" }, r.region), h("small", {}, r.enabled ? "" : "停用"));
    }));
    var mode = segmented([["all", "全部区域"], ["pick", "指定区域"]], all ? "all" : "pick", function (v) { all = v === "all"; list.hidden = all; if (onChange) onChange(); }, "区域范围");
    return { el: h("div", { class: "field" }, h("span", {}, "区域"), mode, list),
      value: function () { return all ? ["*"] : boxes.filter(function (b) { return b.checked; }).map(function (b) { return b.value; }); } };
  }

  /* ================================================================ 新建任务 */
  function recentCatalog() {   // 这里只用到机型清单，一分钟内读过就直接用
    var kept = S.data[viewKey("catalog")];
    return kept && Date.now() - kept.at < 60000 ? Promise.resolve(kept.data) : fetchView("catalog");
  }
  function newRequest() {
    loadDrawer("新建任务", recentCatalog(), function (cat) {
      var types = cat.types.filter(function (t) { return t.enabled; });
      if (!types.length) return drawer("新建任务", h("div", { class: "empty" }, "机型目录是空的。先添加机型。", h("a", { href: "#/catalog", onclick: function () { $("drawer").close(); } }, "去添加")));
      var last = store.get("form", {});
      var owner = h("input", { value: last.owner || store.get("actor", ""), maxlength: 64, required: true });
      var title = h("input", { maxlength: 80, placeholder: "例如：评测集群扩容" });
      var counts = {}, check = h("div", { class: "stack" }), timer = null, seq = 0;
      var price = h("input", { type: "number", min: 0, step: 0.01, placeholder: "不限", oninput: queue });
      var prio = "2", expire = h("input", { type: "number", min: 0, max: 720, value: last.expire || 0 });
      var interval = h("input", { type: "number", min: 1, max: 600, placeholder: "默认" });
      var tags = h("textarea", { rows: 2, placeholder: "team=ai\nproject=demo" });
      var scope = regionPicker(cat, null, queue);
      function items() { var out = {}; for (var t in counts) { var v = Number(counts[t].value || 0); if (v > 0) out[t] = v; } return out; }
      function queue() { clearTimeout(timer); timer = setTimeout(preflight, 350); }
      function preflight() {
        var want = items(), mine = ++seq;
        if (!Object.keys(want).length) return fill(check, h("p", { class: "hint" }, "填写数量后，这里显示可申请的区域、单价和配额。"));
        if (!scope.value().length) return fill(check, h("p", { class: "hint" }, "请至少选一个区域。"));
        api("POST", "preflight", { items: want, regions: scope.value(), max_price: price.value || null }).then(function (d) {
          if (mine !== seq) return;
          var blocked = d.regions.filter(function (r) { return !r.ok; });
          fill(check, d.uncovered.length ? h("div", { class: "alert error" }, icon("alert"), h("span", {}, "没有区域可申请 " + d.uncovered.join("、") + "。请检查单价上限、区域和配额。"))
            : h("div", { class: "alert info" }, icon("check"), h("span", {}, "将在 " + d.usable + " 个区域并行申请。", Object.keys(d.price).map(function (t) {
              return h("span", { class: "sub" }, t + " " + money(d.price[t][0]) + (d.price[t][1] !== d.price[t][0] ? " 到 " + money(d.price[t][1]) : "") + "/小时，" + want[t] + " 台约 " + money(d.price[t][0] * want[t], 0) + " 起/小时");
            }))),
            blocked.length ? h("details", {}, h("summary", {}, blocked.length + " 个区域当前不可用"), h("div", { class: "tw", style: { maxHeight: "200px" } }, h("table", {}, h("tbody", {}, blocked.map(function (r) {
              return h("tr", {}, h("td", { class: "mono" }, r.region), h("td", { class: "wrap" }, r.issues.concat(Object.keys(r.types).map(function (t) { return r.types[t].why ? short(t) + " " + r.types[t].why : ""; }).filter(Boolean)).join("，")));
            }))))) : null);
        }).catch(function (e) { fill(check, h("div", { class: "alert error" }, e.message)); });
      }
      var submit = btn("提交任务", function (e) {
        var want = items();
        if (!owner.value.trim()) { owner.focus(); return toast("请填写申请人", true); }
        if (!Object.keys(want).length) { counts[types[0].type].focus(); return toast("至少填一个机型的台数", true); }
        var tagObj = {}, bad = tags.value.split("\n").filter(function (l) { return l.trim(); }).some(function (l) {
          var i = l.indexOf("="); if (i < 1) return true; tagObj[l.slice(0, i).trim()] = l.slice(i + 1).trim(); return false; });
        if (bad) return toast("标签每行一个，格式是 键=值", true);
        store.set("form", { owner: owner.value, expire: Number(expire.value || 0) });
        if (!store.get("actor", "")) store.set("actor", owner.value.trim());
        act(e.currentTarget, api("POST", "requests", { owner: owner.value, title: title.value, items: want, regions: scope.value(), priority: Number(prio), max_price: price.value || null, expire_hours: Number(expire.value || 0), interval_seconds: interval.value || null, tags: tagObj }), function (d) {
          toast("已提交，" + d.regions + " 个区域开始申请"); $("drawer").close(); go("requests/" + d.request_id); refreshNow();
        });
      }, "primary");
      drawer("新建任务", [h("div", { class: "form-grid" }, h("label", { class: "field" }, h("span", {}, "申请人"), owner), h("label", { class: "field" }, h("span", {}, "标题（可不填）"), title)),
        h("div", { class: "field" }, h("span", {}, "机型和台数"), h("div", { class: "tw" }, h("table", {}, h("tbody", {}, types.map(function (t) {
          counts[t.type] = h("input", { type: "number", class: "weight", min: 0, max: 64, placeholder: "0", "aria-label": t.type + " 台数", oninput: queue });
          return h("tr", {}, h("td", { class: "wrap" }, h("b", {}, t.type), h("span", { class: "sub" }, (t.gpu_count ? t.gpu_count + "×" + t.gpu_name + " · " : "") + t.vcpus + " vCPU · " + t.region_count + " 个区域" + (t.price_min ? " · " + money(t.price_min) + " 起" : ""))), h("td", { class: "num" }, counts[t.type]));
        }))))), scope.el,
        h("div", { class: "form-grid" }, h("div", { class: "field" }, h("span", {}, "优先级"), segmented([["1", "高"], ["2", "中"], ["3", "低"]], "2", function (v) { prio = v; }, "优先级")),
          h("label", { class: "field" }, h("span", {}, "单价上限（美元/小时）"), price), h("label", { class: "field" }, h("span", {}, "有效期（小时，0 为不过期）"), expire), h("label", { class: "field" }, h("span", {}, "轮询间隔（秒）"), interval),
          h("label", { class: "field wide" }, h("span", {}, "附加标签（每行一个 键=值）"), tags)), check], [h("span", { class: "hint grow" }, "关闭页面后，任务仍在云端执行。"), submit]);
      if (matchMedia("(pointer:fine)").matches) (owner.value ? counts[types[0].type] : owner).focus();  // 触屏上不自动弹键盘
      preflight();
    });
  }

  /* ================================================================ 节点 */
  function showsGone(state) { return state === "terminated" || state === "all"; }
  var nodesView = {
    title: "节点", poll: 5000,
    load: function () { var ui = S.cache.nodes; return api("GET", "nodes" + (ui && showsGone(ui.state) ? "?gone=1" + (ui.all ? "&all=1" : "") : "")); },
    mount: function (root) {
      var ui = S.cache.nodes || (S.cache.nodes = { state: "live", q: "", region: "", type: "", owner: "", sort: "launched_at", dir: -1, sel: {} });
      if (S.arg === "idle" || S.arg === "reserved" || S.arg === "extra") ui.state = S.arg;
      var summary = h("dl", { class: "figures" }), table = h("div"), bulk = h("div", { class: "toolbar" }), filters = h("div", { class: "toolbar" }), last = null, filled = "";
      fill(root, filters, summary, h("section", { class: "panel" }, h("header", {}, bulk), table));
      function frame(d) {
        var uniq = function (k) { return Object.keys(d.nodes.reduce(function (a, n) { if (n[k]) a[n[k]] = 1; return a; }, {})).sort(); };
        fill(filters, segmented([["live", "未终止"], ["running", "运行中"], ["idle", "闲置"], ["reserved", "有预留"], ["extra", "超额"], ["terminated", "已终止"], ["all", "全部"]], ui.state, function (v) {
          ui.state = v; draw();
          if (showsGone(v) && last && !last.gone) { delete S.data[viewKey("nodes")]; refreshNow(); }
        }, "状态"),
          searchBox(ui.q, "搜实例、IP、使用人、备注", function (v) { ui.q = v; draw(); }),
          select([["", "全部区域"]].concat(uniq("region").map(function (x) { return [x, x]; })), ui.region, function (v) { ui.region = v; draw(); }, "区域"),
          select([["", "全部机型"]].concat(uniq("instance_type").map(function (x) { return [x, x]; })), ui.type, function (v) { ui.type = v; draw(); }, "机型"),
          select([["", "全部申请人"]].concat(uniq("owner").map(function (x) { return [x, x]; })), ui.owner, function (v) { ui.owner = v; draw(); }, "申请人"),
          h("span", { class: "grow" }), btn("立即核对", function (e) { act(e.currentTarget, api("POST", "nodes/refresh"), function (r) { toast(r.changed.length ? "更新了 " + r.changed.length + " 个节点" : "状态没有变化"); refreshNow(); }); }, "", "refresh"));
      }
      function visible() {
        var q = ui.q.trim().toLowerCase();
        return last.nodes.filter(function (n) {
          var reserved = holding(n.reservation);
          /* 实例没了但预留还在计费的节点，留在“未终止”里 */
          if (ui.state === "live" && n.state === "terminated" && !reserved) return false;
          if (ui.state === "running" && n.state !== "running") return false;
          if (ui.state === "idle" && !(n.state === "running" && n.probe && n.probe.state === "idle")) return false;
          if (ui.state === "reserved" && !reserved) return false;
          if (ui.state === "extra" && !extraPending(n)) return false;
          if (ui.state === "terminated" && n.state !== "terminated") return false;
          if (ui.region && n.region !== ui.region) return false;
          if (ui.type && n.instance_type !== ui.type) return false;
          if (ui.owner && n.owner !== ui.owner) return false;
          return !q || [n.instance_id, n.private_ip, n.assignee, n.note, n.owner, n.request_id, n.key_name, (n.reservation || {}).reservation_id].join(" ").toLowerCase().indexOf(q) > -1;
        }).sort(function (a, b) {
          var x = a[ui.sort], y = b[ui.sort];
          if (typeof x === "string" || typeof y === "string") return String(x || "").localeCompare(String(y || "")) * ui.dir;
          return ((x || 0) - (y || 0)) * ui.dir;
        });
      }
      function selected(list) { return list.filter(function (n) { return ui.sel[n.instance_id]; }); }
      function sortBy(label, field) {
        return h("button", { type: "button", class: "sort", "aria-sort": ui.sort === field ? (ui.dir > 0 ? "ascending" : "descending") : null, onclick: function () {
          if (ui.sort === field) ui.dir = -ui.dir; else { ui.sort = field; ui.dir = field === "region" || field === "instance_type" ? 1 : -1; }
          draw();
        } }, label, ui.sort === field ? (ui.dir > 0 ? " ↑" : " ↓") : "");
      }
      function row(n) {
        var done = n.state === "terminated";
        return h("tr", { class: (ui.sel[n.instance_id] ? "sel" : "") + (done && !holding(n.reservation) ? " off" : "") },
          h("td", {}, h("input", { type: "checkbox", "aria-label": "选择 " + n.instance_id, checked: !!ui.sel[n.instance_id], onchange: function (e) { if (e.target.checked) ui.sel[n.instance_id] = true; else delete ui.sel[n.instance_id]; draw(); } })),
          h("td", {}, copyCell(n.instance_id, "实例 ID"), h("span", { class: "sub" }, n.instance_type + " · " + n.az), h("span", { class: "sub" }, status(NODE, n.state), n.released_by ? " " + n.released_by + " 释放" : ""), extraMark(n)),
          h("td", {}, copyCell(n.private_ip, "私网 IP"), h("span", { class: "sub" }, n.ssh_user + " · 密钥 " + (n.key_name || "—"))),
          h("td", {}, probeCell(n)),
          h("td", {}, reservationCell(n)),
          h("td", { class: "num" }, dur(n.hours), h("span", { class: "sub" }, money(n.cost) + (n.price_hour ? " · " + money(n.price_hour) + "/时" : ""))),
          h("td", { class: "wrap" }, h("button", { type: "button", class: "btn ghost small", onclick: function () { assign([n]); } }, n.assignee || "未分配"),
            h("span", { class: "sub" }, "申请 " + (n.owner || "—")),
            n.request_id ? h("a", { href: "#/requests/" + n.request_id, class: "mono sub nowrap" }, n.request_id) : null,
            n.note ? h("span", { class: "sub" }, n.note) : null),
          h("td", {}, iconBtn("copy", "复制交接信息", function () { copy(handoff(n), "交接信息"); }), iconBtn("more", "更多", function (e) {
            var anchor = e.currentTarget;
            menu(anchor, [["GPU 和预留详情", function () { nodeDrawer(n); }, "gauge"],
              extraPending(n) ? ["确认保留超额实例", function () { keep([n]); }, "check"] : null,
              n.state === "running" && !holding(n.reservation) ? ["创建容量预留", function () { reserve([n]); }, "lock"] : null,
              holding(n.reservation) ? ["取消容量预留", function () { unreserve([n]); }, "x"] : null,
              ["复制…", function () { copyMenu(anchor, [n]); }, "copy"], ["分配使用人", function () { assign([n]); }],
              done ? null : ["释放", function () { release([n]); }, "power"]]);
          })));
      }
      function draw() {
        if (!last) return;
        if (showsGone(ui.state) && !last.gone) {
          fill(summary); fill(bulk, h("h2", {}, "节点"));
          return fill(table, h("div", { class: "empty" }, "正在读取已终止的节点…"));
        }
        var list = visible(), picked = selected(list);
        var live = list.filter(function (n) { return n.state !== "terminated" && n.state !== "shutting-down"; });
        var byType = live.reduce(function (a, n) { a[n.instance_type] = (a[n.instance_type] || 0) + 1; return a; }, {});
        var idling = live.filter(function (n) { return n.state === "running" && n.probe && n.probe.state === "idle"; });
        var reserved = list.filter(function (n) { return n.reservation && n.reservation.state === "active"; });
        var empty = reserved.filter(function (n) { return !n.reservation.in_use; });
        var sumPrice = function (rows) { return rows.reduce(function (a, n) { return a + Number(n.price_hour || 0); }, 0); };
        keepScroll(root, function () {
          fill(summary, figure("筛选出", list.length + " 台"), figure("运行中", live.filter(function (n) { return n.state === "running"; }).length, Object.keys(byType).map(function (t) { return short(t) + " " + byType[t]; }).join(" · ")),
            last.idle.enabled ? figure("GPU 闲置", idling.length, idling.length ? money(sumPrice(idling)) + "/小时" : "超过 " + last.idle.minutes + " 分钟才算") : null,
            figure("容量预留", reserved.length, empty.length ? empty.length + " 个空置" : ""),
            list.some(extraPending) ? figure("超额待确认", list.filter(extraPending).length, "到时自动释放") : null,
            figure("当前费用", money(sumPrice(live) + sumPrice(empty.filter(function (n) { return n.state === "terminated"; }))), "/小时"),
            figure("累计费用", money(list.reduce(function (a, n) { return a + n.cost; }, 0), 0)), figure("最长运行", live.length ? dur(Math.max.apply(null, live.map(function (n) { return n.hours; }))) : "—"));
          fill(bulk, h("h2", {}, picked.length ? "已选 " + picked.length + " 台" : "节点"), h("span", { class: "grow" }),
            btn(picked.length ? "复制所选" : "复制全部", function (e) { copyMenu(e.currentTarget, picked.length ? picked : list); }, "", "copy"),
            picked.some(extraPending) ? btn("确认保留", function (e) { keep(picked, e.currentTarget); }, "primary", "check") : null,
            btn("分配使用人", function () { if (!picked.length) return toast("请先选择节点", true); assign(picked); }),
            btn("创建容量预留", function () { if (!picked.length) return toast("请先选择节点", true); reserve(picked); }, "", "lock"),
            picked.some(function (n) { return holding(n.reservation); }) ? btn("取消预留", function () { unreserve(picked); }) : null,
            btn("释放", function (e) { if (!picked.length) return toast("请先选择节点", true); release(picked, e.currentTarget); }, "danger", "power"));
          var older = showsGone(ui.state) && last.truncated ? moreRows("已终止的节点只列出最近 " + last.truncated + " 台，搜索、台数和费用也只算这些。", function () { ui.all = true; reload("nodes"); }) : null;
          if (!list.length) return fill(table, h("div", { class: "empty" }, !last.nodes.length ? "尚无节点。任务开通的实例显示在这里。" : ui.state === "idle" ? "没有闲置的实例。" : ui.state === "reserved" ? "尚无容量预留。可在节点列表中点击“创建容量预留”。" : "没有符合条件的节点。"), older);
          var all = h("input", { type: "checkbox", "aria-label": "全选", checked: picked.length === list.length, indeterminate: picked.length > 0 && picked.length < list.length, onchange: function (e) { list.forEach(function (n) { if (e.target.checked) ui.sel[n.instance_id] = true; else delete ui.sel[n.instance_id]; }); draw(); } });
          fill(table, h("div", { class: "tw" }, h("table", { class: "nodes" }, h("thead", {}, h("tr", {}, h("th", {}, all), h("th", {}, sortBy("节点", "state"), " · ", sortBy("机型", "instance_type"), " · ", sortBy("区域", "region")),
            h("th", {}, sortBy("私网 IP", "private_ip"), " / 登录"), h("th", {}, "GPU"), h("th", {}, "容量预留"), h("th", { class: "num" }, sortBy("运行", "hours"), " / ", sortBy("费用", "cost")),
            h("th", {}, sortBy("使用人", "assignee"), " / ", sortBy("申请人", "owner")), h("th", {}))), h("tbody", {}, list.map(row)))), older);
        });
        var open = $("drawer");
        if (open.open && open.dataset.node) {
          var node = last.nodes.filter(function (n) { return n.instance_id === open.dataset.node; })[0];
          if (node) nodeDrawer(node);
        }
      }
      return { patch: function (change) { if (last) { change(last); draw(); } }, update: function (d) {
        bastion = d.bastion; idleConf = d.idle; last = d;
        /* 下拉选项随节点变化；正在搜索框里输入时不重建 */
        var options = JSON.stringify(["region", "instance_type", "owner"].map(function (k) { return d.nodes.map(function (n) { return n[k]; }).sort().filter(function (x, i, a) { return a.indexOf(x) === i; }); }));
        var typing = document.activeElement && filters.contains(document.activeElement);
        if (options !== filled && !typing) { filled = options; frame(d); }
        draw();
      } };
    }
  };
  /* ================================================================ 机型与区域 */
  var catalogView = {
    title: "机型与区域", poll: 0,
    load: function () { return api("GET", "catalog"); },
    mount: function (root) {
      var typesBox = h("div"), matrixBox = h("div"), dirty = {}, last = null, only = true;
      var add = h("input", { placeholder: "例如 p5.48xlarge，多个用空格分开", style: { width: "260px" }, "aria-label": "要添加的机型" });
      /* 接口一次最多查 10 个机型，多了分批查 */
      function discover(names, button, done) {
        var finished = 0;
        toast(names.length > 10 ? names.length + " 个机型分批查询，需要几分钟，期间可以切到其他页面" : "正在查询各区域的可用区和价格，需要十几秒");
        act(button, inBatches(names, 10, function (part) {
          return api("POST", "catalog", { types: part }, true).then(function (d) {
            finished += part.length;
            if (finished < names.length) toast("已查询 " + finished + " / " + names.length + " 个机型");
            return d;
          });
        }), function (d) {
          var unreachable = d.unreachable.filter(function (r, i, all) { return all.indexOf(r) === i; });
          if (unreachable.length) toast("这些区域查询失败：" + unreachable.join("、"), true);
          done(d.types);
        }).finally(refreshNow);   // 中途出错时前几批已经生效
      }
      function addTypes(e) {
        var names = add.value.split(/[\s,，]+/).filter(Boolean);
        if (!names.length) return add.focus();
        discover(names, e.currentTarget, function (types) {
          Object.keys(types).forEach(function (t) { var x = types[t]; toast(x.ok ? t + "：" + x.regions + " 个区域支持" : t + "：" + x.error, !x.ok); });
          add.value = "";
        });
      }
      function refreshTypes(names, button) {
        discover(names, button, function (types) {
          var failed = Object.keys(types).filter(function (t) { return !types[t].ok; });
          failed.forEach(function (t) { toast(t + "：" + types[t].error, true); });
          if (failed.length < Object.keys(types).length) toast("已刷新 " + (names.length === 1 ? names[0] + " " : Object.keys(types).length - failed.length + " 个机型") + "的支持区域和价格");
        });
      }
      add.addEventListener("keydown", function (e) { if (e.key === "Enter" && !e.isComposing) addTypes({ currentTarget: null }); });
      var save = h("div", { class: "savebar", hidden: true });
      fill(root, panel("机型", h("div", { class: "toolbar" }, add, btn("添加机型", addTypes, "primary", "plus"), btn("全部刷新", function (e) {
          if (!last || !last.types.length) return;
          refreshTypes(last.types.map(function (t) { return t.type; }), e.currentTarget);
        }, "", "refresh")), typesBox),
        h("section", { class: "panel" }, h("header", {}, h("h2", {}, "区域和优先级权重"), h("label", { class: "row" }, h("input", { type: "checkbox", checked: only, onchange: function (e) { only = e.target.checked; drawMatrix(); } }), "仅显示支持的区域"),
          h("span", { class: "hint" }, "权重 0 到 1，每开通一台增加 1 ÷ 支持该机型的区域数；超出需求时，权重低的区域先释放。")), matrixBox, save));
      function drawTypes() {
        fill(typesBox, last.types.length ? h("div", { class: "tw" }, h("table", {}, h("thead", {}, h("tr", {}, ["启用", "机型", "GPU", "vCPU / 内存", "支持区域", "单价（美元/小时）", "镜像覆盖", ""].map(function (c) { return h("th", {}, c); }))),
          h("tbody", {}, last.types.map(function (t) {
            return h("tr", { class: t.enabled ? "" : "off" },
              h("td", {}, h("input", { type: "checkbox", checked: t.enabled, "aria-label": "启用 " + t.type, onchange: function (e) { act(null, api("PATCH", "catalog/" + t.type, { enabled: e.target.checked }), function () { toast(t.type + (e.target.checked ? " 已启用" : " 已停用")); refreshNow(); }); } })),
              h("td", {}, h("b", {}, t.type), h("span", { class: "sub" }, "查询于 " + ago(t.discovered_at))),
              h("td", {}, t.gpu_count ? t.gpu_count + " × " + t.gpu_name : "—", t.gpu_memory_gib ? h("span", { class: "sub" }, "共 " + t.gpu_memory_gib + " GiB 显存") : null),
              h("td", {}, t.vcpus + " / " + t.memory_gib + " GiB"), h("td", {}, t.region_count),
              h("td", {}, t.price_min ? money(t.price_min) + (t.price_max !== t.price_min ? " – " + money(t.price_max) : "") : "—"),
              h("td", {}, h("button", { type: "button", class: "btn ghost small", onclick: function () { editAmi(t); } }, t.ami || "用模板的镜像")),
              h("td", {}, iconBtn("refresh", "重新查询 " + t.type, function (e) { refreshTypes([t.type], e.currentTarget); }),
                iconBtn("x", "删除 " + t.type, function () {
                  ask({ title: "从目录删除 " + t.type, danger: true, confirm: "删除", body: h("p", {}, "只删除目录项，不影响已经开通的实例。有进行中任务时不能删。") })
                    .then(function (yes) { if (yes) act(null, api("DELETE", "catalog/" + t.type), function () { toast("已删除"); refreshNow(); }); });
                })));
          })))) : h("div", { class: "empty" }, "尚无机型。在上面输入机型名添加，支持区域、规格和价格会自动查询。"));
      }
      function editAmi(t) {
        var input = h("input", { value: t.ami || "", placeholder: "resolve:ssm:/aws/service/... 或 ami-xxxx" });
        ask({ title: t.type + " 的镜像", confirm: "保存", keepTyped: true, body: h("div", { class: "stack" }, h("p", { class: "hint" }, "留空时用区域启动模板里的镜像。AMI ID 只在一个区域有效，跨区域请用 SSM 参数。"), input) })
          .then(function (yes) { if (yes) act(null, api("PATCH", "catalog/" + t.type, { ami: input.value.trim() }), function () { toast("已保存"); refreshNow(); }); });
      }
      function drawSave() {
        var names = Object.keys(dirty);
        save.hidden = !names.length;
        fill(save, h("span", { class: "grow hint" }, names.length + " 个区域有未保存的改动"), btn("撤销", function () { dirty = {}; drawMatrix(); }), btn("保存改动", function (e) {
          for (var i = 0; i < names.length; i++) { var w = dirty[names[i]].weights || {}; for (var t in w) if (!(w[t] >= 0 && w[t] <= 1)) return toast(names[i] + " 的权重必须在 0 到 1 之间", true); }
          act(e.currentTarget, Promise.all(names.map(function (n) { return api("PATCH", "regions/" + n, dirty[n]); })), function () { toast("已保存 " + names.length + " 个区域"); dirty = {}; refreshNow(); });
        }, "primary"));
      }
      function drawMatrix() {
        var types = last.types;
        var rows = last.regions.filter(function (r) { return !only || r.deployed || types.some(function (t) { return (t.offered || {})[r.region]; }); });
        fill(matrixBox, h("div", { class: "tw", style: { maxHeight: "560px" } }, h("table", { class: "matrix" }, h("thead", {}, h("tr", {}, h("th", {}, "区域"), h("th", {}, "启用"), types.map(function (t) { return h("th", { class: "num" }, short(t.type) + " 权重"); }), h("th", {}, "密钥对"), h("th", { class: "num" }, "累计开通"), h("th", {}, "部署"))),
          h("tbody", {}, rows.map(function (r) {
            function mark(field, value, el) { var d = dirty[r.region] || (dirty[r.region] = {}); if (field === "weights") { d.weights = d.weights || {}; d.weights[value[0]] = value[1]; } else d[field] = value; el.classList.add("changed"); drawSave(); }
            var pending = dirty[r.region] || {};
            return h("tr", { class: r.enabled ? "" : "off" }, h("td", { class: "mono" }, r.region),
              h("td", {}, h("input", { type: "checkbox", "aria-label": r.region + " 启用", checked: "enabled" in pending ? pending.enabled : r.enabled, onchange: function (e) { mark("enabled", e.target.checked, e.target); } })),
              types.map(function (t) {
                var offered = ((t.offered || {})[r.region] || []).length;
                if (!offered) return h("td", { class: "num hint" }, "—");
                var v = pending.weights && t.type in pending.weights ? pending.weights[t.type] : Number(r.weights[t.type] || 0);
                return h("td", { class: "num" }, h("input", { type: "number", class: "weight" + (pending.weights && t.type in pending.weights ? " changed" : ""), min: 0, max: 1, step: 0.01, value: v, title: offered + " 个可用区", "aria-label": r.region + " " + t.type + " 权重",
                  oninput: function (e) { mark("weights", [t.type, e.target.value === "" ? NaN : Number(e.target.value)], e.target); } }));
              }),
              h("td", {}, h("input", { value: "key_name" in pending ? pending.key_name : r.key_name, style: { width: "130px" }, "aria-label": r.region + " 密钥对", oninput: function (e) { mark("key_name", e.target.value, e.target); } })),
              h("td", { class: "num" }, Object.keys(r.launched).reduce(function (a, t) { return a + Number(r.launched[t]); }, 0)),
              h("td", {}, r.deployed ? chip("ok", "已部署") : chip("", "未部署")));
          })))));
        drawSave();
      }
      return { update: function (d) { last = d; keepScroll(root, function () { drawTypes(); drawMatrix(); }); } };
    }
  };

  /* ================================================================ 启动模板 */
  var templatesView = {
    title: "启动模板", poll: 0,
    load: function () { var fresh = S.fresh; S.fresh = false; return api("GET", "templates" + (fresh ? "?fresh=1" : "")); },
    mount: function (root) {
      var box = h("div"), last = null;
      fill(root, h("div", { class: "toolbar" }, h("p", { class: "hint grow" }, "每个区域一个默认模板，机型在发起请求时指定。改动生成新版本，旧版本保留可切回。"),
        btn("批量修改", function () { if (last) bulkDrawer(last); }, "", "sliders"), btn("刷新", function () { S.fresh = true; forget(); refreshNow(); }, "", "refresh")), h("section", { class: "panel" }, box));
      function draw() {
        var rows = last.regions;
        fill(box, rows.length ? h("div", { class: "tw" }, h("table", {}, h("thead", {}, h("tr", {}, ["区域", "模板", "默认版本", "最新版本", "申请使用版本", ""].map(function (c) { return h("th", {}, c); }))),
          h("tbody", {}, rows.map(function (r) {
            if (r.error) return h("tr", {}, h("td", { class: "mono" }, r.region), h("td", { colspan: 5 }, h("span", { class: "chip bad" }, r.error)));
            if (!r.templates.length) return h("tr", {}, h("td", { class: "mono" }, r.region), h("td", { colspan: 5, class: "hint" }, "没有模板，运行 deploy/04-compute.sh"));
            return r.templates.map(function (t) {
              var chosen = r.selected.id === t.id;
              var options = [["", "不使用"], ["$Default", "默认版本（v" + t.default_version + "）"], ["$Latest", "最新版本（v" + t.latest_version + "）"]];
              for (var v = t.latest_version; v >= 1; v--) options.push([String(v), "固定 v" + v]);
              return h("tr", {}, h("td", { class: "mono" }, r.region), h("td", {}, t.name, h("span", { class: "sub mono" }, t.id)), h("td", {}, "v" + t.default_version), h("td", {}, "v" + t.latest_version),
                h("td", {}, select(options, chosen ? r.selected.version : "", function (value) {
                  if (!value) { draw(); return toast("换用其他模板时，在那个模板上选版本", true); }  // 没生效，下拉框换回原值
                  act(null, api("PATCH", "regions/" + r.region, { template: { id: t.id, name: t.name, version: value } }), function () { toast(r.region + " 改用 " + t.name + " " + value); refreshNow(); });
                }, r.region + " 使用的版本")),
                h("td", {}, btn("版本与编辑", function () { versionsDrawer(r.region, t); }, "small")));
            });
          })))) : h("div", { class: "empty" }, "没有已部署的区域。"));
      }
      return { update: function (d) { last = d; draw(); } };
    }
  };
  function changeForm(current, extras) {
    var fields = [["image_id", "镜像（ami-… 或 resolve:ssm:…）", "text"], ["root_gb", "根盘大小（GiB）", "number"], ["volume_type", "卷类型", "select"], ["key_name", "密钥对", "text"], ["metadata_hop_limit", "元数据跳数", "number"], ["instance_profile", "实例角色（instance profile 名称）", "text"], ["gpu_probe", "GPU 闲置探针", "bool"], ["reservation_preference", "容量预留偏好", "preference"], ["user_data", "启动脚本（user data，探针单独附加）", "textarea"]];
    var inputs = {}, original = current || {};
    var el = h("div", { class: "form-grid" }, fields.map(function (f) {
      var name = f[0], value = original[name] == null ? "" : original[name], input;
      if (f[2] === "textarea") input = h("textarea", { rows: 8, value: value, placeholder: "#!/bin/bash\n…" });
      else if (f[2] === "bool") { input = select([["", "不变"], ["true", "启动时安装"], ["false", "不安装"]], value, function () {}, f[1]); }
      else if (f[2] === "preference") { input = select([["", "不变"], ["none", "none：之后可给单台建定向预留"], ["open", "open：开放匹配（eu-north-1 用这个）"]], value, function () {}, f[1]); }
      else if (f[2] === "select") { input = select([["", "不变"], ["gp3", "gp3"], ["gp2", "gp2"], ["io2", "io2"], ["io1", "io1"]], value, function () {}, f[1]); }
      else input = h("input", { type: f[2], value: value, list: name === "key_name" && extras ? "keys" : null });
      inputs[name] = input;
      return h("label", { class: "field" + (name === "user_data" || name === "image_id" ? " wide" : "") }, h("span", {}, f[1]), input);
    }), extras && extras.key_pairs ? h("datalist", { id: "keys" }, extras.key_pairs.map(function (k) { return h("option", { value: k }); })) : null);
    return { el: el, changes: function () {
      var out = {};
      fields.forEach(function (f) {
        var name = f[0], raw = inputs[name].value, before = original[name] == null ? "" : String(original[name]);
        if (current ? raw === before : raw === "") return;
        out[name] = f[2] === "number" ? Number(raw) : f[2] === "bool" ? raw === "true" : raw;
        if (f[2] === "number" && raw === "") delete out[name];
      });
      return out;
    } };
  }
  function versionsDrawer(region, t) {
    loadDrawer(region + " · " + t.name, api("GET", "templates/" + region + "/" + t.id), function (d) {
      var selected = d.selected.id === t.id ? d.selected.version : "";
      var subnets = h("p", { class: "hint" }, "启动模板不指定子网。启动实例时，在支持该机型的可用区中依次尝试以下私有子网：" +
        (d.subnets.map(function (s) { return (s.az_name || s.az_id) + " " + s.subnet_id; }).join("，") || "未部署") + "。");
      drawer(region + " · " + t.name, [subnets].concat(d.versions.map(function (v) {
        var x = v.data, image = v.image || {};
        return h("section", { class: "panel" }, h("header", {}, h("h2", {}, "版本 " + v.version), v.default ? chip("ok", "默认") : null, selected === String(v.version) || (selected === "$Default" && v.default) || (selected === "$Latest" && v.version === t.latest_version) ? chip("run", "申请使用中") : null,
          v.default ? null : btn("设为默认", function (e) { act(e.currentTarget, api("POST", "templates/" + region + "/" + t.id + "/default", { version: v.version }), function () { toast("v" + v.version + " 已设为默认"); $("drawer").close(); refreshNow(); }); }, "small"),
          btn("基于此版本修改", function () { editVersion(region, t, v, d); }, "small")),
          h("div", { class: "body stack" }, h("dl", { class: "kv" }, h("dt", {}, "说明"), h("dd", {}, v.description || "—"), h("dt", {}, "镜像"), h("dd", {}, h("span", { class: "mono" }, x.image_id || "—"), image.name ? h("span", { class: "sub" }, image.name) : image.error ? h("span", { class: "sub" }, image.error) : null),
            h("dt", {}, "根盘"), h("dd", {}, x.root_gb ? x.root_gb + " GiB " + x.volume_type + (x.encrypted ? "，加密" : "，未加密") + "，" + x.root_device : "—"),
            h("dt", {}, "密钥对"), h("dd", {}, x.key_name || "—"), h("dt", {}, "安全组"), h("dd", { class: "mono" }, x.security_group_ids.join(" ") || "—"),
            h("dt", {}, "元数据"), h("dd", {}, (x.http_tokens === "required" ? "仅 IMDSv2" : x.http_tokens || "默认") + (x.metadata_hop_limit ? "，跳数 " + x.metadata_hop_limit : "")),
            h("dt", {}, "实例角色"), h("dd", {}, x.instance_profile || "无"), h("dt", {}, "GPU 闲置探针"), h("dd", {}, x.gpu_probe ? "启动时安装" : "不安装（闲置检测没有数据）"),
            h("dt", {}, "容量预留偏好"), h("dd", {}, x.reservation_preference === "none" ? "none（运行中可以给单台建定向预留）" : x.reservation_preference === "open" ? "open（只能建开放匹配预留）" : "指定了预留"), h("dt", {}, "创建"), h("dd", {}, (v.created_at ? new Date(v.created_at).toLocaleString("zh-CN", { hour12: false }) : "") + " " + (v.created_by || "").split("/").pop())),
            x.user_data ? h("pre", {}, x.user_data) : null));
      })));
    });
  }
  function editVersion(region, t, v, d) {
    var current = { image_id: v.data.image_id, root_gb: v.data.root_gb, volume_type: v.data.volume_type, key_name: v.data.key_name, metadata_hop_limit: v.data.metadata_hop_limit, instance_profile: v.data.instance_profile, user_data: v.data.user_data, gpu_probe: String(v.data.gpu_probe), reservation_preference: v.data.reservation_preference };
    var form = changeForm(current, d), desc = h("input", { placeholder: "改了什么" });
    var setDefault = h("input", { type: "checkbox", checked: true }), use = h("input", { type: "checkbox", checked: true });
    var groups = d.security_groups.map(function (g) { return h("label", {}, h("input", { type: "checkbox", value: g.id, checked: v.data.security_group_ids.indexOf(g.id) > -1 }), g.name + " " + g.id); });
    var groupBox = h("div", { class: "checks" }, groups);
    var save = btn("生成新版本", function (e) {
      var changes = form.changes();
      var picked = [].map.call(groupBox.querySelectorAll("input:checked"), function (c) { return c.value; });
      if (picked.slice().sort().join() !== v.data.security_group_ids.slice().sort().join()) changes.security_group_ids = picked;
      if (!Object.keys(changes).length) return toast("还没有改任何内容", true);
      act(e.currentTarget, api("POST", "templates/" + region + "/" + t.id + "/versions", { source_version: v.version, changes: changes, description: desc.value, set_default: setDefault.checked, use: use.checked }), function (r) {
        toast("已生成版本 " + r.version); $("drawer").close(); refreshNow();
      });
    }, "primary");
    drawer(region + " · 基于 v" + v.version + " 修改", [h("label", { class: "field" }, h("span", {}, "版本说明"), desc), form.el,
      h("div", { class: "field" }, h("span", {}, "安全组（只列出平台创建的）"), groupBox),
      h("label", { class: "row" }, setDefault, "设为默认版本"), h("label", { class: "row" }, use, "申请改用此版本")], [btn("返回版本列表", function () { versionsDrawer(region, t); }), save]);
  }
  function bulkDrawer(list) {
    var rows = list.regions.filter(function (r) { return r.selected.id; });
    var boxes = rows.map(function (r) { return h("input", { type: "checkbox", value: r.region, checked: true }); });
    var form = changeForm(null), desc = h("input", { placeholder: "改了什么" }), out = h("div");
    var setDefault = h("input", { type: "checkbox", checked: true }), use = h("input", { type: "checkbox", checked: true });
    var go_ = btn("应用到所选区域", function (e) {
      var button = e.currentTarget, changes = form.changes(), regions = boxes.filter(function (b) { return b.checked; }).map(function (b) { return b.value; });
      if (!Object.keys(changes).length) return toast("还没有填要改的内容", true);
      if (!regions.length) return toast("至少选一个区域", true);
      ask({ title: "批量生成新版本", confirm: "应用", body: h("p", {}, "给 " + regions.length + " 个区域的在用模板各生成一个新版本，改动：" + Object.keys(changes).join("、") + (setDefault.checked ? "，并设为默认。" : "。")) }).then(function (yes) {
        if (!yes) return;
        act(button, api("POST", "templates/bulk", { regions: regions, changes: changes, description: desc.value, set_default: setDefault.checked, use: use.checked }), function (r) {
          fill(out, h("div", { class: "tw" }, h("table", {}, h("tbody", {}, regions.map(function (n) { return h("tr", {}, h("td", { class: "mono" }, n), h("td", { class: "wrap" }, r.failed[n] ? h("span", { class: "chip bad" }, r.failed[n]) : "版本 " + r.versions[n])); })))));
          $("drawer").initialState = formState($("drawer"));  // 已经提交过，再关闭不用问
          refreshNow();
        });
      });
    }, "primary");
    drawer("批量修改启动模板", [h("p", { class: "hint" }, "只提交填了内容的字段。镜像要用 resolve:ssm: 参数（AMI ID 各区域不同），安全组请逐区域改。"), h("label", { class: "field" }, h("span", {}, "版本说明"), desc), form.el,
      h("div", { class: "field" }, h("span", {}, "区域"), h("div", { class: "picker" }, rows.map(function (r, i) { return h("label", {}, boxes[i], h("span", { class: "mono" }, r.region)); }))),
      h("label", { class: "row" }, setDefault, "设为默认版本"), h("label", { class: "row" }, use, "申请改用新版本"), out], [go_]);
  }

  /* ================================================================ 配额 */
  var quotasView = {
    title: "配额", poll: 0,
    load: function () { return api("GET", "quotas"); },
    mount: function (root) {
      var box = h("div"), last = null;
      fill(root, h("div", { class: "toolbar" }, h("p", { class: "hint grow" }, "vCPU 配额按区域、按机型系列分别计算。控制器每小时记录一次；申请提额会在该区域生成 Service Quotas 请求。"),
        btn("刷新配额", function (e) { act(e.currentTarget, api("POST", "quotas/refresh"), function (d) { toast("已读取 " + d.regions + " 个区域"); refreshNow(); }); }, "", "refresh")), h("section", { class: "panel" }, box));
      function draw() {
        var codes = last.codes;
        if (!codes.length) return fill(box, h("div", { class: "empty" }, "机型目录是空的。"));
        fill(box, h("div", { class: "tw" }, h("table", {}, h("thead", {}, h("tr", {}, h("th", {}, "区域"), codes.map(function (c) { return h("th", {}, c.label + " 系列", h("span", { class: "sub" }, c.types.join(" "))); }), h("th", {}, "读取时间"))),
          h("tbody", {}, last.regions.map(function (r) {
            return h("tr", {}, h("td", { class: "mono" }, r.region), codes.map(function (c) {
              var q = r.quotas[c.code];
              if (!q) return h("td", { class: "hint" }, "不提供");
              var fits = Object.keys(q.fits).map(function (t) { return short(t) + " " + (q.fits[t] == null ? "?" : Math.max(0, q.fits[t])) + " 台"; });
              var zero = q.value != null && Object.keys(q.fits).every(function (t) { return q.fits[t] < 1; });
              return h("td", {}, q.value == null ? chip("", "未读取") : chip(zero ? "bad" : "ok", q.value + " vCPU"), h("span", { class: "sub" }, "平台在用 " + q.used + " · 还能开 " + fits.join("、")),
                h("span", { class: "row", style: { marginTop: "4px" } }, btn("申请提额", function () { requestQuota(r.region, c, q); }, "small"), btn("申请记录", function () { quotaHistory(r.region, c); }, "small ghost")));
            }), h("td", { class: "hint" }, r.checked_at ? ago(r.checked_at) : "还没读取"));
          })))));
      }
      return { update: function (d) { last = d; keepScroll(root, draw); } };
    }
  };
  function requestQuota(region, c, q) {
    var biggest = Math.max.apply(null, Object.keys(c.vcpus).map(function (t) { return c.vcpus[t] || 0; }));
    var value = h("input", { type: "number", min: 1, value: Math.max((q.value || 0) + biggest, biggest * 4) });
    ask({ title: region + " · " + c.label + " 系列提额", confirm: "提交申请", body: h("div", { class: "stack" }, h("p", {}, "当前 " + (q.value == null ? "未知" : q.value + " vCPU") + "。默认按 4 台 " + Math.round(biggest) + " vCPU 的实例填写。AWS 可能批准、拒绝或只批一部分。"), h("label", { class: "field" }, h("span", {}, "目标 vCPU"), value)) })
      .then(function (yes) { if (yes) act(null, api("POST", "quotas/" + region, { code: c.code, value: Number(value.value) }), function (d) { toast("已提交，状态 " + d.status); }); });
  }
  function quotaHistory(region, c) {
    var title = region + " · " + c.label + " 系列申请记录";
    loadDrawer(title, api("GET", "quotas/" + region + "/history?code=" + c.code), function (d) {
      drawer(title, d.requests.length ? h("div", { class: "tw" }, h("table", {}, h("thead", {}, h("tr", {}, ["时间", "目标 vCPU", "状态", "工单"].map(function (x) { return h("th", {}, x); }))),
        h("tbody", {}, d.requests.map(function (r) { return h("tr", {}, h("td", {}, r.at ? clock(r.at) : "—"), h("td", {}, r.value), h("td", {}, r.status), h("td", { class: "mono" }, r.case || "—")); })))) : h("div", { class: "empty" }, "这个区域还没有提过申请。"));
    });
  }

  /* ================================================================ 设置 */
  var settingsView = {
    title: "设置", poll: 0, keep: false,
    load: function () { return Promise.all([api("GET", "settings"), api("GET", "audit" + (S.cache.allAudit ? "?all=1" : ""))]); },
    mount: function (root) {
      var boxes = { run: h("div", { class: "body stack" }), idle: h("div", { class: "body stack" }), notify: h("div", { class: "body stack" }), io: h("div", { class: "body stack" }), conn: h("div", { class: "body stack" }), audit: h("div") };
      fill(root, h("div", { class: "split" }, h("div", { class: "stack" }, panel("运行参数", null, boxes.run), panel("GPU 闲置检测", null, boxes.idle), panel("通知", null, boxes.notify), panel("导入和导出配置", null, boxes.io)),
        h("div", { class: "stack" }, panel("连接", null, boxes.conn), panel("操作记录", null, boxes.audit))));
      var mounted = false, settings = null;
      function field(label, input, hint) { return h("label", { class: "field" }, h("span", {}, label), input, hint ? h("small", {}, hint) : null); }
      function num(value, min, max) { return h("input", { type: "number", value: value, min: min, max: max }); }
      function runForm(s) {
        var interval = num(s.interval_seconds, 1, 600), count = num(s.max_count_per_type, 1, 64), rate = num(s.launch_calls_per_minute, 6, 120), expire = num(s.default_expire_hours, 0, 720);
        var minutes = num(s.worker_run_minutes, 1, 14), confirm = num(s.overflow_confirm_minutes, 1, 60);
        var host = h("input", { value: s.bastion.host, placeholder: "10.0.0.10" }), user = h("input", { value: s.bastion.user });
        fill(boxes.run, h("div", { class: "form-grid" }, field("默认轮询间隔（秒）", interval, "同一机型两次请求的最短间隔"), field("每区域请求速率上限（次/分钟）", rate, "EC2 限制每账号每区域持续每秒 2 次（120 次/分钟）"),
          field("单次运行最长时间（分钟）", minutes, "实例申请函数一次持续多久；没有待办时提前结束"), field("超额确认时间（分钟）", confirm, "超出需求的实例到时未确认就自动释放"),
          field("单个任务每机型上限（台）", count), field("新任务默认有效期（小时）", expire, "0 表示不过期"),
          field("堡垒机地址", host, "用于生成可复制的登录命令"), field("堡垒机用户", user)),
          h("div", { class: "row end" }, btn("保存", function (e) {
            act(e.currentTarget, api("PATCH", "settings", { interval_seconds: Number(interval.value), max_count_per_type: Number(count.value), launch_calls_per_minute: Number(rate.value), worker_run_minutes: Number(minutes.value), overflow_confirm_minutes: Number(confirm.value), default_expire_hours: Number(expire.value), bastion: { host: host.value.trim(), user: user.value.trim() || "ec2-user" } }), function () { toast("已保存，1 分钟内生效"); });
          }, "primary")));
      }
      function idleForm(s) {
        var c = s.idle, on = h("input", { type: "checkbox", checked: c.enabled }), threshold = num(c.threshold, 1, 99), minutes = num(c.minutes, 5, 10080);
        fill(boxes.idle, h("label", { class: "row" }, on, "检测 GPU 闲置"), h("div", { class: "form-grid" }, field("利用率不超过（%）算空闲", threshold, "所有卡都不超过才算"), field("连续空闲多少分钟算闲置", minutes, "超过后标记并通知一次")),
          h("p", { class: "hint" }, "启动模板在实例启动时安装探针，每分钟把利用率写到串口控制台，控制器每 5 分钟读取。实例不需要联网和 IAM 角色。平台只提醒，不会停机或释放。"),
          h("div", { class: "row end" }, btn("保存", function (e) {
            act(e.currentTarget, api("PATCH", "settings", { idle: { enabled: on.checked, threshold: Number(threshold.value), minutes: Number(minutes.value) } }), function () { toast("已保存"); });
          }, "primary")));
      }
      function notifyForm(s) {
        var n = s.notify, chosen = n.topic_arn;
        var common = [S.session.region, "us-east-1", "us-west-2", "eu-central-1", "ap-southeast-1", "ap-northeast-1"].filter(function (r, i, all) { return r && all.indexOf(r) === i; });
        if (chosen && common.indexOf(chosen.split(":")[3]) < 0) common.push(chosen.split(":")[3]);
        var region = select(common.map(function (r) { return [r, r]; }), chosen ? chosen.split(":")[3] : S.session.region, function () { loadTopics(); }, "主题所在区域");
        var topics = h("div", { class: "stack" });
        function loadTopics(fresh) {
          fill(topics, h("div", { class: "skeleton" }));
          api("GET", "sns/topics?region=" + region.value + (fresh ? "&fresh=1" : "")).then(function (d) {
            var list = d.topics.slice();
            if (chosen && chosen.split(":")[3] === d.region && !list.some(function (t) { return t.arn === chosen; })) list.unshift({ arn: chosen, name: chosen.split(":").pop(), subscriptions: null });
            fill(topics, h("div", { class: "picker", style: { gridTemplateColumns: "1fr" } }, h("label", {}, h("input", { type: "radio", name: "topic", value: "", checked: !chosen, onchange: function () { chosen = ""; } }), "不发 SNS"),
              list.map(function (t) {
                return h("label", {}, h("input", { type: "radio", name: "topic", value: t.arn, checked: t.arn === chosen, onchange: function () { chosen = t.arn; } }), h("span", {}, t.name, h("span", { class: "sub mono" }, t.arn)),
                  h("small", {}, t.subscriptions == null ? "" : t.subscriptions ? t.subscriptions + " 个订阅" : "没有已确认的订阅"));
              })), h("p", { class: "hint" }, (list.length ? "" : "这个区域没有可用的主题。") + "平台只能发到名称以 gpu-hunter- 开头的主题和 config.env 里 NOTIFY_TOPIC_ARNS 列出的主题。"));
          }).catch(function (e) { fill(topics, h("div", { class: "alert error" }, e.message)); });
        }
        var events = [["acquired", "实例开通"], ["satisfied", "任务满足"], ["problem", "配额或配置问题"], ["node", "节点被终止或停止"], ["longrun", "长时间运行提醒"], ["digest", "每日汇总"], ["idle", "GPU 闲置"], ["reservation", "容量预留结果和空置"]];
        var checks = events.map(function (e) { return h("input", { type: "checkbox", value: e[0], checked: n.events.indexOf(e[0]) > -1 }); });
        var offset = -new Date().getTimezoneOffset() / 60;
        var hours = [["", "不发"]]; for (var i = 0; i < 24; i++) hours.push([String(((i - offset) % 24 + 24) % 24 | 0), ("0" + i).slice(-2) + ":00"]);
        var digest = select(hours, n.digest_hour == null ? "" : String(n.digest_hour), function () {}, "每日汇总时间");
        var longrun = num(n.longrun_hours, 0, 720), result = h("div");
        function showResult(t) { fill(result, t ? h("div", { class: "alert " + (t.ok ? "info" : "error") }, icon(t.ok ? "check" : "alert"), h("span", {}, (t.ok ? "测试消息已发到 " + t.topic_arn.split(":").pop() : "发送失败：" + t.error) + "（" + clock(t.at) + "）")) : null); }
        showResult(s.last_test);
        fill(boxes.notify, h("div", { class: "row" }, field("主题所在区域", region), btn("刷新主题", function () { loadTopics(true); }, "small", "refresh")), topics,
          h("div", { class: "field" }, h("span", {}, "发哪些事件"), h("div", { class: "checks" }, events.map(function (e, i) { return h("label", {}, checks[i], e[1]); }))),
          h("div", { class: "form-grid" }, field("每日汇总（本地时间）", digest, "列出运行中的实例、时长和费用"), field("运行超过多少小时提醒（0 不提醒）", longrun)),
          h("p", { class: "hint" }, "超额实例的确认提醒和自动释放通知总会发送。群机器人（飞书、企业微信、钉钉、Slack）的地址是密钥，用 aws ssm put-parameter 写到 /" + (s.deployment_id ? "gpu-hunter-" + s.deployment_id : "gpu-hunter") + "/webhook-url。"), result,
          h("div", { class: "row end" }, btn("发送测试消息", function (e) {
            var button = e.currentTarget, before = settings.last_test ? settings.last_test.at : "";
            if (!chosen) return toast("先选一个主题", true);
            act(button, api("POST", "notify/test", { topic_arn: chosen }).then(function () {
              return new Promise(function (resolve, reject) {
                var tries = 0;
                (function poll() {
                  api("GET", "settings").then(function (x) {
                    if (x.last_test && x.last_test.at !== before) { settings = x; showResult(x.last_test); return resolve(); }
                    if (++tries > 15) return reject(new Error("30 秒内没有结果，检查控制器 Lambda 的日志"));
                    setTimeout(poll, 2000);
                  }, reject);
                })();
              });
            }));
          }), btn("保存", function (e) {
            var body = { notify: { topic_arn: chosen || "", events: checks.filter(function (c) { return c.checked; }).map(function (c) { return c.value; }), digest_hour: digest.value === "" ? null : Number(digest.value), longrun_hours: Number(longrun.value || 0) } };
            act(e.currentTarget, api("PATCH", "settings", body), function () { toast("通知设置已保存"); });
          }, "primary")));
        loadTopics();
      }
      function ioForm() {
        var text = h("textarea", { rows: 10, placeholder: "把改好的配置 JSON 粘到这里，或选择文件" }), result = h("div", { class: "stack" });
        var file = h("input", { type: "file", accept: ".json,application/json", "aria-label": "选择配置文件", onchange: function (e) { var f = e.target.files[0]; if (!f) return; e.target.value = ""; /* 清空后再选同一个文件也会重新校验 */ f.text().then(function (t) { text.value = t; check(null); }); } });
        function exported() { return api("GET", "export").then(function (d) { return JSON.stringify(d, null, 2); }); }
        function check(button) {
          if (!text.value.trim()) return toast("先粘贴或选择配置", true);
          act(button, api("POST", "import", { config: text.value }), function (d) {
            if (!d.valid) return fill(result, h("div", { class: "alert error" }, icon("alert"), h("div", {}, "配置没有通过校验，什么都没改：", d.errors.map(function (x) { return h("span", { class: "sub" }, x); }))));
            var skipped = d.skipped && d.skipped.length ? h("div", { class: "alert info" }, icon("alert"), h("div", {}, d.skipped.length + " 个区域还没部署，导入时跳过。部署这些区域后再导入一次即可。",
              h("span", { class: "sub mono" }, d.skipped.join("、")))) : null;
            if (!d.changes.length) return fill(result, h("div", { class: "alert info" }, icon("check"), "已部署的部分和当前配置一样。"), skipped);
            fill(result, skipped, h("div", { class: "tw", style: { maxHeight: "300px" } }, h("table", { class: "diff" }, h("thead", {}, h("tr", {}, ["配置项", "现在", "改为"].map(function (x) { return h("th", {}, x); }))),
              h("tbody", {}, d.changes.map(function (c) { return h("tr", {}, h("td", { class: "mono" }, c.path), h("td", { class: "wrap" }, JSON.stringify(c.old)), h("td", { class: "wrap" }, JSON.stringify(c.new))); })))),
              h("div", { class: "row end" }, btn("应用 " + d.changes.length + " 处改动", function (e) {
                var b = e.currentTarget;
                ask({ title: "应用配置", confirm: "应用", body: h("p", {}, "按上表修改 " + d.changes.length + " 处。新机型会先查询 AWS，可能需要十几秒。") }).then(function (yes) {
                  // 导入改了运行参数和通知，表单要重建，否则显示旧值，点“保存”还会把导入的值盖掉
                  if (yes) act(b, api("POST", "import", { config: text.value, apply: true }), function (r) { toast("已应用 " + r.changes.length + " 处改动"); if (S.frame && S.frame.reframe) S.frame.reframe(); refreshNow(); });
                });
              }, "primary")));
          });
        }
        fill(boxes.io, h("p", { class: "hint" }, "导出运行参数、通知、机型、区域开关、权重、密钥对和模板版本。任务、节点和令牌不在其中。文件里带字段说明，可以直接交给 AI 修改。"),
          h("div", { class: "row" }, btn("下载配置文件", function (e) {
            act(e.currentTarget, exported(), function (t) {
              var a = h("a", { href: URL.createObjectURL(new Blob([t], { type: "application/json" })), download: "gpu-hunter-config-" + new Date().toISOString().slice(0, 10) + ".json" });
              document.body.append(a); a.click(); setTimeout(function () { URL.revokeObjectURL(a.href); a.remove(); }, 1000);
            });
          }, "", "download"), btn("复制到剪贴板", function (e) { act(e.currentTarget, exported(), function (t) { copy(t, "配置 JSON"); }); }, "", "copy")),
          h("div", { class: "field" }, h("span", {}, "导入"), file, text), h("div", { class: "row end" }, btn("校验并查看差异", function (e) { check(e.currentTarget); }, "primary")), result);
      }
      function connForm(s) {
        var actor = h("input", { value: store.get("actor", ""), placeholder: "您的名字", maxlength: 64, onchange: function (e) { store.set("actor", e.target.value.trim()); toast("操作记录将署名 " + (e.target.value.trim() || "未署名")); } });
        var v = S.session;
        fill(boxes.conn, h("dl", { class: "kv" }, h("dt", {}, "运行方式"), h("dd", {}, v.mode === "local" ? "本机" : "云上（实例角色）"), h("dt", {}, "身份"), h("dd", { class: "mono" }, v.identity ? v.identity.arn : "—"),
          h("dt", {}, "部署 ID"), h("dd", { class: "mono" }, s.deployment_id || "旧版本部署（无 ID）"),
          h("dt", {}, "账号"), h("dd", { class: "mono" }, s.account || "—"), h("dt", {}, "状态表"), h("dd", { class: "mono" }, s.table),
          h("dt", {}, "允许的机型"), h("dd", { class: "mono" }, s.allowed_families.join(" ")), h("dt", {}, "控制器心跳"), h("dd", {}, s.watchdog_at ? ago(s.watchdog_at) : "从未运行")),
          checklist(v.checks), h("div", { class: "row" }, btn(v.mode === "local" ? "切换 profile" : "重新检查", function () { showConnect(true); }, "", "refresh")),
          field("操作人（记入操作记录）", actor));
      }
      function auditTable(a) {
        fill(boxes.audit, a.entries.length ? h("div", { class: "tw", style: { maxHeight: "520px" } }, h("table", {}, h("thead", {}, h("tr", {}, ["时间", "操作人", "操作"].map(function (x) { return h("th", {}, x); }))),
          h("tbody", {}, a.entries.map(function (e) { return h("tr", {}, h("td", {}, clock(e.at)), h("td", {}, e.actor), h("td", { class: "wrap" }, e.action, h("span", { class: "sub mono" }, [e.target, e.detail].filter(Boolean).join(" · ")))); })))) : h("div", { class: "empty" }, "还没有操作记录。"),
          a.truncated ? moreRows("只列出最近 " + a.truncated + " 条。", function () { S.cache.allAudit = true; api("GET", "audit?all=1").then(auditTable, fail); }) : null);
      }
      return { update: function (res) {
        settings = res[0];
        if (!mounted) { mounted = true; runForm(res[0]); idleForm(res[0]); notifyForm(res[0]); ioForm(); }
        connForm(res[0]); auditTable(res[1]);
      }, reframe: function () { mounted = false; } };
    }
  };

  /* ================================================================ 外壳、路由、轮询 */
  var VIEWS = { overview: overview, requests: requestsView, request: requestView, nodes: nodesView, catalog: catalogView, templates: templatesView, quotas: quotasView, settings: settingsView };
  var NAV = [["overview", "总览", "grid"], ["requests", "任务", "list"], ["nodes", "节点", "server"], ["catalog", "机型与区域", "chip"], ["templates", "启动模板", "file"], ["quotas", "配额", "gauge"], ["settings", "设置", "sliders"]];
  function go(path) { if (location.hash === "#/" + path) route(); else location.hash = "#/" + path; }
  /* 整行可点的表格：点到链接和按钮、按着修饰键、或正在选文字时不跳转 */
  function rowGo(e, path) {
    if (e.target.closest("a,button,input,select,label") || e.metaKey || e.ctrlKey || e.shiftKey || String(window.getSelection())) return;
    go(path);
  }
  function route() {
    if (!S.session || !S.session.connected) return;
    var parts = location.hash.replace(/^#\/?/, "").split("/"), name = parts[0] || "overview", arg = parts[1] || null;
    if (name === "requests" && arg) name = "request";
    if (!VIEWS[name]) name = "overview";
    closeMenu();
    S.view = name; S.arg = arg; S.lastLoad = 0;
    $("title").textContent = VIEWS[name].title;
    document.querySelectorAll("#nav a").forEach(function (a) {
      var active = a.dataset.view === (name === "request" ? "requests" : name);
      if (active) a.setAttribute("aria-current", "page"); else a.removeAttribute("aria-current");
    });
    var root = $("view");
    var holder = h("div", { class: "stack" });
    S.frame = null;
    var frame = VIEWS[name].mount(holder);
    var kept = VIEWS[name].keep !== false && S.data[viewKey(name, arg)];
    S.shown = null;
    if (kept) {   // 先显示上次读到的，新数据到了再更新
      fill(root, holder);
      S.frame = frame; S.pending = null;
      frame.update(kept.data);
      stamp(kept.at);
      S.shown = { json: JSON.stringify(kept.data), writes: S.writes };
    } else {
      fill(root, skeleton());
      S.pending = { frame: frame, holder: holder, view: name, arg: arg };
    }
    window.scrollTo(0, 0);
    tick();
  }
  function stamp(at) { $("updated").textContent = "更新于 " + at.toLocaleTimeString("zh-CN", { hour12: false }); }
  function busy() { // 正在输入时暂停刷新。下拉框不算：选完焦点还停在上面，算进去刷新就一直停着
    var a = document.activeElement;
    return openMenu || (a && $("view").contains(a) && /^(INPUT|TEXTAREA)$/.test(a.tagName) && a.type !== "search" && a.type !== "checkbox" && a.type !== "radio");
  }
  function tick() {
    clearTimeout(S.timer);
    S.timer = setTimeout(tick, 1000);
    if (!S.session || !S.session.connected || document.hidden || !S.view) return;
    var now = Date.now(), view = VIEWS[S.view], target = S.view, arg = S.arg, id = viewKey(target, arg);
    /* 写操作进行中读到的可能还是旧状态，会把刚改的页面改回去；写完会立即刷新。页面还没显示时照常读 */
    if (!S.loading[id] && (!S.writing || S.pending) && (S.lastLoad === 0 || (view.poll && now - S.lastLoad >= view.poll && !busy()))) {
      S.loading[id] = true; S.lastLoad = now;   // 按页面记，别的页面读得慢不挡这一页
      var writes = S.writes;
      fetchView(target, arg).then(function (d) {
        if (S.view !== target || S.arg !== arg) return;
        if ((writes !== S.writes || S.writing) && !S.pending) { S.lastLoad = 0; return; }   // 读的过程中有写入，这份可能是旧的
        if (S.pending && S.pending.view === target) { fill($("view"), S.pending.holder); S.frame = S.pending.frame; S.pending = null; }
        /* 不轮询的页面：数据和刚显示的缓存一样就不重画，免得打断正在填的内容 */
        var same = !view.poll && S.shown && S.shown.writes === S.writes && S.shown.json === JSON.stringify(d);
        S.shown = null;
        if (!same) S.frame.update(d);
        stamp(new Date());
      }).catch(function (e) {
        if (S.view !== target || S.arg !== arg) return;
        $("updated").textContent = "刷新失败";
        if (S.pending && !e.silent) fill($("view"), h("div", { class: "panel" }, h("div", { class: "empty" }, e.message, btn("重试", function () { route(); }))));
      }).finally(function () { delete S.loading[id]; });
    }
    if (now - S.lastSummary >= 10000) {
      S.lastSummary = now;
      api("GET", "summary").then(function (s) {
        fill($("burn"), "运行 ", h("b", {}, s.nodes + " 台"), " · ", h("b", {}, money(s.hourly)), "/小时");
        var count = $("nav").querySelector('[data-view="requests"] .count');
        count.textContent = s.active; count.hidden = !s.active;
        $("stopall").disabled = !s.active; $("stopall").title = s.active ? "" : "没有进行中的任务";
        S.summary = s;
        paintWho();
      }).catch(function () {});
    }
  }
  function paintWho() {
    var v = S.session, age = S.summary ? S.summary.watchdog_age : null;
    fill($("who"), h("div", {}, h("span", { class: "dot " + (age == null ? "" : age > 180 ? "bad" : "ok") }), age == null ? "控制器状态读取中" : age > 180 ? "控制器未运行" : "控制器正常"),
      h("div", {}, h("b", {}, v.mode === "local" ? v.profile || "默认凭证" : "实例角色")), h("div", {}, v.identity ? "账号 " + v.identity.account : ""));
  }

  function checklist(checks) {
    return h("ul", { class: "checklist" }, (checks || []).map(function (c) {
      return h("li", { class: c.ok ? "ok" : "no" }, icon(c.ok ? "check" : "x"), h("span", {}, h("b", {}, c.name), h("span", { class: "sub" }, c.detail)));
    }));
  }
  function gate(content) {
    $("app").hidden = true;
    var g = $("gate"); g.hidden = false; fill(g, h("div", { class: "box" }, content));
  }
  function showLogin() {
    clearTimeout(S.timer);
    var input = h("input", { type: "password", autocomplete: "off", "aria-label": "访问令牌" });
    var form = h("form", { class: "stack", onsubmit: function (e) { e.preventDefault(); sessionStorage.setItem("gh-key", input.value.trim()); start(); } },
      h("label", { class: "field" }, h("span", {}, "访问令牌"), input), h("button", { type: "submit", class: "btn primary" }, "进入控制台"));
    gate([h("h1", {}, "GPU 容量管理控制台"), h("p", { class: "hint" }, "本机运行时，用启动时终端里打印的地址打开（地址里带密钥）。云上运行时，令牌在控制面区域（默认 us-east-1）的 SSM 参数 /gpu-hunter-<部署 ID>/api-token，部署脚本会打印完整命令。"), form]);
    input.focus();
  }
  function showConnect(force) {
    clearTimeout(S.timer);
    api("GET", "session").then(function (v) {
      S.session = v;
      var picked = v.profile || (v.profiles.indexOf("default") > -1 ? "default" : v.profiles[0] || "");
      var list = select(v.profiles.map(function (p) { return [p, p]; }), picked, function (p) { picked = p; }, "AWS profile");
      var connect = btn(v.mode === "local" ? "连接并检查" : "重新检查", function (e) {
        act(e.currentTarget, api("POST", "session", { profile: v.mode === "local" ? picked : "" }), function (d) {
          S.session = d;
          if (d.connected && d.checks.every(function (c) { return c.ok; })) enter(); else showConnect(true);
        });
      }, "primary");
      var cloud = v.mode !== "local";
      gate([h("h1", {}, "连接到平台"), h("p", { class: "hint" }, cloud ? "云上运行，使用实例角色。" : "选一个能访问部署账号的 AWS profile。页面会检查身份、状态表、EC2 操作角色、控制器和区域部署。"),
        cloud ? null : h("label", { class: "field" }, h("span", {}, "AWS profile"), list), checklist(v.checks),
        h("div", { class: "row end" }, v.connected && force ? btn("进入控制台", enter) : null, cloud ? btn("重新检查", function () { location.reload(); }, "primary") : connect)]);
    }).catch(fail);
  }
  function enter() {
    $("gate").hidden = true; $("app").hidden = false;
    if (!$("nav").firstChild) NAV.forEach(function (n) {
      $("nav").append(h("a", { href: "#/" + n[0], dataset: { view: n[0] } }, icon(n[2]), n[1], n[0] === "requests" ? h("span", { class: "count", hidden: true }) : null));
    });
    S.lastSummary = 0;
    forget();
    paintWho();
    route();
    setTimeout(warm, 800);
  }
  function start() {
    var m = location.hash.match(/key=([^&]+)/);
    if (m) { sessionStorage.setItem("gh-key", decodeURIComponent(m[1])); history.replaceState(null, "", location.pathname + "#/overview"); }
    if (!key()) return showLogin();
    api("GET", "session").then(function (v) {
      S.session = v;
      if (v.connected) enter(); else showConnect(false);
    }).catch(function (e) { if (!e.silent) { gate([h("h1", {}, "连接不上控制台服务"), h("p", {}, e.message), btn("重试", start, "primary")]); } });
  }

  window.addEventListener("hashchange", function () {
    if ($("ask").open) { $("ask").oncancel(); $("ask").close(); }
    if ($("drawer").open) $("drawer").close();
    route();
  });
  onBackdrop($("drawer"), dismissDrawer);
  onBackdrop($("ask"), function () { $("ask").dismiss(); });
  /* Esc 由页面处理，一次只关最上面一层。交给浏览器的话，连按时 Chrome 会把两层一起关掉，也不让拦，填好的内容就丢了 */
  document.addEventListener("keydown", function (e) {
    if (e.key !== "Escape" || e.isComposing) return;
    var box = $("ask");
    if (box.open) { e.preventDefault(); box.oncancel(); box.close(); }
    else if ($("drawer").open && changed($("drawer"))) { e.preventDefault(); dismissDrawer(); }
  });
  ["drawer", "ask"].forEach(function (id) { $(id).addEventListener("close", placeToasts); });
  /* 滚轮划过聚焦的数字框会悄悄改掉台数或权重，让它失焦，只滚动页面 */
  document.addEventListener("wheel", function (e) { if (e.target === document.activeElement && e.target.type === "number") e.target.blur(); }, { passive: true });
  document.addEventListener("visibilitychange", function () { if (!document.hidden) refreshNow(); });
  $("newreq").addEventListener("click", newRequest);
  $("stopall").addEventListener("click", function (e) {
    var b = e.currentTarget;
    ask({ title: "全部暂停", danger: true, confirm: "暂停所有任务", body: h("p", {}, "暂停所有进行中的任务。已经开通的实例不受影响，如需继续，请逐个恢复任务。") }).then(function (yes) {
      if (yes) act(b, api("POST", "stop-all"), function (d) { toast("已暂停 " + d.paused.length + " 个任务"); refreshNow(); });
    });
  });
  start();
})();
