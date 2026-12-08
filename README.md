# TermBrowser

A Chromium browser in the terminal. Pages are rendered offscreen by Electron and drawn as colored
text by [TermRender](https://github.com/GSG2604/TermRender). The terminal's mouse and keyboard go to
the page. You can sign in, watch YouTube, and use tabs.

![YouTube in TermBrowser, in FastTerm with a 1 px font](docs/youtube.gif)

*YouTube in [FastTerm](https://github.com/GSG2604/FastTerm) with a 1 px font. Every pixel you see is
a half-block character.*

![The same idea with a 5 px font](docs/blocks.gif)

*With a 5 px font the blocks show. The video is Big Buck Bunny (© Blender Foundation, CC BY 3.0).*

```
run.bat                      reopen the last tabs (Google the first time)
run.bat youtube.com          open that address (https:// is added; text with spaces searches)
run.bat --color 256 --charset sextants
```

## Requirements

- **Windows 10/11.** Only tested on Windows 11.
- **Python 3.12 or newer.**
- **Node.js 22.12 or newer (npm)**, to download Electron.
- **A terminal** with 24-bit color, SGR mouse reporting and VT input. Windows Terminal works, and
  [FastTerm](https://github.com/GSG2604/FastTerm) is the fastest with full-screen video.

## Install

```
python -m venv venv
venv\Scripts\pip install -r requirements.txt
cd electron
npm install
```

`npm install` downloads castlabs' Electron build, the one with Widevine
(`castlabs/electron-releases`). To use another `electron.exe`, put its path in `config.json` as
`"electron_exe"`.

## Keys

| Key | Action |
| --- | --- |
| Ctrl+L | type an address (Enter goes, Esc cancels, Ctrl+U clears) |
| Alt+Left / Alt+Right | back / forward |
| F5 | reload |
| Ctrl+T / Ctrl+W | new tab / close tab |
| Ctrl+PgUp / Ctrl+PgDn | previous / next tab |
| Ctrl+O | tabs panel |
| Ctrl+G | settings panel |
| Ctrl+Q | quit |
| everything else | goes to the page (text, arrows, Enter, Tab, Ctrl+letter, paste with Ctrl+V) |

**Settings panel**

- **Keyboard**
  - Up and down choose a row.
  - Left, right or the wheel change the value.
  - Enter activates the row.
  - Esc or Ctrl+G closes the panel.
- **Mouse**
  - Click a row to choose it.
  - Further clicks raise the value, and right click lowers it.
  - Click outside to close.
- **What it sets**
  - Color mode, character set and two colors per cell.
  - Converter (auto, GPU, CPU), max fps and budget per frame.
  - Page width (narrower makes everything bigger), image size, cell aspect, contrast, gamma and more.
  - Save writes them to `config.json`.

The address box, panels and notices are drawn inside the image itself, so they can be read even
with a tiny terminal font. The interface text is in Spanish for now.

## How it works

- **`electron/main.cjs`**
  - One offscreen window, which is never shown, runs `sideviewer.html`.
  - That page has one `<webview>` per tab, with the tab handle and panel drawn on top, so Chromium
    composes everything.
  - Each paint reaches Python over a local socket. That is either a shared GPU texture handle, which
    is the default and only 57 bytes, or the changed rectangle as a bitmap.
- **`electron_source.py`**
  - Starts Electron with its own profile in `profile-electron\`, where sign-ins are kept.
  - Receives frames and sends input as Electron input events.
  - The socket only accepts frames after a random per-run token.
- **`termbrowser.py`**
  - Main loop, keys, settings and the bottom bar.
  - TermRender converts each frame. With GPU frames, the texture is copied and converted on the same
    card without going through the CPU.
- **`overlay.py`** draws our own interface over the frame. **`terminput.py`** reads VT input: SGR
  mouse (`?1003` + `?1006`) and bracketed paste.
- **`browser.py`** is the older engine: headless Edge or Chrome over the DevTools protocol, with JPEG
  screencast. Use it with `run.bat --engine edge`.
- **`electron/identity.cjs`** gives a consistent Chrome identity (user agent and client hints, without
  Electron's own markers), so sites treat it as a normal browser.

## Performance

Measured on one laptop with an RTX GPU, at 1916x482 cells and full-screen heavy video (6-10 MB of
text per frame):

| | Before | After |
| --- | --- | --- |
| Paint-to-terminal latency | 126 ms | 39 ms |
| Frame rate | 21 fps | 35 fps (the video's own rate) |
| Electron CPU | 1.8 cores | 0.4 cores |

Each run writes a log to `logs\*.jsonl`, with per-frame timing for every stage, per-thread CPU and
hardware. `python bench\summary.py` summarizes the newest log. `bench\stress.html` is a load page
(`#noise`, `#plasma`, `#half`, `#bars`).

## Known limits

- Small text on web pages is unreadable at block resolution. Narrow the page width
  (`Ctrl+G`, page width).
- Terminals do not report key releases or lone modifiers, so games that need keys held down do not
  work well.
- `alert`/`confirm` dialogs are accepted automatically, and their text shows in the bar.
- DRM video (Widevine) needs VMP signing of the Electron executable, which is not done.

## Security

Pages are treated as hostile. See [SECURITY.md](SECURITY.md).

## License

MIT, see [LICENSE](LICENSE). Electron and Chromium have their own licenses, which are shipped with
the Electron download.
