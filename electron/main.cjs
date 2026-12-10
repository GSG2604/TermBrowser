// TermBrowser page engine, one offscreen window (no window is ever shown): sideviewer.html, Writeboard's
// Navegador component (SideViewer) as it is, with a <webview> per tab and the handle and panel over them.
// Chromium composes the whole picture (the panel's backdrop-filter included) and we send it to Python,
// which only converts it to text.
// Talks to termbrowser.py over a local TCP socket:
//   to Python:   [u32 length][u8 type][payload]
//                "J" = JSON event
//                "F" = frame: 6 x int32 (fullW, fullH, x, y, w, h) + 2 x float64 (paint, ready: seconds on
//                      the QueryPerformanceCounter clock, the same as Python's perf_counter) + BGRA rows of
//                      the dirty rectangle
//                "T" = frame as a shared texture: 6 x int32 (fullW, fullH, x, y, w, h) + 2 x float64 (paint,
//                      ready) + uint32 id + uint64 NT handle (valid in this process: Python duplicates it);
//                      Python sends {"cmd": "release", "id"} once the picture is safe in its own copy
//   from Python: JSON commands, one per line
// Input: all to the host page; Chromium sends it on to the handle, the panel or the tab under it.
// (The two-window version, tabs plus a transparent layer composed by Python, is in git history.)
const { app, BrowserWindow, ipcMain, webContents } = require("electron");
const fs = require("fs");
const net = require("net");
const path = require("path");

function arg(name, fallback = "") {
  const a = process.argv.find((x) => x.startsWith(`--tb-${name}=`));
  return a ? a.slice(name.length + 6) : fallback;
}

const PORT = Number(arg("port"));
const TOKEN = arg("token");
const PROFILE = arg("profile");
const START_URL = arg("url", ""); // empty: the tabs of last time
// frames as GPU shared textures ("T"), not bitmaps ("F"): Chromium renders on the high-performance card and
// Python converts there too, with no trip through the CPU (TermRender's SharedTexture)
const GPU_FRAMES = arg("gputex", "") === "1";
const STATE_FILE = PROFILE ? path.join(PROFILE, "tabs.json") : "";

if (PROFILE) app.setPath("userData", PROFILE);
app.commandLine.appendSwitch("autoplay-policy", "no-user-gesture-required");
app.commandLine.appendSwitch("lang", "es-ES");
app.commandLine.appendSwitch("force-device-scale-factor", "1"); // frames at exactly the viewport size
app.commandLine.appendSwitch("hide-scrollbars"); // as the Edge engine had: scrolling is ours (wheel), bars only take room
if (GPU_FRAMES) app.commandLine.appendSwitch("force_high_performance_gpu");
// One coherent Chrome (identity.cjs): reduced user agents, Google Chrome in the client hints, a real
// Android phone in mobile tabs. The fallback covers our own page and the first moment of a tab.
const identity = require("./identity.cjs");
const { UA_DESKTOP, UA_MOBILE } = identity;
app.userAgentFallback = UA_DESKTOP;
// Plan B for Google's sign-in, off: pass as Firefox there. With the coherent Chrome above it should not be
// needed, and Firefox on a Chrome TLS fingerprint is itself a mismatch Google can see.
const GOOGLE_AS_FIREFOX = false;
const UA_FIREFOX = "Mozilla/5.0 (Windows NT 10.0; Win64; x64; rv:146.0) Gecko/20100101 Firefox/146.0";
const isGoogleSignIn = (url) => GOOGLE_AS_FIREFOX && /^https:\/\/accounts\.google\.com\//.test(url || "");

let sock = null;
let size = { w: 1280, h: 720 };
let host = null;          // the one offscreen window: sideviewer.html with a <webview> per tab
let hostReady = false;
let guestId = null;       // webContents id of the active tab's <webview>
let overlayOpen = false;  // the SideViewer panel is open: all input goes to the host page
let handleRect = null;    // where the handle is (window pixels)
let widgetRect = null;    // one of our pickers (suggestions, dates, colors) is open there
let widgetModal = false;  // it takes the keys too (dates, colors)
let tabCount = -1;

function loadState() {
  try { return JSON.parse(fs.readFileSync(STATE_FILE, "utf8")); } catch { return null; } // first run
}

let saveTimer = null;
function saveState(s) {
  clearTimeout(saveTimer);
  saveTimer = setTimeout(() => { if (STATE_FILE) fs.writeFile(STATE_FILE, JSON.stringify(s, null, 2), () => {}); }, 300);
}

// ---- socket
function send(type, payload) {
  if (!sock || sock.destroyed) return;
  const head = Buffer.alloc(5);
  head.writeUInt32LE(payload.length + 1, 0);
  head.writeUInt8(type.charCodeAt(0), 4);
  sock.write(head);
  sock.write(payload);
}

function event(obj) {
  send("J", Buffer.from(JSON.stringify(obj), "utf8"));
}

const MAX_QUEUED = 32 * 1024 * 1024;
let needFull = true; // a skipped frame leaves holes in Python's copy: the next goes whole

// QueryPerformanceCounter seconds (libuv's hrtime on Windows): comparable with Python's time.perf_counter()
const qpc = () => Number(process.hrtime.bigint()) / 1e9;

function sendFrame(dirty, image) {
  // A bitmap ("F", when frames are not shared textures): only the changed rectangle is copied out of
  // Chromium (crop), and header and rows go to the socket as they are (no concat).
  const tPaint = qpc();
  const { width: fw, height: fh } = image.getSize();
  if (!fw || !fh) return;
  if (sock && sock.writableLength > MAX_QUEUED) { needFull = true; return; } // Python is behind
  let { x, y, width: w, height: h } = needFull ? { x: 0, y: 0, width: fw, height: fh } : dirty;
  x = Math.max(0, Math.min(x, fw)); y = Math.max(0, Math.min(y, fh));
  w = Math.max(0, Math.min(w, fw - x)); h = Math.max(0, Math.min(h, fh - y));
  if (!w || !h) return;
  const rows = x === 0 && y === 0 && w === fw && h === fh ? image.toBitmap() : image.crop({ x, y, width: w, height: h }).toBitmap();
  if (rows.length !== w * h * 4) { needFull = true; return; } // unexpected size: next one whole
  needFull = false;
  if (!sock || sock.destroyed) return;
  const head = Buffer.alloc(5 + 40);
  head.writeUInt32LE(1 + 40 + rows.length, 0);
  head.writeUInt8("F".charCodeAt(0), 4);
  [fw, fh, x, y, w, h].forEach((v, i) => head.writeInt32LE(v, 5 + i * 4));
  head.writeDoubleLE(tPaint, 29);
  head.writeDoubleLE(qpc(), 37);
  sock.write(head);
  sock.write(rows);
}

// ---- shared textures we lent to Python
const lent = new Map(); // id -> texture
let nextId = 1;

function sendTexture(texture, dirty) {
  const tPaint = qpc();
  const ti = texture.textureInfo;
  // a popup (a <select> list, date picker, suggestions) comes as its own small texture with no position:
  // taken as the page, it filled the whole screen and moved the clicks. Selects are drawn in the page
  // (base-select, see the webviews); the other popups are not shown for now.
  if (ti.widgetType === "popup") { texture.release(); return; }
  const h = ti.handle && ti.handle.ntHandle;
  if (!h || !sock || sock.destroyed) { texture.release(); return; }
  const id = nextId++;
  lent.set(id, texture);
  // Python takes only the newest and gives the rest back at once; if it is stuck, do not starve Chromium
  if (lent.size > 6) {
    const [oldId, oldTex] = lent.entries().next().value;
    lent.delete(oldId);
    oldTex.release();
  }
  const { width: fw, height: fh } = ti.codedSize;
  const r = dirty || { x: 0, y: 0, width: fw, height: fh };
  const head = Buffer.alloc(5 + 52);
  head.writeUInt32LE(1 + 52, 0);
  head.writeUInt8("T".charCodeAt(0), 4);
  [fw, fh, r.x, r.y, r.width, r.height].forEach((v, i) => head.writeInt32LE(v | 0, 5 + i * 4));
  head.writeDoubleLE(tPaint, 29);
  head.writeDoubleLE(qpc(), 37);
  head.writeUInt32LE(id, 45);
  h.copy(head, 49, 0, 8);
  sock.write(head);
}

function giveBack(id) {
  const t = lent.get(id);
  if (t) { lent.delete(id); t.release(); }
}

// ---- permissions
// Electron grants every permission by default (camera, microphone, location, notifications...) with no
// question. Here the pages ask, as in Chrome: the SideViewer shows Permitir / Denegar and the answer holds
// for that site until Electron closes. Granted without asking: what Chrome also grants without asking.
const ALWAYS = new Set(["fullscreen", "mediaKeySystem", "clipboard-sanitized-write", "background-sync"]);
const decided = new Map();   // "origin|permission|media" -> true / false (this run only)
const asking = new Map();    // id -> { key, callbacks }
let askSeq = 0;
const originOf = (u) => { try { return new URL(u).origin; } catch { return String(u || ""); } };

function setupPermissions(ses) {
  ses.setPermissionRequestHandler((wc, permission, cb, details) => {
    if (ALWAYS.has(permission)) return cb(true);
    if (!wc || wc.getType() !== "webview" || !hostReady) return cb(false); // our own page asks for nothing
    const origin = originOf(details.requestingUrl || wc.getURL());
    const media = (details.mediaTypes || []).slice().sort().join(",");
    const key = `${origin}|${permission}|${media}`;
    if (decided.has(key)) return cb(decided.get(key));
    for (const a of asking.values()) if (a.key === key) { a.callbacks.push(cb); return; } // already on screen
    const id = ++askSeq;
    asking.set(id, { key, callbacks: [cb] });
    hostCmd({ cmd: "permission", id, origin, permission, media: details.mediaTypes || [],
              external: details.externalURL || "" });
  });
  // what pages read without asking (navigator.permissions.query, Notification.permission, device labels)
  ses.setPermissionCheckHandler((wc, permission, origin) => {
    if (ALWAYS.has(permission)) return true;
    const o = originOf(origin);
    for (const [k, v] of decided) if (v && k.startsWith(`${o}|${permission}|`)) return true;
    return false;
  });
  ses.setDevicePermissionHandler(() => false); // USB, HID, serial: never
}

function answerPermission(id, allow) {
  const a = asking.get(id);
  if (!a) return;
  asking.delete(id);
  decided.set(a.key, allow);
  for (const cb of a.callbacks) cb(allow);
}

// ---- the window
// The component was made for a ~420x640 note; the page here is usually 1280-1920 px wide, so handle and
// panel are scaled with it (--sv-zoom in the page; the tabs themselves are not zoomed).
const uiZoom = () => Math.max(1, Math.min(4, Math.min(size.w, size.h) / 640));

function hostCmd(c) { if (host && hostReady) host.webContents.send("cmd", c); }
function focusWc(wc) { if (wc && !wc.isDestroyed() && !wc.isFocused()) wc.focus(); }
const guest = () => { const wc = guestId != null && webContents.fromId(guestId); return wc && !wc.isDestroyed() ? wc : null; };

function info(wc) {
  if (!wc) { event({ ev: "info", url: "", title: "", loading: false }); return; }
  event({ ev: "info", url: wc.getURL(), title: wc.getTitle(), loading: wc.isLoading() });
}

function createHost(startUrl) {
  host = new BrowserWindow({
    show: false, width: size.w, height: size.h, useContentSize: true, frame: false, backgroundColor: "#000000",
    webPreferences: {
      offscreen: GPU_FRAMES ? { useSharedTexture: true } : true,
      contextIsolation: true, nodeIntegration: false, sandbox: true, backgroundThrottling: false,
      webviewTag: true, preload: path.join(__dirname, "host-preload.cjs"),
    },
  });
  // a page leaving fullscreen (YouTube's F) shows our window on Electron 45 ("No content under offscreen
  // mode"), with no "show" event: hidden again. Undoing the native fullscreen on entry instead made the
  // tab's renderer crash on exit.
  const keepHidden = () => { if (host && !host.isDestroyed() && host.isVisible()) host.hide(); };
  for (const ev of ["enter-html-full-screen", "leave-html-full-screen", "enter-full-screen", "leave-full-screen"])
    host.on(ev, () => setImmediate(keepHidden));
  const wc = host.webContents;
  wc.setFrameRate(60);
  wc.on("paint", (e, dirty, image) => {
    if (e.texture) sendTexture(e.texture, dirty);
    else sendFrame(dirty, image);
  });
  // every tab gets our preload (alerts to the bar, no passkeys) and nothing else from the page
  wc.on("will-attach-webview", (_e, webPreferences, params) => {
    delete webPreferences.preloadURL;
    webPreferences.preload = path.join(__dirname, "preload.cjs");
    webPreferences.contextIsolation = true;
    webPreferences.nodeIntegration = false;
    webPreferences.sandbox = true; // a page that breaks Chromium stays in its sandbox
    webPreferences.backgroundThrottling = false;
    // our pickers only where Chromium's popups never reach the frames (with bitmap frames Electron draws them)
    webPreferences.additionalArguments = GPU_FRAMES ? ["--tb-pickers=1"] : [];
    if (params.src && !/^(https?|about|data|file):/i.test(params.src)) params.src = "about:blank";
  });
  wc.on("did-attach-webview", (_e, guestWc) => identity.apply(guestWc)); // before its first request
  wc.on("did-finish-load", () => focusWc(wc));
  wc.on("render-process-gone", (_e, d) => event({ ev: "crashed", reason: d.reason }));
  ipcMain.removeAllListeners("host");
  ipcMain.on("host", (e, c) => {
    if (e.sender !== wc) return; // only our own page
    switch (c.cmd) {
      case "ready":
        hostReady = true;
        wc.send("init", { state: loadState(), uaDesktop: UA_DESKTOP, uaMobile: UA_MOBILE, zoom: uiZoom(), url: startUrl });
        break;
      case "save": saveState(c.state); break;
      case "mode": { // a tab switched mobile <-> desktop: the whole identity, then reload
        const g = c.guest != null && webContents.fromId(c.guest);
        if (g && !g.isDestroyed()) { identity.apply(g, !!c.mobile); g.reload(); }
        break;
      }
      case "permission": answerPermission(c.id, !!c.allow); break;
      case "report": {
        const r = c.info || {};
        const changed = r.guest !== guestId;
        guestId = r.guest;
        overlayOpen = !!r.overlay;
        handleRect = r.handle || null;
        widgetRect = r.widget || null;
        widgetModal = !!r.widgetModal;
        if (r.tabs !== tabCount) { tabCount = r.tabs; event({ ev: "tabs", count: tabCount }); }
        if (changed) { needFull = true; info(guest()); }
        break;
      }
    }
  });
  wc.loadFile(path.join(__dirname, "sideviewer.html"));
}

// the pages of the tabs (<webview> guests): their events, new windows, dialogs
app.on("web-contents-created", (_e, contents) => {
  if (contents.getType() !== "webview") return;
  // new windows become tabs, only web pages: a page must not open file: (UNC paths leak the Windows login
  // hash to any SMB server), data: or other schemes through us, which Chromium blocks for the page itself
  contents.setWindowOpenHandler(({ url }) => {
    if (/^https?:\/\//i.test(url)) hostCmd({ cmd: "popup", url, guest: contents.id });
    return { action: "deny" };
  });
  const report = () => { if (contents.id === guestId) info(contents); };
  for (const ev of ["did-navigate", "did-navigate-in-page", "page-title-updated", "did-start-loading", "did-stop-loading"]) {
    contents.on(ev, report);
  }
  contents.on("console-message", (...a) => {
    const msg = typeof a[0]?.message === "string" ? a[0].message : a[2];
    if (typeof msg === "string" && msg.startsWith("__tb_dialog__") && contents.id === guestId) {
      event({ ev: "dialog", text: msg.slice(13) });
    }
  });
  // Google sign-in: Firefox user agent while on it (navigator.userAgent included), the tab's own after
  let ownUA = null;
  contents.on("did-start-navigation", (d, legacyUrl, _inPlace, legacyMain) => {
    const url = typeof legacyUrl === "string" ? legacyUrl : d.url;           // older Electron: (event, url, ...)
    const main = typeof legacyUrl === "string" ? legacyMain : d.isMainFrame;
    if (!main) return;
    if (isGoogleSignIn(url)) {
      if (ownUA === null) ownUA = contents.getUserAgent();
      contents.setUserAgent(UA_FIREFOX);
    } else if (ownUA !== null) {
      contents.setUserAgent(ownUA);
      ownUA = null;
    }
  });
  // with GPU frames popups are separate textures (see sendTexture): the <select> lists are drawn inside the
  // page instead (Chromium's customizable select). A user stylesheet, not in the page's own; !important so
  // pages that set appearance: none on their selects get it too. Only the main frame of each document.
  if (GPU_FRAMES) {
    contents.on("dom-ready", () => {
      contents.insertCSS(SELECT_CSS, { cssOrigin: "user" })
        .catch(() => {});
    });
  }
  contents.on("render-process-gone", (_e, d) => { if (contents.id === guestId) event({ ev: "crashed", reason: d.reason }); });
});

// Our look for those selects: a user stylesheet, so any rule of the page's own wins (a page that styles
// its selects keeps its style); only appearance is forced. Light or dark with the page (system colors).
const SELECT_CSS = `
select, ::picker(select) { appearance: base-select !important; }
select { border: 1px solid color-mix(in srgb, currentColor 30%, transparent); border-radius: 6px;
         padding: 0.2em 0.45em; background-color: Field; color: FieldText; cursor: pointer; }
select::picker-icon { opacity: 0.6; }
::picker(select) { border: 1px solid color-mix(in srgb, CanvasText 18%, transparent); border-radius: 8px; padding: 4px;
                   background: Canvas; color: CanvasText; box-shadow: 0 8px 28px rgba(0, 0, 0, 0.28);
                   max-height: min(60vh, 26em); margin-top: 2px; }
select option { padding: 0.35em 0.75em; border-radius: 5px; }
select option:hover, select option:focus-visible { background: color-mix(in srgb, Highlight 20%, transparent); outline: none; }
select option:checked { font-weight: 600; }
select option::checkmark { color: Highlight; }
select optgroup { font-weight: 600; opacity: 0.8; }
`;

// ---- input
// Everything goes to the host page, like real input to a real window: Chromium itself sends it to the
// handle, the panel or the <webview> under the pointer (and keys to whatever has the focus). Sending it
// straight to the tab's page does not reach it in an offscreen window.
const inRect = (r, x, y) => !!r && x >= r.x && y >= r.y && x < r.x + r.w && y < r.y + r.h;
const onHandle = (x, y) => inRect(handleRect, x, y) || inRect(widgetRect, x, y);

let capture = null;     // "host" / "guest" while a button is held: the release goes where the press went
let lastTarget = "guest";

function routeMouse(e) {
  const wc = host.webContents;
  const g = guest();
  // the tab's page gets it straight (Chromium does not pass it on from the host page when offscreen);
  // the handle and the open panel are the host page's
  let target = capture || (overlayOpen || widgetModal || !g || onHandle(e.x, e.y) ? "host" : "guest");
  if (lastTarget === "host" && target === "guest" && e.type === "mouseMove") {
    wc.sendInputEvent({ type: "mouseMove", x: -10, y: -10 }); // the handle drops its hover look
  }
  lastTarget = target;
  if (e.type === "mouseDown") capture = target;
  if (e.type === "mouseUp") capture = null;
  if (target === "guest") {
    if (e.type === "mouseDown") { focusWc(wc); hostCmd({ cmd: "focus" }); focusWc(g); }
    g.sendInputEvent(e);
    return;
  }
  if (e.type === "mouseDown") focusWc(wc);
  wc.sendInputEvent(e);
}

const KEYS = { ArrowUp: "Up", ArrowDown: "Down", ArrowLeft: "Left", ArrowRight: "Right", " ": "Space" };

function command(c) {
  const g = guest();
  const keyTarget = overlayOpen || widgetModal || !g ? host && host.webContents : g;
  switch (c.cmd) {
    case "navigate": hostCmd({ cmd: "navigate", url: c.url }); break;
    case "back": if (g && g.navigationHistory.canGoBack()) g.navigationHistory.goBack(); break;
    case "forward": if (g && g.navigationHistory.canGoForward()) g.navigationHistory.goForward(); break;
    case "reload": if (g) g.reload(); break;
    case "viewport": {
      size = { w: Math.max(100, c.w | 0), h: Math.max(100, c.h | 0) };
      if (host) host.setContentSize(size.w, size.h);
      hostCmd({ cmd: "zoom", zoom: uiZoom() });
      needFull = true;
      if (host) host.webContents.invalidate();
      break;
    }
    case "fps": if (host) host.webContents.setFrameRate(Math.max(1, Math.min(240, c.fps | 0))); break;
    case "repaint":
      needFull = true;
      if (host) {
        host.webContents.invalidate();
        // with shared textures a still page paints nothing after invalidate (seen on Electron 41), and
        // capturePage of this window comes without the tabs (black): our page changes one invisible pixel,
        // which makes Chromium compose a real frame (tabs included)
        hostCmd({ cmd: "nudge" });
      }
      break;
    case "mouse": if (host) routeMouse(c.event); break;
    case "key": {
      const e = { ...c.event };
      if (KEYS[e.keyCode]) e.keyCode = KEYS[e.keyCode];
      if (keyTarget) { focusWc(keyTarget); keyTarget.sendInputEvent(e); }
      break;
    }
    // pasted text: into the tab's page itself when it has the keyboard (insertText goes to a frame)
    case "text": if (keyTarget) { focusWc(keyTarget); keyTarget.insertText(c.text || ""); } break;
    case "panel": hostCmd({ cmd: "panel", open: c.open }); break;
    case "newtab": hostCmd({ cmd: "newtab" }); break;
    case "closetab": hostCmd({ cmd: "closetab" }); break;
    case "nexttab": hostCmd({ cmd: "nexttab" }); break;
    case "prevtab": hostCmd({ cmd: "prevtab" }); break;
    case "release": giveBack(c.id); break;
    case "quit": app.quit(); break;
  }
}

app.whenReady().then(() => {
  // the requests to Google's sign-in, frames and scripts included: Firefox, and no client hints
  const ses = require("electron").session.defaultSession;
  ses.setUserAgent(UA_DESKTOP, identity.ACCEPT_LANGUAGE);
  setupPermissions(ses);
  if (GOOGLE_AS_FIREFOX) ses.webRequest.onBeforeSendHeaders(
    { urls: ["https://accounts.google.com/*"] }, (d, cb) => {
      const h = d.requestHeaders;
      h["User-Agent"] = UA_FIREFOX;
      for (const k of Object.keys(h)) if (/^sec-ch-ua/i.test(k)) delete h[k];
      cb({ requestHeaders: h });
    });
  sock =net.connect(PORT, "127.0.0.1", () => {
    sock.setNoDelay(true);
    event({ ev: "hello", token: TOKEN, ua: UA_DESKTOP, qpc: qpc(), pid: process.pid, gpuFrames: GPU_FRAMES });
    createHost(START_URL);
  });
  let buf = "";
  sock.on("data", (d) => {
    buf += d.toString("utf8");
    let i;
    while ((i = buf.indexOf("\n")) >= 0) {
      const line = buf.slice(0, i);
      buf = buf.slice(i + 1);
      if (!line.trim()) continue;
      try { command(JSON.parse(line)); } catch (err) { event({ ev: "error", text: String(err) }); }
    }
  });
  sock.on("close", () => app.quit()); // termbrowser.py is gone: so are we
  sock.on("error", () => app.quit());
});

app.on("window-all-closed", () => app.quit());
