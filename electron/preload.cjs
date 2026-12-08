// Runs before the page. Two parts:
//
// 1. In the page's own world (webFrame.executeJavaScript):
//    - alert/confirm/prompt would open a native dialog on the real screen and block the page: they only
//      report the text (main.cjs shows it in the bar).
//    - passkeys (WebAuthn) would open the Windows Hello dialog on the real screen: we say there are
//      none, so sign-in pages fall back to the password.
//
// 2. In this preload's isolated world (the page cannot see it): our own pickers for the controls Chromium
//    draws in a popup of their own, which never reach our frames with GPU frames: suggestions (<datalist>),
//    dates and times, colors. We stop Chromium's popup, tell the SideViewer (sendToHost) where the control
//    is and what it holds; it draws the picker over the page and sends the choice back, which we put in the
//    control with the input/change events a real choice fires. (<select> lists are drawn in the page:
//    base-select, main.cjs.)
const { webFrame, ipcRenderer } = require("electron");

webFrame.executeJavaScript(`(() => {
  const say = (kind, msg) => console.log("__tb_dialog__" + kind + ": " + String(msg ?? ""));
  window.alert = (m) => { say("alert", m); };
  window.confirm = (m) => { say("confirm", m); return true; };
  window.prompt = (m, d) => { say("prompt", m); return d ?? ""; };

  // passkeys: none here
  if (navigator.credentials) {
    const get = navigator.credentials.get.bind(navigator.credentials);
    const create = navigator.credentials.create.bind(navigator.credentials);
    const refuse = () => Promise.reject(new DOMException("No disponible", "NotAllowedError"));
    navigator.credentials.get = (o) => (o && o.publicKey ? refuse() : get(o));
    navigator.credentials.create = (o) => (o && o.publicKey ? refuse() : create(o));
  }
  if (window.PublicKeyCredential) {
    PublicKeyCredential.isConditionalMediationAvailable = () => Promise.resolve(false);
    PublicKeyCredential.isUserVerifyingPlatformAuthenticatorAvailable = () => Promise.resolve(false);
  }

})()`);

// ---- our pickers (isolated world): only with GPU frames (main.cjs); with bitmap frames Electron draws Chromium's
const PICKERS = process.argv.includes("--tb-pickers=1");
const DATE_TYPES = new Set(["date", "datetime-local", "month", "time"]);
let open = null;  // { el, kind, items?, index? } while one of ours is on screen

function kindOf(el) {
  if (!PICKERS) return null;
  if (!(el instanceof HTMLInputElement) || el.disabled || el.readOnly) return null;
  if (el.type === "color") return "color";
  if (DATE_TYPES.has(el.type)) return "date";
  if (el.list && el.list.options && el.list.options.length && /^(text|search|url|tel|email|number|)$/.test(el.type)) return "list";
  return null;
}

// where the control is, in the SideViewer's pixels (the tab fills it; page zoom = devicePixelRatio here)
function rectOf(el) {
  const r = el.getBoundingClientRect(), k = window.devicePixelRatio || 1;
  return { x: r.left * k, y: r.top * k, w: r.width * k, h: r.height * k };
}

function send(msg) { ipcRenderer.sendToHost("tb-widget", msg); }

function close() {
  if (!open) return;
  open = null;
  send({ op: "hide" });
}

// the value as a real choice leaves it: input, then change (frameworks like React see it as a change)
function setValue(el, value, change = true) {
  if (el.value === value) { if (change) el.dispatchEvent(new Event("change", { bubbles: true })); return; }
  el.value = value;
  el.dispatchEvent(new Event("input", { bubbles: true }));
  if (change) el.dispatchEvent(new Event("change", { bubbles: true }));
}

// suggestions: what the <datalist> offers for what is typed (as Chrome: contains, case aside)
function matches(el) {
  const typed = el.value.trim().toLowerCase();
  const out = [];
  for (const o of el.list.options) {
    if (o.disabled || !o.value) continue;
    const label = o.label && o.label !== o.value ? o.label : "";
    if (typed && o.value.toLowerCase() === typed) continue;
    if (!typed || o.value.toLowerCase().includes(typed) || label.toLowerCase().includes(typed)) out.push({ value: o.value, label });
    if (out.length >= 100) break;
  }
  return out;
}

function showList(el) {
  const items = matches(el);
  if (!items.length) { if (open && open.el === el) close(); return; }
  const index = open && open.el === el && open.items ? Math.min(open.index, items.length - 1) : -1;
  open = { el, kind: "list", items, index };
  send({ op: "show", kind: "list", rect: rectOf(el), items, index });
}

function showPicker(el, kind) {
  open = { el, kind };
  send({ op: "show", kind, rect: rectOf(el), type: el.type, value: el.value, min: el.min, max: el.max, step: el.step });
}

// the calendar / clock icon of a date input is at its right end (Chromium's picker indicator)
const onIndicator = (el, e) => e.clientX > el.getBoundingClientRect().right - 28;

// Chromium's own pickers open on these: stop them (capture: before the page's own handlers)
window.addEventListener("click", (e) => {
  const el = e.target, kind = kindOf(el);
  if (kind === "color" || (kind === "date" && onIndicator(el, e))) {
    e.preventDefault();
    showPicker(el, kind);
  } else if (kind === "list") showList(el);
}, true);
window.addEventListener("mousedown", (e) => {
  const el = e.target, kind = kindOf(el);
  if (kind === "date" && onIndicator(el, e)) e.preventDefault(); // the indicator reacts on press too
  if (open && el !== open.el) close();
}, true);

window.addEventListener("keydown", (e) => {
  const el = e.target, kind = kindOf(el);
  if (open && open.kind === "list" && el === open.el) {
    const n = open.items.length;
    if (e.key === "ArrowDown" || e.key === "ArrowUp") {
      e.preventDefault(); e.stopPropagation();
      open.index = e.key === "ArrowDown" ? (open.index + 1) % n : (open.index <= 0 ? n - 1 : open.index - 1);
      send({ op: "index", index: open.index });
      return;
    }
    if (e.key === "Enter" && open.index >= 0) {
      e.preventDefault(); e.stopPropagation();
      const v = open.items[open.index].value;
      close();
      setValue(el, v);
      return;
    }
    if (e.key === "Escape") { e.preventDefault(); e.stopPropagation(); close(); return; }
    return;
  }
  // the keys that open Chromium's pickers: Alt+Down / F4 (dates), Enter / Space (colors)
  if (kind === "date" && ((e.altKey && (e.key === "ArrowDown" || e.key === "ArrowUp")) || e.key === "F4")) {
    e.preventDefault(); e.stopPropagation();
    showPicker(el, "date");
  } else if (kind === "color" && (e.key === "Enter" || e.key === " ")) {
    e.preventDefault(); e.stopPropagation();
    showPicker(el, "color");
  } else if (kind === "list" && e.altKey && e.key === "ArrowDown") {
    e.preventDefault(); showList(el);
  }
}, true);

window.addEventListener("input", (e) => { if (kindOf(e.target) === "list") showList(e.target); }, true);
window.addEventListener("focusin", (e) => { if (open && e.target !== open.el) close(); }, true);
window.addEventListener("scroll", () => close(), true);
window.addEventListener("resize", () => close());
window.addEventListener("pagehide", () => close());

// from the SideViewer: a choice, a live value (colors while dragging), or closed
ipcRenderer.on("tb-widget", (_e, m) => {
  if (!open) return;
  const el = open.el;
  if (m.op === "pick") {
    const v = open.kind === "list" ? (open.items[m.index] || {}).value : m.value;
    close();
    if (typeof v === "string") setValue(el, v);
    el.focus();
  } else if (m.op === "live" && typeof m.value === "string") {
    setValue(el, m.value, false);
  } else if (m.op === "closed") {
    open = null;
    if (m.change) el.dispatchEvent(new Event("change", { bubbles: true }));
    el.focus();
  }
});
