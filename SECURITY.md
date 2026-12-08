# Security

## Reporting

Please report vulnerabilities through GitHub's private vulnerability reporting ("Security" tab ->
"Report a vulnerability") rather than in a public issue.

## Threat model

Every web page is hostile. A page must not be able to:

- run code outside its page (Node, the Electron main process, the Python process);
- read or write files;
- inject escape sequences into the terminal;
- control our own interface (tabs, panels).

Other local programs must not be able to control the browser either.

## Review (2026-12)

Fixed:

- **Chromium sandbox** is on for the window and every tab. The preloads only use what the sandbox
  allows (`webFrame`, `ipcRenderer`, `contextBridge`).
- **New windows** are only http/https. A page could ask us to open `file://server/...` as a new tab,
  something Chromium itself forbids the page. With UNC paths, Windows sends the session's hash to that
  SMB server.
- **Text from the web to the terminal.** Title, URL and alert text are cleaned of C0, DEL, C1 and bidi
  controls before they reach the terminal. Without that, a title containing `ESC]52;...` could write
  the clipboard through the terminal.
- **Local socket.** Nothing but JSON is accepted before the random per-run token, and messages are
  limited to 256 MB.

Checked:

- `contextIsolation` is on and `nodeIntegration` is off everywhere. Our own preload is forced in
  `will-attach-webview`.
- **IPC.** The main process only accepts messages from our window; webviews do not talk to it.
- **Interface.** Everything that comes from pages goes in through `textContent` or values. The only
  `innerHTML` holds our own constant icons.
- **Permissions** are asked as in Chrome. USB, HID and serial are always denied.

`bench/security_check.html` exercises isolation, titles with escape sequences and new windows.

Open:

- **Electron version.** castlabs 41.7.1 is in use. Electron only patches the last three major
  versions, so it should be kept current.
- **`openExternal`** (links to other apps: `mailto:`, `ms-settings:`...) asks today. Consider always
  denying it.
- **Hardening.** Add a strict CSP to `sideviewer.html`; today it has no HTML sinks.
