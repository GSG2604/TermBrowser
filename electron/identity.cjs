// What a page can tell about the browser: one coherent Chrome, desktop on Windows or an Android phone, the
// same in the request headers and in what scripts read (navigator.userAgent, userAgentData, platform,
// languages). Electron alone says "Chromium" without "Google Chrome" in the client hints, the full version
// in the user agent and Windows in the hints of a "mobile" tab: three tells. Chromium's own debugger
// (Emulation.setUserAgentOverride) sets all of it per tab, and the same for its iframes in other processes
// and its workers (auto-attach). It also keeps the tab focused (Emulation.setFocusEmulationEnabled): an
// offscreen window never has the focus, so pages saw document.hasFocus() false and drew no text caret.
// The debugger is not visible to the page (no Runtime domain, navigator.webdriver stays false).
const VERSION = process.versions.chrome;           // the engine's real version: what we say is true
const MAJOR = Number(VERSION.split(".")[0]);
const ACCEPT_LANGUAGE = "es-ES,es"; // Chromium adds the q= itself: "es-ES,es;q=0.9", as Chrome sends it

// Chromium's own GREASE brand and brand order for this version (components/embedder_support/user_agent_utils.cc),
// so the list is the one a real Chrome of this version sends
function brandList(full) {
  const chars = [" ", "(", ":", "-", ".", "/", ")", ";", "=", "?", "_"];
  const grease = {
    brand: `Not${chars[MAJOR % chars.length]}A${chars[(MAJOR + 1) % chars.length]}Brand`,
    version: ["8", "99", "24"][MAJOR % 3] + (full ? ".0.0.0" : ""),
  };
  const ver = full ? VERSION : String(MAJOR);
  const order = [[0, 1, 2], [0, 2, 1], [1, 0, 2], [1, 2, 0], [2, 0, 1], [2, 1, 0]][MAJOR % 6];
  const out = [];
  out[order[0]] = grease;
  out[order[1]] = { brand: "Chromium", version: ver };
  out[order[2]] = { brand: "Google Chrome", version: ver };
  return out;
}

// reduced user agents, as Chrome sends them since 2023 (minor version always 0.0.0)
const UA_DESKTOP = `Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/${MAJOR}.0.0.0 Safari/537.36`;
const UA_MOBILE = `Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/${MAJOR}.0.0.0 Mobile Safari/537.36`;

function override(mobile) {
  const meta = {
    brands: brandList(false), fullVersionList: brandList(true), fullVersion: VERSION,
    platform: mobile ? "Android" : "Windows",
    platformVersion: mobile ? "14.0.0" : "19.0.0",      // Windows 11 24H2+ / Android 14
    architecture: mobile ? "" : "x86", bitness: mobile ? "" : "64", wow64: false,
    model: mobile ? "Pixel 8" : "", mobile, formFactors: [mobile ? "Mobile" : "Desktop"],
  };
  return {
    userAgent: mobile ? UA_MOBILE : UA_DESKTOP, acceptLanguage: ACCEPT_LANGUAGE,
    platform: mobile ? "Linux armv81" : "Win32", userAgentMetadata: meta,
  };
}

const modes = new Map(); // webContents id -> mobile

// Applies the identity to a tab (and from then on to every frame and worker it starts). mobile = undefined:
// from its user agent (the <webview> useragent attribute says which one the tab is).
function apply(wc, mobile) {
  if (mobile === undefined) mobile = /Android/.test(wc.getUserAgent());
  modes.set(wc.id, mobile);
  const dbg = wc.debugger;
  const send = (method, params, session) => dbg.sendCommand(method, params || {}, session).catch(() => {});
  if (!dbg.isAttached()) {
    try { dbg.attach("1.3"); } catch { return; } // DevTools already open on it: nothing to do
    dbg.on("message", (_e, method, params, session) => {
      if (method !== "Target.attachedToTarget") return;
      const s = params.sessionId, type = params.targetInfo && params.targetInfo.type;
      const ua = override(modes.get(wc.id));
      const steps = type === "worker" || type === "shared_worker"
        ? [send("Network.setUserAgentOverride", ua, s)]
        : [send("Emulation.setUserAgentOverride", ua, s), send("Emulation.setFocusEmulationEnabled", { enabled: true }, s),
          send("Target.setAutoAttach", { autoAttach: true, waitForDebuggerOnStart: true, flatten: true }, s)];
      // it waits for us before running anything: always let it go, even if a step failed
      Promise.all(steps).finally(() => send("Runtime.runIfWaitingForDebugger", {}, s));
    });
    wc.once("destroyed", () => modes.delete(wc.id));
  }
  send("Emulation.setUserAgentOverride", override(mobile));
  send("Emulation.setFocusEmulationEnabled", { enabled: true });
  send("Target.setAutoAttach", { autoAttach: true, waitForDebuggerOnStart: true, flatten: true });
}

module.exports = { UA_DESKTOP, UA_MOBILE, ACCEPT_LANGUAGE, apply };
