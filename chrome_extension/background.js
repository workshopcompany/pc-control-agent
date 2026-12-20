// AI PC Bridge — 크롬 확장 서비스 워커
// PC 제어 프로그램의 로컬 브리지(127.0.0.1)에 WebSocket으로 붙어
// browser_* 명령을 이 프로필의 탭에서 실행한다. 로그인 세션은 그대로다.
// 명령 실행 여부는 PC 프로그램 쪽 허용 게이트(pc_locked 등)가 먼저 결정하고,
// 이 확장은 받은 명령만 실행한다. 비밀번호 칸 입력·값 읽기는 여기서 거부한다.

// 버전은 manifest.json이 단일 출처다. 하드코딩하면 manifest만 올렸을 때
// 브리지에 옛 버전을 보고해 target_text 게이트에 막힌다 (v1.35 실기 버그).
const EXT_VERSION = chrome.runtime.getManifest().version;
const REF_TTL_MS = 90 * 1000;

let socket = null;
let socketState = { connected: false, profileLabel: null };
let reconnectTimer = null;
let heartbeatTimer = null;
// tabId -> { createdAt, owner, refs: { b1: {path, tag, name} } } (v1.36 소유자별)
const snapshotsByTab = new Map();

// ---------------------------------------------------------------------------
// 페이지 안에서 실행되는 DOM 함수 (자기완결형이어야 함 — 직렬화되어 주입됨)
// ---------------------------------------------------------------------------
function domAction(action, payload) {
  const norm = (s) => String(s || "").replace(/\s+/g, " ").trim();
  const visible = (el) => {
    if (!el || !(el instanceof Element)) return false;
    const rect = el.getBoundingClientRect();
    if (rect.width <= 0 || rect.height <= 0) return false;
    const style = getComputedStyle(el);
    return style.display !== "none" && style.visibility !== "hidden"
      && Number(style.opacity) !== 0;
  };
  const nameOf = (el) => {
    const aria = el.getAttribute && (el.getAttribute("aria-label") || "");
    if (norm(aria)) return norm(aria);
    if (el.placeholder && norm(el.placeholder)) return norm(el.placeholder);
    if ((el.tagName === "INPUT" || el.tagName === "BUTTON")
        && el.value && norm(el.value)) return norm(el.value);
    const labelled = el.id
      ? document.querySelector('label[for="' + CSS.escape(el.id) + '"]')
      : null;
    if (labelled && norm(labelled.innerText)) return norm(labelled.innerText);
    return norm(el.innerText || el.textContent || "").slice(0, 200);
  };
  const roleOf = (el) => {
    const explicit = el.getAttribute && el.getAttribute("role");
    if (explicit) return explicit.toLowerCase();
    const tag = el.tagName.toLowerCase();
    if (tag === "a") return "link";
    if (tag === "button") return "button";
    if (tag === "select") return "combobox";
    if (tag === "textarea") return "textbox";
    if (tag === "input") {
      const t = (el.type || "text").toLowerCase();
      if (["button", "submit", "reset"].includes(t)) return "button";
      if (t === "checkbox") return "checkbox";
      if (t === "radio") return "radio";
      return "textbox";
    }
    if (el.isContentEditable) return "textbox";
    return tag;
  };
  const cssPath = (el) => {
    const parts = [];
    let node = el;
    while (node && node.nodeType === 1 && node !== document.body) {
      if (node.id) {
        parts.unshift("#" + CSS.escape(node.id));
        break;
      }
      let part = node.tagName.toLowerCase();
      const parent = node.parentElement;
      if (parent) {
        const siblings = [...parent.children]
          .filter((c) => c.tagName === node.tagName);
        if (siblings.length > 1) {
          part += ":nth-of-type(" + (siblings.indexOf(node) + 1) + ")";
        }
      }
      parts.unshift(part);
      node = parent;
    }
    return parts.join(" > ");
  };
  const INTERACTIVE = "a[href], button, input, textarea, select, summary, "
    + "[role='button'], [role='link'], [role='textbox'], [role='checkbox'], "
    + "[role='radio'], [role='tab'], [role='menuitem'], [contenteditable='true']";
  const describe = (el) => {
    const rect = el.getBoundingClientRect();
    const out = {
      tag: el.tagName.toLowerCase(),
      role: roleOf(el),
      name: nameOf(el).slice(0, 200),
      center: [Math.round(rect.left + rect.width / 2),
               Math.round(rect.top + rect.height / 2)],
    };
    if (el.tagName === "INPUT") out.type = (el.type || "text").toLowerCase();
    if (el.disabled) out.disabled = true;
    if (el.checked !== undefined && (el.type === "checkbox" || el.type === "radio")) {
      out.checked = Boolean(el.checked);
    }
    if (el.tagName === "A" && el.href) out.href = String(el.href).slice(0, 500);
    if ("value" in el && el.tagName !== "BUTTON") {
      out.value = (el.type === "password")
        ? "(비밀번호 — 읽지 않음)"
        : String(el.value || "").slice(0, 500);
    }
    return out;
  };
  const err = (code, message, extra) =>
    Object.assign({ ok: false, error: { code, message } }, extra || {});

  const findCandidates = (target) => {
    if (target.path) {
      let el = null;
      try { el = document.querySelector(target.path); } catch (e) { el = null; }
      if (!el) return { error: err("BROWSER_REF_STALE",
        "스냅샷 이후 화면이 바뀌어 요소를 찾지 못했습니다. browser_snapshot 을 다시 찍으세요.") };
      if (target.expectTag && el.tagName.toLowerCase() !== target.expectTag) {
        return { error: err("BROWSER_REF_STALE",
          "스냅샷 위치의 요소가 바뀌었습니다. browser_snapshot 을 다시 찍으세요.") };
      }
      return { elements: [el] };
    }
    if (target.selector) {
      let found;
      try { found = [...document.querySelectorAll(target.selector)]; }
      catch (e) {
        return { error: err("UNKNOWN_COMMAND",
          "selector 형식이 잘못됐습니다: " + target.selector) };
      }
      return { elements: found.filter(visible) };
    }
    if (target.text) {
      const want = norm(target.text).toLowerCase();
      let pool = [...document.querySelectorAll(INTERACTIVE)].filter(visible);
      if (target.role) pool = pool.filter((el) => roleOf(el) === target.role);
      const exact = pool.filter((el) => nameOf(el).toLowerCase() === want);
      if (exact.length) return { elements: exact };
      const partial = pool.filter(
        (el) => nameOf(el).toLowerCase().includes(want));
      return { elements: partial };
    }
    return { error: err("UNKNOWN_COMMAND", "대상이 지정되지 않았습니다.") };
  };
  const pickOne = (target) => {
    const found = findCandidates(target);
    if (found.error) return found;
    const elements = found.elements;
    if (!elements.length) {
      return { error: err("BROWSER_ELEMENT_NOT_FOUND",
        "조건에 맞는 보이는 요소를 찾지 못했습니다. browser_snapshot 으로 확인하세요.") };
    }
    if (target.nth !== undefined && target.nth !== null) {
      if (target.nth >= elements.length) {
        return { error: err("BROWSER_ELEMENT_NOT_FOUND",
          "nth=" + target.nth + " 인데 후보가 " + elements.length + "개뿐입니다.") };
      }
      return { element: elements[target.nth], count: elements.length };
    }
    if (elements.length > 1) {
      return { error: err("BROWSER_ELEMENT_AMBIGUOUS",
        "조건에 맞는 요소가 " + elements.length + "개입니다. 임의로 고르지 않습니다. "
        + "ref 나 nth, 더 구체적인 selector/text 로 좁히세요.",
        { candidates: elements.slice(0, 20).map(describe) }) };
    }
    return { element: elements[0], count: 1 };
  };

  if (action === "snapshot") {
    let pool = [...document.querySelectorAll(INTERACTIVE)].filter(visible);
    if (payload.name_contains) {
      const needle = norm(payload.name_contains).toLowerCase();
      pool = pool.filter((el) => nameOf(el).toLowerCase().includes(needle));
    }
    const total = pool.length;
    const limited = pool.slice(0, payload.limit || 150);
    const elements = limited.map((el, i) => Object.assign(
      { ref: "b" + (i + 1) }, describe(el)));
    const refs = {};
    limited.forEach((el, i) => {
      refs["b" + (i + 1)] = {
        path: cssPath(el), tag: el.tagName.toLowerCase(), name: nameOf(el),
      };
    });
    return { ok: true, data: {
      title: document.title, url: location.href,
      elements, total_elements: total, returned: elements.length,
      truncated: total > elements.length, refs,
      ref_ttl_seconds: 90,
    } };
  }

  if (action === "read") {
    if (payload.selector) {
      const picked = pickOne({ selector: payload.selector });
      if (picked.error) return picked.error;
      const el = picked.element;
      const value = (el.type === "password")
        ? "(비밀번호 — 읽지 않음)"
        : ("value" in el && el.tagName !== "BUTTON"
            ? String(el.value || "") : "");
      return { ok: true, data: {
        title: document.title, url: location.href,
        element: describe(el),
        text: norm(el.innerText || el.textContent || "")
          .slice(0, payload.max_chars || 8000),
        value: value.slice(0, 2000),
      } };
    }
    const full = document.body ? (document.body.innerText || "") : "";
    if (payload.text_contains) {
      const idx = full.toLowerCase()
        .indexOf(String(payload.text_contains).toLowerCase());
      if (idx < 0) {
        return err("BROWSER_ELEMENT_NOT_FOUND",
          "페이지에서 해당 텍스트를 찾지 못했습니다: " + payload.text_contains);
      }
      const start = Math.max(0, idx - 500);
      return { ok: true, data: {
        title: document.title, url: location.href, found_at: idx,
        text: full.slice(start, start + (payload.max_chars || 8000)),
      } };
    }
    return { ok: true, data: {
      title: document.title, url: location.href,
      text: full.slice(0, payload.max_chars || 8000),
      total_chars: full.length,
      truncated: full.length > (payload.max_chars || 8000),
    } };
  }

  if (action === "check") {
    // browser_wait_for 폴링용. 조건 하나라도 맞으면 found.
    if (payload.url_contains
        && location.href.includes(payload.url_contains)) {
      return { ok: true, data: { found: true, matched: "url_contains",
                                 url: location.href, title: document.title } };
    }
    if (payload.selector) {
      let found = [];
      try {
        found = [...document.querySelectorAll(payload.selector)]
          .filter(visible);
      } catch (e) {
        return err("UNKNOWN_COMMAND",
          "selector 형식이 잘못됐습니다: " + payload.selector);
      }
      if (found.length) {
        return { ok: true, data: { found: true, matched: "selector",
          element: describe(found[0]), url: location.href,
          title: document.title } };
      }
    }
    if (payload.text_contains) {
      const full = document.body ? (document.body.innerText || "") : "";
      if (full.toLowerCase()
          .includes(String(payload.text_contains).toLowerCase())) {
        return { ok: true, data: { found: true, matched: "text_contains",
                                   url: location.href,
                                   title: document.title } };
      }
    }
    return { ok: true, data: { found: false, url: location.href,
                               title: document.title } };
  }

  if (action === "click") {
    const picked = pickOne(payload);
    if (picked.error) return picked.error;
    const el = picked.element;
    if (el.disabled) {
      return err("BROWSER_ELEMENT_NOT_FOUND",
        "요소가 비활성(disabled) 상태라 클릭하지 않았습니다: " + nameOf(el));
    }
    el.scrollIntoView({ block: "center", inline: "center" });
    const before = describe(el);
    // 실제 포커스를 가져가지 않는다. DOM 클릭만 보낸다(v1.36).
    el.click();
    return { ok: true, data: {
      clicked: before.name, element: before,
      url_before: location.href, title: document.title,
      note: "DOM 클릭입니다. 사이트가 반응하지 않으면 ui_click_at 으로 폴백하세요.",
    } };
  }

  if (action === "type") {
    // v1.35: 대상 이름(target_text)과 입력값(input_text)을 분리한다.
    // 구프로그램 호환: 둘 다 없으면 text가 대상이자 입력값이다.
    const picked = pickOne({
      path: payload.path, selector: payload.selector,
      text: payload.target_text || payload.text,
      role: payload.role, nth: payload.nth,
    });
    if (picked.error) return picked.error;
    const el = picked.element;
    const type = (el.type || "").toLowerCase();
    if (type === "password" || type === "file" || type === "hidden") {
      return err("BLOCKED_SENSITIVE",
        "비밀번호/파일/숨김 입력칸에는 입력하지 않습니다.");
    }
    el.scrollIntoView({ block: "center", inline: "center" });
    const text = String(payload.input_text ?? payload.text ?? "");
    if (el.isContentEditable) {
      // contentEditable은 선택 영역이 필요해 이 탭 안에서만 포커스한다.
      // 탭 자체가 에이전트 소유라 Owner/다른 에이전트 탭과 섞이지 않는다.
      if (el.focus) el.focus({ preventScroll: true });
      if (!payload.append) {
        document.execCommand("selectAll", false, null);
      }
      document.execCommand("insertText", false, text);
    } else if ("value" in el) {
      const next = payload.append ? String(el.value || "") + text : text;
      const proto = el.tagName === "TEXTAREA"
        ? HTMLTextAreaElement.prototype : HTMLInputElement.prototype;
      const setter = Object.getOwnPropertyDescriptor(proto, "value");
      if (setter && setter.set) setter.set.call(el, next);
      else el.value = next;
      el.dispatchEvent(new InputEvent("input",
        { bubbles: true, inputType: "insertText", data: text }));
      el.dispatchEvent(new Event("change", { bubbles: true }));
    } else {
      return err("BROWSER_ELEMENT_NOT_FOUND",
        "입력할 수 있는 요소가 아닙니다: " + nameOf(el));
    }
    const after = el.isContentEditable
      ? norm(el.innerText || "") : String(el.value || "");
    return { ok: true, data: {
      typed_into: nameOf(el), element: describe(el),
      value_after: after.slice(0, 500),
      verified: payload.append ? after.includes(text) : after === text
        || norm(after) === norm(text),
      url: location.href, title: document.title,
    } };
  }

  if (action === "scroll") {
    const amount = payload.amount || 600;
    const dir = payload.direction || "down";
    if (payload.selector) {
      const picked = pickOne({ selector: payload.selector });
      if (picked.error) return picked.error;
      picked.element.scrollIntoView({ block: "center" });
      return { ok: true, data: { scrolled_to: describe(picked.element),
                                 url: location.href } };
    }
    const dx = dir === "left" ? -amount : dir === "right" ? amount : 0;
    const dy = dir === "up" ? -amount : dir === "down" ? amount : 0;
    window.scrollBy(dx, dy);
    return { ok: true, data: {
      scroll_x: window.scrollX, scroll_y: window.scrollY,
      url: location.href, title: document.title } };
  }

  return err("UNKNOWN_COMMAND", "알 수 없는 DOM 동작: " + action);
}

// ---------------------------------------------------------------------------
// 탭 해석·명령 처리
// ---------------------------------------------------------------------------
function bridgeError(code, message, extra) {
  return Object.assign({ ok: false, error: { code, message } }, extra || {});
}

async function resolveTab(args) {
  if (args.tab_id !== undefined && args.tab_id !== null) {
    try {
      return await chrome.tabs.get(args.tab_id);
    } catch (e) {
      throw bridgeError("BROWSER_TAB_NOT_FOUND",
        "탭 " + args.tab_id + " 을(를) 찾지 못했습니다. browser_tabs 로 확인하세요.");
    }
  }
  // v1.36: 활성 탭 폴백 금지. 그 탭은 Owner가 쓰는 탭일 수 있다.
  throw bridgeError("BROWSER_TAB_NOT_CLAIMED",
    "내 소유 탭이 지정되지 않았습니다. browser_select_tab으로 내 탭을 "
    + "고정하거나 browser_new_tab으로 새 탭을 여세요.");
}

function ensureInjectable(tab) {
  const url = tab.url || "";
  if (!/^https?:\/\//.test(url)) {
    throw bridgeError("BROWSER_BRIDGE_ERROR",
      "이 페이지에서는 DOM을 읽을 수 없습니다: " + url.slice(0, 120)
      + " (chrome:// 내부 페이지 등). ui_* 로 폴백하세요.");
  }
}

async function runDom(tab, action, payload) {
  ensureInjectable(tab);
  const results = await chrome.scripting.executeScript({
    target: { tabId: tab.id },
    func: domAction,
    args: [action, payload],
  });
  const result = results && results[0] && results[0].result;
  if (!result) {
    throw bridgeError("BROWSER_BRIDGE_ERROR",
      "페이지 스크립트 실행 결과가 없습니다. 페이지가 이동 중일 수 있습니다.");
  }
  if (!result.ok) throw result;
  return result.data;
}

function waitTabComplete(tabId, timeoutMs) {
  return new Promise((resolve) => {
    const deadline = Date.now() + timeoutMs;
    const check = async () => {
      try {
        const tab = await chrome.tabs.get(tabId);
        if (tab.status === "complete" || Date.now() > deadline) {
          resolve(tab);
          return;
        }
      } catch (e) {
        resolve(null);
        return;
      }
      setTimeout(check, 300);
    };
    check();
  });
}

function targetPayload(tab, args) {
  if (args.ref) {
    const snap = snapshotsByTab.get(tab.id);
    if (snap && snap.owner && args._sender && snap.owner !== args._sender) {
      throw bridgeError("BROWSER_TAB_OWNED",
        "이 스냅샷 ref는 " + snap.owner + "의 것입니다. 자기 탭에서 "
        + "browser_snapshot을 다시 찍으세요.");
    }
    if (!snap || Date.now() - snap.createdAt > REF_TTL_MS) {
      throw bridgeError("BROWSER_REF_STALE",
        "ref 가 만료됐습니다(90초). browser_snapshot 을 다시 찍으세요.");
    }
    const entry = snap.refs[args.ref];
    if (!entry) {
      throw bridgeError("BROWSER_REF_STALE",
        "ref " + args.ref + " 가 이 탭 스냅샷에 없습니다. 다시 찍으세요.");
    }
    return { path: entry.path, expectTag: entry.tag };
  }
  const payload = {};
  if (args.selector) payload.selector = args.selector;
  if (args.target_text) payload.target_text = args.target_text;
  if (args.text) payload.text = args.text;
  if (args.role) payload.role = args.role;
  if (args.nth !== undefined) payload.nth = args.nth;
  return payload;
}

async function handleCommand(command, args) {
  args = args || {};
  switch (command) {
    case "browser_tabs": {
      const tabs = await chrome.tabs.query({});
      return { tabs: tabs.map((t) => ({
        tab_id: t.id, title: t.title || "", url: t.url || "",
        active: Boolean(t.active), window_id: t.windowId,
      })), count: tabs.length };
    }
    case "browser_select_tab": {
      let tab = null;
      if (args.tab_id !== undefined && args.tab_id !== null) {
        tab = await resolveTab(args);
      } else {
        const tabs = await chrome.tabs.query({});
        const matches = tabs.filter((t) => {
          if (args.title_contains
              && !(t.title || "").toLowerCase()
                .includes(String(args.title_contains).toLowerCase())) {
            return false;
          }
          if (args.url_contains
              && !(t.url || "").includes(String(args.url_contains))) {
            return false;
          }
          return true;
        });
        if (!matches.length) {
          throw bridgeError("BROWSER_TAB_NOT_FOUND",
            "조건에 맞는 탭이 없습니다. browser_tabs 로 확인하세요.");
        }
        if (matches.length > 1) {
          throw bridgeError("BROWSER_TAB_AMBIGUOUS",
            "조건에 맞는 탭이 " + matches.length + "개입니다. tab_id 로 지정하세요.",
            { candidates: matches.slice(0, 20).map((t) => ({
              tab_id: t.id, title: t.title || "", url: t.url || "" })) });
        }
        tab = matches[0];
      }
      // v1.36: activate 요청이 있어도 실제 포커스를 가져가지 않는다.
      return { tab_id: tab.id, title: tab.title || "", url: tab.url || "",
               activated: false,
               note: "내 탭으로 배타 고정했습니다. 실제 포커스는 가져가지 "
                 + "않았고, 이후 탭 지정 없는 browser_* 는 이 탭으로만 갑니다." };
    }
    case "browser_new_tab": {
      const tab = await chrome.tabs.create(
        { url: args.url || "about:blank", active: false });
      const done = await waitTabComplete(tab.id, 15000);
      const finalTab = done || tab;
      return { tab_id: finalTab.id, title: finalTab.title || "",
               url: finalTab.url || args.url || "about:blank",
               note: "새 탭을 열고 내 탭으로 고정했습니다(포커스는 가져오지 않음)." };
    }
    case "browser_navigate": {
      const tab = await resolveTab(args);
      await chrome.tabs.update(tab.id, { url: args.url });
      const done = await waitTabComplete(tab.id, 30000);
      return { tab_id: tab.id, title: (done && done.title) || "",
               url: (done && done.url) || args.url,
               load_complete: Boolean(done && done.status === "complete") };
    }
    case "browser_close_tab": {
      const tab = await resolveTab(args);
      await chrome.tabs.remove(tab.id);
      snapshotsByTab.delete(tab.id);
      return { closed_tab_id: tab.id, title: tab.title || "",
               url: tab.url || "" };
    }
    case "browser_snapshot": {
      const tab = await resolveTab(args);
      const data = await runDom(tab, "snapshot", {
        limit: args.limit || 150, name_contains: args.name_contains || null,
      });
      snapshotsByTab.set(tab.id,
        { createdAt: Date.now(), owner: args._sender || null,
          refs: data.refs || {} });
      delete data.refs;
      data.tab_id = tab.id;
      return data;
    }
    case "browser_read": {
      const tab = await resolveTab(args);
      const data = await runDom(tab, "read", {
        selector: args.selector || null,
        text_contains: args.text_contains || null,
        max_chars: args.max_chars || 8000,
      });
      data.tab_id = tab.id;
      return data;
    }
    case "browser_wait_for": {
      const tab = await resolveTab(args);
      const timeoutMs = Math.round((args.timeout_seconds || 10) * 1000);
      const deadline = Date.now() + timeoutMs;
      for (;;) {
        const data = await runDom(tab, "check", {
          selector: args.selector || null,
          text_contains: args.text_contains || null,
          url_contains: args.url_contains || null,
        });
        if (data.found) {
          data.tab_id = tab.id;
          data.waited_ms = timeoutMs - Math.max(0, deadline - Date.now());
          return data;
        }
        if (Date.now() >= deadline) {
          throw bridgeError("BROWSER_TIMEOUT",
            "제한 시간 안에 조건이 맞지 않았습니다. browser_snapshot 으로 상태를 확인하세요.");
        }
        await new Promise((r) => setTimeout(r, 300));
      }
    }
    case "browser_click": {
      const tab = await resolveTab(args);
      const data = await runDom(tab, "click", targetPayload(tab, args));
      await new Promise((r) => setTimeout(r, 400));
      try {
        const after = await chrome.tabs.get(tab.id);
        data.url_after = after.url || "";
        data.title_after = after.title || "";
      } catch (e) { /* 탭이 닫혔을 수 있음 */ }
      data.tab_id = tab.id;
      return data;
    }
    case "browser_type": {
      const tab = await resolveTab(args);
      const payload = targetPayload(tab, args);
      payload.input_text = args.input_text ?? args.text ?? "";
      payload.text = payload.input_text;
      payload.append = Boolean(args.append);
      const data = await runDom(tab, "type", payload);
      data.tab_id = tab.id;
      return data;
    }
    case "browser_scroll": {
      const tab = await resolveTab(args);
      const data = await runDom(tab, "scroll", {
        direction: args.direction || "down",
        amount: args.amount || 600,
        selector: args.selector || null,
      });
      data.tab_id = tab.id;
      return data;
    }
    default:
      throw bridgeError("UNKNOWN_COMMAND", "확장이 모르는 동사: " + command);
  }
}

// ---------------------------------------------------------------------------
// WebSocket 연결 관리
// ---------------------------------------------------------------------------
async function connect() {
  const stored = await chrome.storage.local.get(
    ["token", "profileLabel", "port"]);
  const token = String(stored.token || "").trim();
  const label = String(stored.profileLabel || "").trim();
  const port = Number(stored.port) || 18767;
  socketState.profileLabel = label || null;
  if (!token) {
    socketState.connected = false;
    return;
  }
  if (socket && (socket.readyState === WebSocket.OPEN
      || socket.readyState === WebSocket.CONNECTING)) {
    return;
  }
  const url = "ws://127.0.0.1:" + port + "/bridge?token="
    + encodeURIComponent(token);
  socket = new WebSocket(url);
  socket.onopen = () => {
    socketState.connected = true;
    socket.send(JSON.stringify({
      type: "hello", profile_label: label || "default",
      extension_version: EXT_VERSION,
    }));
    clearInterval(heartbeatTimer);
    heartbeatTimer = setInterval(() => {
      if (socket && socket.readyState === WebSocket.OPEN) {
        socket.send(JSON.stringify({ type: "ping" }));
      }
    }, 20000);
  };
  socket.onmessage = async (event) => {
    let message;
    try { message = JSON.parse(event.data); } catch (e) { return; }
    if (message.type !== "command") return;
    let reply;
    try {
      const data = await handleCommand(message.command, message.args);
      reply = { type: "result", id: message.id, ok: true, data };
    } catch (e) {
      if (e && e.ok === false && e.error) {
        reply = Object.assign({ type: "result", id: message.id }, e);
      } else {
        reply = { type: "result", id: message.id, ok: false,
          error: { code: "BROWSER_BRIDGE_ERROR",
                   message: String((e && e.message) || e) } };
      }
    }
    if (socket && socket.readyState === WebSocket.OPEN) {
      socket.send(JSON.stringify(reply));
    }
  };
  socket.onclose = () => {
    socketState.connected = false;
    clearInterval(heartbeatTimer);
    clearTimeout(reconnectTimer);
    reconnectTimer = setTimeout(connect, 5000);
  };
  socket.onerror = () => {
    try { socket.close(); } catch (e) { /* 무시 */ }
  };
}

chrome.runtime.onInstalled.addListener(connect);
chrome.runtime.onStartup.addListener(connect);
chrome.storage.onChanged.addListener(() => {
  if (socket) { try { socket.close(); } catch (e) { /* 무시 */ } }
  socket = null;
  connect();
});
chrome.alarms.create("bridge-keepalive", { periodInMinutes: 1 });
chrome.alarms.onAlarm.addListener((alarm) => {
  if (alarm.name === "bridge-keepalive") connect();
});
chrome.runtime.onMessage.addListener((message, _sender, sendResponse) => {
  if (message.type === "bridge-status") {
    sendResponse({ connected: socketState.connected,
                   profileLabel: socketState.profileLabel });
    return false;
  }
  if (message.type === "bridge-reconnect") {
    if (socket) { try { socket.close(); } catch (e) { /* 무시 */ } }
    socket = null;
    connect().then(() => sendResponse({ ok: true }));
    return true;
  }
  return false;
});
connect();
