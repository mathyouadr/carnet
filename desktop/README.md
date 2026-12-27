# Carnet for Windows and Linux

A native window for your Carnet server: its own icon in the taskbar and the
app menu, its own window size and position, and no browser tabs, address bar
or extensions in the way. Built with [Tauri 2](https://tauri.app) on top of
the system web engine: WebView2 on Windows (the engine of Edge, already on
Windows 10 and 11), WebKitGTK on Linux. The Windows installer is about 3 MB
and installs without administrator rights.

The app doesn't store your notes. It opens the Carnet server you choose, the
same one you use in a browser, so everything (offline reading, AI,
spell-check) behaves as it does in the browser.

## Install

Download from the [releases](../../releases) (tags `desktop-v*`) or from the
**Desktop** workflow artifacts:

- **Windows**: `Carnet_x.y.z_x64-setup.exe`, then run it. The installer isn't
  code-signed yet, so Windows SmartScreen may warn you: click **More info → Run anyway**.
- **Linux, any distribution**: `Carnet_x.y.z_amd64.AppImage`, then
  `chmod +x Carnet_*.AppImage` and run it. Needs FUSE (`libfuse2` on Debian/Ubuntu).
- **Debian, Ubuntu, Mint**: `Carnet_x.y.z_amd64.deb`, then
  `sudo apt install ./Carnet_*.deb` (pulls `libwebkit2gtk-4.1-0`).

## Updates

The app updates itself from the GitHub releases. It checks at launch and
every 6 hours, downloads a new version in the background, then asks
**Restart now / Later**. "Later" asks again at the next launch.

- Windows: the installer runs in passive mode (a progress bar, no questions).
- AppImage: the file is replaced in place.
- `.deb`: installed with `pkexec`, so the system asks for your password.

Updates are signed: the app only installs a package signed with the private
key matching `plugins.updater.pubkey` in `tauri.conf.json`. The manifest is
`latest.json` of the latest release, so only desktop releases should be
marked as *latest* in this repository. Forks need their own key
(`npx tauri signer generate`), its public half in `tauri.conf.json`, the
private half in the `TAURI_SIGNING_PRIVATE_KEY` secret and their own endpoint.

On first launch, enter the address of your server as you open it in the
browser, for example `192.168.1.10:8044` or `https://notes.example.org`.
A copied page link also works. The app checks `/healthz` before saving.

**Search the network** finds the server for you: it probes the local `/24`
(and this computer) over `http` on ports 8044, 8042, 8080 and 80, at `/` and
`/notes`, and lists what answers like Carnet. It only runs when you click it.
A server elsewhere (other port, https only, another subnet, VPN) has to be typed.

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

Settings are stored in `%APPDATA%\io.github.mathyouadr.carnet\settings.json`
(Windows) or `~/.config/io.github.mathyouadr.carnet/settings.json` (Linux).

## Security

The Carnet page has **no access** to native code: the only Tauri capability
is bound to the bundled start screen (`ui/`), and the window has no `remote`
IPC entry. Navigation is limited to the server's origin; any other address
is handed to the system browser, and `javascript:`, `file:` or custom
schemes are dropped.

## Build

You need Rust (stable), Node.js 20+ and the
[Tauri prerequisites](https://tauri.app/start/prerequisites/): MSVC build
tools and WebView2 on Windows; `libwebkit2gtk-4.1-dev`, `libgtk-3-dev`,
`librsvg2-dev`, `libssl-dev` and `patchelf` on Linux.

```sh
cd desktop
npm ci
npm run dev                         # run against your server
npm run build                       # target/release/bundle/{nsis,appimage,deb}/
cargo test -p carnet-desktop-core   # address and navigation rules
npm run icons                       # regenerate icons from web/public/icon.svg
```

The **Desktop** GitHub workflow builds the Windows installer and the Linux
packages on every change to `desktop/`. To publish an update: bump the
version in `tauri.conf.json`, `src-tauri/Cargo.toml` and `package.json`
(the workflow checks they match), then push a `desktop-vX.Y.Z` tag. The
release gets the packages, their `.sig` files and `latest.json`.

## Layout

- `ui/`: start screen (setup, server unreachable), plain HTML/CSS/JS, English and French.
- `core/`: pure logic (address normalization, navigation rules), unit-tested.
- `src-tauri/`: the app (window, navigation, settings, `/healthz` check, updates).
