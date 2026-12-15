# Carnet for Windows

A native window for your Carnet server: its own icon in the taskbar and the
Start menu, its own window size and position, and no browser tabs, address bar
or extensions in the way. Built with [Tauri 2](https://tauri.app) on top of
WebView2 (the engine of Edge, already on Windows 10 and 11). The installer is
about 3 MB and installs without administrator rights.

The app doesn't store your notes. It opens the Carnet server you choose, the
same one you use in a browser, so everything (offline reading, AI,
spell-check) behaves as it does in the browser.

## Install

Download `Carnet_x.y.z_x64-setup.exe` from the
[releases](../../releases) (tags `desktop-v*`) or from the **Desktop**
workflow artifacts, then run it. The installer isn't code-signed yet, so
Windows SmartScreen may warn you: click **More info → Run anyway**.

On first launch, enter the address of your server as you open it in the
browser, for example `192.168.1.10:8044` or `https://notes.example.org`.
A copied page link also works. The app checks `/healthz` before saving.

## Use

| | |
|---|---|
| `Ctrl+,` | Settings (change the server) |
| `Ctrl` `+` / `-` / `0`, `Ctrl`+wheel | Zoom |
| `F5` | Reload |

- Links to other sites and `mailto:` open in your default browser or mail app.
  Only pages of your Carnet server open in the window.
- Downloads go to your Downloads folder, as in Edge.
- If the server doesn't answer at launch, the app says why and tries again every 10 seconds.
- A second launch brings the open window to the front.
- The web app can detect the desktop app: `window.carnetDesktop` (`{ version, platform }`)
  and the `carnet-desktop` class on `<html>`. Use them in your `head.html` to
  hide a site-wide tab bar, for example.

Settings are stored in `%APPDATA%\io.github.mathyouadr.carnet\settings.json`.

## Security

The Carnet page has **no access** to native code: the only Tauri capability
is bound to the bundled start screen (`ui/`), and the window has no `remote`
IPC entry. Navigation is limited to the server's origin; any other address
is handed to the system browser, and `javascript:`, `file:` or custom
schemes are dropped.

## Build

You need Rust (stable), Node.js 20+ and, on Windows, the
[Tauri prerequisites](https://tauri.app/start/prerequisites/) (MSVC build tools, WebView2).

```sh
cd desktop
npm ci
npm run dev                         # run against your server
npm run build                       # installer in target/release/bundle/nsis/
cargo test -p carnet-desktop-core   # address and navigation rules
npm run icons                       # regenerate icons from web/public/icon.svg
```

The **Desktop** GitHub workflow builds the installer on every change to `desktop/`.
Push a `desktop-vX.Y.Z` tag to publish it as a release.

## Layout

- `ui/`: start screen (setup, server unreachable), plain HTML/CSS/JS, English and French.
- `core/`: pure logic (address normalization, navigation rules), unit-tested.
- `src-tauri/`: the app (window, navigation, settings, `/healthz` check).
