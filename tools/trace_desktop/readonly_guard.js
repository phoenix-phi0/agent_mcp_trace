/*
 * 流程查看器（桌面程序）的只读守卫：每个页面加载后由 viewer_app.py 注入。
 *
 * 做三件事：
 *   1. 拦请求：fetch / XMLHttpRequest / 表单提交（含 form.submit()）/ navigator.sendBeacon，
 *      方法不是 GET / HEAD 的一律不发出去，页面角落提示「只读模式：不能操作」。
 *      唯一放行：登录页的 POST，地址按 trace_server.py 的登录路径（<base>/login）精确匹配——
 *      同源、路径完全相等，不放宽成别的路径。
 *   2. 藏控件：查看器、会议页里会改动东西的按钮和表单（见下面 ACTION_SELECTORS，集中管理），
 *      用样式表隐藏，再把其中的按钮 / 输入框置为 disabled；点到也拦下。
 *      页面是单页应用、会整块重画，用 MutationObserver 对新出现的节点持续生效。
 *   3. 同源链接去掉 target=_blank，让「在查看器里看」这类链接留在本窗口，不弹到外部浏览器。
 *
 * 注意：这只是客户端限制，防的是误操作，不防恶意绕过（开发者工具、直接发 HTTP 请求都能绕开）。
 * 真正的只读要靠服务器端：trace_server.py 不加 --write（带 --token 时默认只读），或以后加只读账号。
 *
 * 配置：注入前由程序设置 window.__AMV_GUARD_CFG = {origin, base, lang}
 *   origin  查看器的源，如 "https://example.com"
 *   base    查看器路径，以 / 结尾，如 "/trace/"；登录路径 = base + "login"
 *   lang    程序当前语言 zh | ja（页面自己的 localStorage ui_lang 优先）
 * 没有配置时不放行任何非 GET 请求（包括登录）。
 */
(function () {
  "use strict";
  var W = window;
  if (W.__amvReadonlyGuard) { W.__amvReadonlyGuard.apply(); return; }

  var CFG = W.__AMV_GUARD_CFG || {};

  // ---- 操作控件选择器（依据 tools/trace_view.html 和 tools/meeting_web 的实际 DOM）----
  // 改页面后对照这里；每条写清是什么。只放「会改动服务器状态」的控件，查看、展开、复制、切语言不动。
  var ACTION_SELECTORS = [
    // 查看器 tools/trace_view.html
    "#new-run",                     // 列表页「新建运行」
    "#start-panel",                 // 新建运行面板（选入口、模式、开始）
    "button[data-start]",           // 新建运行面板里的 开始 / 确认开始 / 关闭（span[data-start] 是计时器，不能动）
    "#act",                         // 「由我来做」整块：提交、执行、换卡执行、继续、中止、通过、改了再通过、打回
    "[data-act]",                   // 上面那块里的每个操作按钮（submit / exec / exec-as / resume / abort / approve / revise / reject …）
    "button[data-mode]",            // 表单 / JSON 切换（只在「由我来做」里）
    "button[data-add]",             // 表单里加一条
    "button[data-del]",             // 表单里删一条
    "[data-run-plan]",              // 分配清单：保存清单 / 暂停
    "button[data-cfg]",             // 运行配置：修改 / 保存 / 取消
    "[data-cfg-field]",             // 运行配置的输入框
    "[data-host]",                  // 实现节点的「拉取工作目录」「提交改动」（VS Code 宿主才有）
    // 会议页 tools/meeting_web
    "#nav-new",                     // 顶栏「开会」
    "#new-meeting",                 // 列表页「开会」
    "#start-form",                  // 开会表单（议题、参会人、开始）
    "#start-submit",
    "#form-area",                   // 会议室底部输入区：发言 / 回答追问 / 主持判断 / 会议结论
    "#speech-form", "#check-form", "#decision-form",
    "#speech-submit", "#check-submit", "#decision-submit", "#todo-add",
    "#handoff-area",                // 会后「交给流程」
    "#handoff", "#handoff-form", "#handoff-start"
  ];
  var SEL = ACTION_SELECTORS.join(",");
  var CONTROLS = "button,input,textarea,select";
  var MARK = "data-amv-readonly";

  var TEXT = {
    zh: { blocked: "只读模式：不能操作", badge: "只读" },
    ja: { blocked: "閲覧専用モード：操作できません", badge: "閲覧専用" }
  };
  function lang() {
    var v = null;
    try { v = W.localStorage.getItem("ui_lang"); } catch (e) { v = null; }
    if (v === "zh" || v === "ja") return v;
    return CFG.lang === "ja" ? "ja" : "zh";
  }
  function t(key) { return TEXT[lang()][key]; }

  // ---- 请求判定 ----
  function absUrl(u) {
    try { return new URL(String(u), W.document.baseURI || W.location.href); } catch (e) { return null; }
  }
  function loginAllowed(method, url) {
    if (method !== "POST" || !CFG.origin || !CFG.base) return false;
    var u = absUrl(url);
    if (!u) return false;
    return u.origin === CFG.origin && u.pathname === CFG.base + "login";
  }
  function allowed(method, url) {
    method = String(method || "GET").toUpperCase();
    if (method === "GET" || method === "HEAD") return true;
    return loginAllowed(method, url);
  }

  // ---- 角落提示 ----
  var toastTimer = null;
  function toast() {
    var d = W.document;
    if (!d || !d.body) return;
    var el = d.getElementById("amv-readonly-toast");
    if (!el) {
      el = d.createElement("div");
      el.id = "amv-readonly-toast";
      el.setAttribute("role", "alert");
      el.style.cssText = "position:fixed;right:16px;bottom:16px;z-index:2147483647;background:#b3261e;color:#fff;" +
        "padding:8px 14px;border-radius:6px;font:14px/1.5 system-ui,'Microsoft YaHei','Yu Gothic UI',sans-serif;" +
        "box-shadow:0 2px 8px rgba(0,0,0,.25);pointer-events:none";
      d.body.appendChild(el);
    }
    el.textContent = t("blocked");
    el.hidden = false;
    el.style.display = "block";
    if (toastTimer) W.clearTimeout(toastTimer);
    toastTimer = W.setTimeout(function () { el.style.display = "none"; }, 3000);
  }
  function badge() {
    var d = W.document;
    if (!d || !d.body) return;
    var el = d.getElementById("amv-readonly-badge");
    if (!el) {
      el = d.createElement("div");
      el.id = "amv-readonly-badge";
      el.style.cssText = "position:fixed;left:8px;bottom:8px;z-index:2147483646;background:rgba(60,60,60,.75);color:#fff;" +
        "padding:2px 8px;border-radius:4px;font:12px/1.6 system-ui,'Microsoft YaHei','Yu Gothic UI',sans-serif;pointer-events:none";
      d.body.appendChild(el);
    }
    el.textContent = t("badge");
  }

  function blockedError() {
    var e = new Error(t("blocked"));
    e.name = "ReadonlyError";
    return e;
  }

  // ---- 1. fetch ----
  var origFetch = W.fetch;
  if (typeof origFetch === "function") {
    W.fetch = function (input, init) {
      var method = (init && init.method) || (input && typeof input === "object" && input.method) || "GET";
      var url = input && typeof input === "object" && "url" in input ? input.url : input;
      if (!allowed(method, url)) {
        toast();
        // 回一个 403（页面按出错显示）；没有 Response 的环境直接 reject
        if (typeof W.Response === "function") {
          try {
            return Promise.resolve(new W.Response(JSON.stringify({ ok: false, error: t("blocked"), readonly: true }),
              { status: 403, headers: { "Content-Type": "application/json" } }));
          } catch (e) { /* 落到下面 */ }
        }
        return Promise.reject(blockedError());
      }
      return origFetch.apply(this, arguments);
    };
  }

  // ---- 1. XMLHttpRequest ----
  var XHR = W.XMLHttpRequest;
  if (XHR && XHR.prototype) {
    var origOpen = XHR.prototype.open, origSend = XHR.prototype.send;
    XHR.prototype.open = function (method, url) {
      this.__amvMethod = method;
      this.__amvUrl = url;
      return origOpen.apply(this, arguments);
    };
    XHR.prototype.send = function () {
      if (!allowed(this.__amvMethod, this.__amvUrl)) {
        toast();
        var x = this;
        x.__amvBlocked = true;
        W.setTimeout(function () {
          try { x.dispatchEvent(new W.Event("error")); } catch (e) { /* 忽略 */ }
          try { x.dispatchEvent(new W.Event("loadend")); } catch (e) { /* 忽略 */ }
        }, 0);
        return undefined;
      }
      return origSend.apply(this, arguments);
    };
  }

  // ---- 1. sendBeacon（总是 POST）----
  var nav = W.navigator;
  if (nav && typeof nav.sendBeacon === "function") {
    var origBeacon = nav.sendBeacon;
    try {
      nav.sendBeacon = function (url) {
        if (!allowed("POST", url)) { toast(); return false; }
        return origBeacon.apply(nav, arguments);
      };
    } catch (e) { /* 只读属性的环境里装不上就算了 */ }
  }

  // ---- 1. 表单提交 ----
  function formMethod(form) {
    var m = (form.getAttribute("method") || "GET").toUpperCase();
    return m === "DIALOG" ? "GET" : m;
  }
  function formAction(form) {
    var a = form.getAttribute("action");
    return a === null || a === "" ? W.location.href : a;
  }
  function formBlocked(form, submitter) {
    var method = formMethod(form), action = formAction(form);
    if (submitter && submitter.getAttribute) {
      if (submitter.hasAttribute("formmethod")) method = (submitter.getAttribute("formmethod") || "GET").toUpperCase();
      if (submitter.getAttribute("formaction")) action = submitter.getAttribute("formaction");
    }
    if (isAction(form) || (submitter && isAction(submitter))) return true;   // 操作表单：不管方法，一律不交
    return !allowed(method, action);
  }
  W.addEventListener("submit", function (ev) {
    var form = ev.target;
    if (!form || form.tagName !== "FORM") return;
    if (formBlocked(form, ev.submitter)) {
      ev.preventDefault();
      ev.stopImmediatePropagation();
      toast();
    }
  }, true);
  var FormProto = W.HTMLFormElement && W.HTMLFormElement.prototype;
  if (FormProto && typeof FormProto.submit === "function") {
    var origSubmit = FormProto.submit;
    FormProto.submit = function () {             // form.submit() 不触发 submit 事件，单独拦
      if (formBlocked(this, null)) { toast(); return undefined; }
      return origSubmit.apply(this, arguments);
    };
  }

  // ---- 2. 操作控件 ----
  function isAction(el) {
    try { return !!(el && el.closest && el.closest(SEL)); } catch (e) { return false; }
  }
  function installStyle() {
    var d = W.document;
    if (!d || d.getElementById("amv-readonly-style")) return;
    var st = d.createElement("style");
    st.id = "amv-readonly-style";
    st.textContent = SEL + "{display:none !important}";
    (d.head || d.documentElement).appendChild(st);
  }
  function disable(el) {
    if (!el.hasAttribute(MARK)) el.setAttribute(MARK, "1");
    if ("disabled" in el && el.matches(CONTROLS) && !el.disabled) el.disabled = true;
    if (el.getAttribute("aria-disabled") !== "true") el.setAttribute("aria-disabled", "true");
  }
  function processRoot(root) {
    if (!root || !root.querySelectorAll) return;
    var list = [];
    if (root.matches && root.matches(SEL)) list.push(root);
    var found = root.querySelectorAll(SEL);
    for (var i = 0; i < found.length; i++) list.push(found[i]);
    for (var j = 0; j < list.length; j++) {
      disable(list[j]);
      var inner = list[j].querySelectorAll(CONTROLS);
      for (var k = 0; k < inner.length; k++) disable(inner[k]);
    }
    fixLinks(root);
  }
  function fixLinks(root) {
    var links = root.querySelectorAll ? root.querySelectorAll("a[target]") : [];
    for (var i = 0; i < links.length; i++) {
      var a = links[i], u = absUrl(a.getAttribute("href") || "");
      if (u && u.origin === W.location.origin) a.removeAttribute("target");
    }
  }
  // 点到操作控件（万一样式被覆盖还看得见）也拦下
  function blockEvent(ev) {
    if (isAction(ev.target)) {
      ev.preventDefault();
      ev.stopImmediatePropagation();
      if (ev.type === "click") toast();
    }
  }
  W.addEventListener("click", blockEvent, true);
  W.addEventListener("keydown", function (ev) {
    if (ev.key === "Enter" || ev.key === " ") blockEvent(ev);
  }, true);

  var observer = null;
  function apply() {
    var d = W.document;
    if (!d || !d.documentElement) return;
    installStyle();
    processRoot(d.documentElement);
    badge();
    if (!observer && W.MutationObserver) {
      observer = new W.MutationObserver(function (records) {
        for (var i = 0; i < records.length; i++) {
          var r = records[i];
          if (r.type === "childList") {
            for (var j = 0; j < r.addedNodes.length; j++) {
              if (r.addedNodes[j].nodeType === 1) processRoot(r.addedNodes[j]);
            }
          } else if (r.type === "attributes" && r.target.nodeType === 1) {
            // 页面把按钮重新 enable（如提交后恢复）、或改了 id / class：再处理一遍
            if (isAction(r.target)) disable(r.target);
          }
        }
        installStyle();     // 有的页面会整个换 <head>
      });
      observer.observe(d.documentElement, { childList: true, subtree: true, attributes: true,
        attributeFilter: ["disabled", "id", "class", "hidden", "data-act"] });
    }
  }

  W.__amvReadonlyGuard = {
    apply: apply,
    selectors: ACTION_SELECTORS.slice(),
    allowed: allowed,
    lang: lang,
    text: TEXT
  };
  if (W.document && W.document.readyState === "loading") W.document.addEventListener("DOMContentLoaded", apply);
  else apply();
})();
