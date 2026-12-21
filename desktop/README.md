# Carnet for Windows and Linux

A native window for your Carnet server: its own icon in the taskbar and the
app menu, its own window size and position, and no browser tabs, address bar
or extensions in the way. Built with [Tauri 2](https://tauri.app) on top of
the system web engine: WebView2 on Windows (the engine of Edge, already on
Windows 10 and 11), WebKitGTK on Linux. The Windows installer is about 3 MB
and installs without administrator rights.

The app opens the Carnet server you choose, the same one you use in a browser,
so everything (offline reading, AI, spell-check) behaves as it does in the
browser. It also opens and edits `.carnet` files on your computer, with or
without a server (see [Local files](#local-files)).

## Install

Download from the [releases](../../releases) (tags `desktop-v*`) or from the
**Desktop** workflow artifacts:

- **Windows**: `Carnet_x.y.z_x64-setup.exe`, then run it. The installer isn't
  code-signed yet, so Windows SmartScreen may warn you: click **More info → Run anyway**.
- **Linux, any distribution**: `Carnet_x.y.z_amd64.AppImage`, then
  `chmod +x Carnet_*.AppImage` and run it. Needs FUSE (`libfuse2` on Debian/Ubuntu).
- **Debian, Ubuntu, Mint**: `Carnet_x.y.z_amd64.deb`, then
  `sudo apt install ./Carnet_*.deb` (pulls `libwebkit2gtk-4.1-0`).

The installers register the `.carnet` file type: double-click a `.carnet`
file to open it in Carnet.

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
Or choose **Use without a server** (see [Local files](#local-files)).

## Use

| | |
|---|---|
| `Ctrl+,` | Settings (change the server) |
| `Ctrl` `+` / `-` / `0`, `Ctrl`+wheel | Zoom |
| `F5` | Reload |

- Links to other sites and `mailto:` open in your default browser or mail app.
  Only Carnet pages (your server, your local files) open in the window.
- Downloads go to your Downloads folder, as in Edge.
- If the server doesn't answer at launch, the app opens without it (your local
  files work) and checks the server again every 30 seconds. Press `F5` once it
  is back to see the server's pages again.
- A second launch brings the open window to the front.
- The web app can detect the desktop app: `window.carnetDesktop` (`{ version, platform }`)
  and the `carnet-desktop` class on `<html>`. Use them in your `head.html` to
  hide a site-wide tab bar, for example.

## Local files

A `.carnet` file is one SQLite file with a root page, its sub-pages, databases,
rows and attachments. It stays on your computer. Open it with **Ouvrir… / Open…**
in the sidebar (section *On this PC*), by double-clicking it, or by passing it
as an argument to the app. **Nouveau fichier… / New file…** creates one.

| | Server only | Local files only (*Use without a server*) | Both (server configured) |
|---|---|---|---|
| Your server's pages | yes | no | yes |
| `.carnet` files: create, open, edit, attachments | no | yes | yes |
| Move a page between a file and the server | no | no | *Send to Mon Carnet* / *Save as .carnet* |
| AI assistant, spelling and grammar, Markdown import/export | yes | no | on server pages (not on local files) |
| Share links and live co-editing | yes | no | server pages only |
| Works with the network down | server pages no | yes | local files yes |

Limits:

- Sharing a local page needs it in *Mon Carnet* first: use *Envoyer dans
  Mon Carnet* (sends a copy to the server, which keeps the file's ids as new pages).
- AI, grammar checking and Markdown need a server: they are hidden on local
  pages when no server is configured.
- A copied `.carnet` file is refused while the original is open (the page ids
  must stay unique); close one of them first.
- A file moved or deleted while open shows as *missing*. Nothing is written
  elsewhere; *Retrouver…* points Carnet to its new place.

Settings are stored in `%APPDATA%\io.github.mathyouadr.carnet\settings.json`
(Windows) or `~/.config/io.github.mathyouadr.carnet/settings.json` (Linux).

## Security

The Carnet page has **no access** to native code: the only Tauri capability
is bound to the bundled start screen (`ui/`), and the window has no `remote`
IPC entry. The window only shows the app's local front (`127.0.0.1`, a random
port, a per-launch token in a cookie); the front serves your `.carnet` files
and forwards the server's pages. Any other address is handed to the system
browser, and `javascript:`, `file:` or custom schemes are dropped. File
dialogs and the file manager are only reachable through the front's
`/api/local/*` routes; those never accept a path sent by the page.

## Build

You need Rust (stable), Node.js 20+ and the
[Tauri prerequisites](https://tauri.app/start/prerequisites/): MSVC build
tools and WebView2 on Windows; `libwebkit2gtk-4.1-dev`, `libgtk-3-dev`,
`librsvg2-dev`, `libssl-dev` and `patchelf` on Linux.

The app bundles the web app (for local files without a server). Before a
build, copy the web bundle into the resources (CI does this on every OS):

```sh
(cd web && npm ci && npm run build)            # writes carnet/static/
rm -rf desktop/src-tauri/resources/web && mkdir -p desktop/src-tauri/resources/web
cp -r carnet/static/. desktop/src-tauri/resources/web/
```

Without it, `tauri dev` falls back to `carnet/static/` next to the repository.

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

- `ui/`: start screen (server address, *Use without a server*), plain HTML/CSS/JS, English and French.
- `core/`: pure logic (address normalization, navigation rules), unit-tested.
- `engine/`: the `.carnet` engine and the local front (`carnet-engine`), see `engine/`.
- `src-tauri/`: the app (window, front, settings, `/healthz` check, file association, updates).
