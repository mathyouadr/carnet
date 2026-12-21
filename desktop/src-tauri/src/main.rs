// No console window behind the app in release builds.
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

//! Carnet desktop: a native window around the local front.
//!
//! The front (`carnet_engine::front`) is a token-protected HTTP server on
//! 127.0.0.1. The window only loads it: `.carnet` files are served from
//! their engine, everything else is the Carnet server's page (when one is
//! configured) or the bundled web app (without a server). A bundled start
//! screen (`ui/`, the "shell") asks for the server address, or offers to
//! work without one. The Carnet page itself never gets access to Tauri's
//! IPC: the only capability is bound to the bundled shell.
//!
//! Updates come from the GitHub releases (`latest.json`, signed with the
//! updater key): checked at launch and every 6 hours, downloaded in the
//! background, then installed after the user agrees in a native dialog.

use std::{
    fs,
    path::{Path, PathBuf},
    sync::{
        atomic::{AtomicBool, Ordering},
        Arc, Mutex,
    },
    time::Duration,
};

use carnet_desktop_core::{self as core, Nav};
use carnet_engine::front::{DesktopHost, Front, FrontConfig};
use serde::{Deserialize, Serialize};
use tauri::{
    webview::{NewWindowResponse, PageLoadEvent},
    AppHandle, Manager, Url, WebviewUrl, WebviewWindow, WebviewWindowBuilder,
};
use tauri_plugin_dialog::{DialogExt, MessageDialogButtons, MessageDialogKind};
use tauri_plugin_opener::OpenerExt;
use tauri_plugin_updater::UpdaterExt;
use tauri_plugin_window_state::StateFlags;

const MAIN: &str = "main";

/// Runs in every page before its own scripts. On the Carnet page it adds
/// Ctrl+, (settings) and lets the web app know it runs inside the desktop
/// app (`window.carnetDesktop`), e.g. to hide a site-wide tab bar.
const INIT_SCRIPT: &str = r#"
(() => {
  if (location.hostname === "tauri.localhost" || location.protocol === "tauri:") return;
  Object.defineProperty(window, "carnetDesktop", {
    value: Object.freeze({ version: "__VERSION__", platform: "__PLATFORM__" }),
  });
  const mark = () => document.documentElement.classList.add("carnet-desktop");
  if (document.documentElement) mark(); else addEventListener("DOMContentLoaded", mark, { once: true });
  addEventListener("keydown", (e) => {
    if ((e.ctrlKey || e.metaKey) && !e.shiftKey && !e.altKey && e.key === ",") {
      e.preventDefault();
      location.href = "__SETTINGS__";
    }
  }, true);
})();
"#;

/// Saved in `settings.json` next to the window state.
#[derive(Default, Serialize, Deserialize)]
struct Settings {
    /// The Carnet server, or none (local files only).
    #[serde(default)]
    server: Option<String>,
    /// "Use without a server" was chosen: the start screen isn't shown at launch.
    #[serde(default)]
    local_only: bool,
    /// The `.carnet` files open when the app was last closed (the recents list).
    #[serde(default)]
    files: Vec<PathBuf>,
}

/// Serializes read-modify-write of `settings.json` (front threads and commands both write it).
static SETTINGS_LOCK: Mutex<()> = Mutex::new(());

struct AppState {
    front: Front,
    /// Origin of the front (`http://127.0.0.1:<port>`): the Carnet page lives here.
    front_origin: Url,
    /// Origin of the bundled start screen.
    shell: Url,
    /// The configured server's base address (kept while it is down).
    server: Mutex<Option<Url>>,
    /// The configured server didn't answer: the front runs local-only and retries.
    offline: AtomicBool,
    /// The window was shown once (the window stays hidden until then).
    shown: AtomicBool,
    /// Root page of a file to open once the front has loaded.
    pending: Mutex<Option<String>>,
}

impl AppState {
    fn server(&self) -> Option<Url> {
        self.server.lock().unwrap_or_else(|e| e.into_inner()).clone()
    }

    fn front_url(&self) -> Url {
        Url::parse(&self.front.url()).unwrap_or_else(|_| self.front_origin.clone())
    }
}

fn settings_path(app: &AppHandle) -> Option<PathBuf> {
    app.path()
        .app_config_dir()
        .ok()
        .map(|d| d.join("settings.json"))
}

fn load_settings(app: &AppHandle) -> Settings {
    settings_path(app)
        .and_then(|p| fs::read_to_string(p).ok())
        .and_then(|s| serde_json::from_str(&s).ok())
        .unwrap_or_default()
}

fn save_settings(app: &AppHandle, settings: &Settings) -> Result<(), String> {
    let path = settings_path(app).ok_or("no_config_dir")?;
    if let Some(dir) = path.parent() {
        fs::create_dir_all(dir).map_err(|_| "save_failed")?;
    }
    let tmp = path.with_extension("json.tmp");
    let body = serde_json::to_string_pretty(settings).map_err(|_| "save_failed")?;
    fs::write(&tmp, body).map_err(|_| "save_failed")?;
    fs::rename(&tmp, &path).map_err(|_| "save_failed")?;
    Ok(())
}

fn update_settings(app: &AppHandle, edit: impl FnOnce(&mut Settings)) -> Result<(), String> {
    let _guard = SETTINGS_LOCK.lock().unwrap_or_else(|e| e.into_inner());
    let mut settings = load_settings(app);
    edit(&mut settings);
    save_settings(app, &settings)
}

/// What the shell page should display.
#[derive(Serialize)]
#[serde(tag = "state", rename_all = "lowercase")]
enum Screen {
    /// Ask for an address, or offer to work without a server. `back`: a Carnet page is behind it.
    Setup { server: Option<String>, back: bool },
    /// Navigating to Carnet now (`server` None: without a server).
    Opening { server: Option<String> },
}

/// Ask `<base>/healthz` whether a Carnet server lives there.
fn check(base: &Url) -> Result<String, &'static str> {
    let agent: ureq::Agent = ureq::Agent::config_builder()
        .timeout_global(Some(Duration::from_secs(6)))
        .tls_config(
            ureq::tls::TlsConfig::builder()
                .provider(ureq::tls::TlsProvider::NativeTls)
                .build(),
        )
        .http_status_as_error(false)
        .user_agent(concat!("CarnetDesktop/", env!("CARGO_PKG_VERSION")))
        .build()
        .into();
    let mut res = agent
        .get(core::health_url(base).as_str())
        .call()
        .map_err(|e| match e {
            ureq::Error::Timeout(_) => "timeout",
            ureq::Error::Tls(_) | ureq::Error::NativeTls(_) => "tls",
            ureq::Error::HostNotFound => "dns",
            _ => "unreachable",
        })?;
    if res.status() == 401 || res.status() == 403 {
        // A proxy with its own login in front of Carnet: let the page handle it.
        return Ok(String::new());
    }
    if !res.status().is_success() {
        return Err("not_carnet");
    }
    let body = res
        .body_mut()
        .with_config()
        .limit(64 * 1024)
        .read_to_string()
        .map_err(|_| "not_carnet")?;
    core::parse_health(&body).ok_or("not_carnet")
}

/// Navigate the window to the front (the Carnet page).
fn go_front(window: &WebviewWindow) {
    let state = window.state::<AppState>();
    let _ = window.navigate(state.front_url());
}

/// Show a page of a file in the window: on the front already, or after the front loads.
fn go_page(window: &WebviewWindow, root: &str) {
    if !root.chars().all(|c| c.is_ascii_alphanumeric()) {
        return;
    }
    let _ = window.eval(format!("location.replace('/p/{root}')"));
}

fn show_settings(app: &AppHandle) {
    let Some(window) = app.get_webview_window(MAIN) else {
        return;
    };
    let mut url = app.state::<AppState>().shell.clone();
    url.set_fragment(Some("settings"));
    let _ = window.navigate(url);
}

/// Called by the shell on load. `settings` = the user asked for the
/// settings screen (Ctrl+,), so don't jump straight back to Carnet.
#[tauri::command]
async fn boot(app: AppHandle, window: WebviewWindow, settings: bool) -> Screen {
    let server = app.state::<AppState>().server();
    let shown = server.as_ref().map(core::display);
    if settings || (server.is_none() && !load_settings(&app).local_only) {
        return Screen::Setup {
            server: shown,
            back: settings,
        };
    }
    let Some(base) = server else {
        go_front(&window);
        return Screen::Opening { server: None };
    };
    // The saved server is checked before the page loads. If it doesn't answer, the
    // front runs without a server (local files still work) and retries in the background.
    let probe = base.clone();
    let up = tauri::async_runtime::spawn_blocking(move || check(&probe).is_ok())
        .await
        .unwrap_or(false);
    let state = app.state::<AppState>();
    state.offline.store(!up, Ordering::SeqCst);
    state.front.set_server(up.then(|| core::display(&base)));
    go_front(&window);
    Screen::Opening {
        server: Some(core::display(&base)),
    }
}

/// Check and save a new address, then open it.
#[tauri::command]
async fn connect(app: AppHandle, window: WebviewWindow, address: String) -> Result<Screen, String> {
    let base = core::normalize(&address).map_err(|e| e.code().to_string())?;
    let probe = base.clone();
    tauri::async_runtime::spawn_blocking(move || check(&probe))
        .await
        .map_err(|_| "unreachable".to_string())?
        .map_err(str::to_string)?;
    let shown = core::display(&base);
    update_settings(&app, |s| {
        s.server = Some(shown.clone());
        s.local_only = false;
    })?;
    let state = app.state::<AppState>();
    *state.server.lock().unwrap_or_else(|e| e.into_inner()) = Some(base.clone());
    state.offline.store(false, Ordering::SeqCst);
    state.front.set_server(Some(shown.clone()));
    go_front(&window);
    Ok(Screen::Opening {
        server: Some(shown),
    })
}

/// "Use without a server": forget the address, keep the app on local files only, and
/// don't show the start screen at the next launch.
#[tauri::command]
fn use_local(app: AppHandle, window: WebviewWindow) -> Result<Screen, String> {
    update_settings(&app, |s| {
        s.server = None;
        s.local_only = true;
    })?;
    let state = app.state::<AppState>();
    *state.server.lock().unwrap_or_else(|e| e.into_inner()) = None;
    state.offline.store(false, Ordering::SeqCst);
    state.front.set_server(None);
    go_front(&window);
    Ok(Screen::Opening { server: None })
}

/// Leave the settings screen without changing anything.
#[tauri::command]
fn back(window: WebviewWindow) {
    go_front(&window);
}

fn open_outside(app: &AppHandle, url: &Url) {
    let _ = app.opener().open_url(url.as_str(), None::<&str>);
}

fn show_once(window: &WebviewWindow) {
    let state = window.state::<AppState>();
    if !state.shown.swap(true, Ordering::SeqCst) {
        let _ = window.show();
        let _ = window.set_focus();
    }
}

fn build_main(app: &AppHandle, direct: bool) -> tauri::Result<WebviewWindow> {
    let init = INIT_SCRIPT
        .replace("__VERSION__", env!("CARGO_PKG_VERSION"))
        .replace("__PLATFORM__", std::env::consts::OS)
        .replace("__SETTINGS__", core::SETTINGS_URL);
    // Without a server and with the "local only" choice, the window opens the front directly.
    let initial = if direct {
        WebviewUrl::External(app.state::<AppState>().front_url())
    } else {
        WebviewUrl::App("index.html".into())
    };

    let nav_app = app.clone();
    let popup_app = app.clone();

    let window = WebviewWindowBuilder::new(app, MAIN, initial)
        .title("Carnet")
        .inner_size(1280.0, 840.0)
        .min_inner_size(420.0, 480.0)
        .center()
        .visible(false)
        .disable_drag_drop_handler() // Carnet uses HTML5 drag and drop (blocks, cards, file drops)
        .zoom_hotkeys_enabled(true)
        .enable_clipboard_access()
        .initialization_script(&init)
        .on_navigation(move |url| {
            let state = nav_app.state::<AppState>();
            match core::classify(url, &state.front_origin, &state.shell) {
                Nav::Stay => true,
                Nav::External => {
                    open_outside(&nav_app, url);
                    false
                }
                Nav::Settings => {
                    let app = nav_app.clone();
                    // Never navigate from inside the navigation callback (WebView2 re-entrancy).
                    std::thread::spawn(move || show_settings(&app));
                    false
                }
                Nav::Block => false,
            }
        })
        .on_new_window(move |url, _features| {
            // target=_blank, window.open: one window only, the rest goes to the browser.
            if matches!(url.scheme(), "http" | "https" | "mailto") {
                open_outside(&popup_app, &url);
            }
            NewWindowResponse::Deny
        })
        .on_document_title_changed(|window, title| {
            let title = title.trim();
            let _ = window.set_title(if title.is_empty() { "Carnet" } else { title });
        })
        .on_page_load(|window, payload| {
            if payload.event() != PageLoadEvent::Finished {
                return;
            }
            show_once(&window);
            let state = window.state::<AppState>();
            if core::same_origin(payload.url(), &state.front_origin) {
                let pending = state.pending.lock().unwrap_or_else(|e| e.into_inner()).take();
                if let Some(root) = pending {
                    go_page(&window, &root);
                }
            }
        })
        .build()?;

    // Never leave the user without a window if the page is slow to load.
    let late = window.clone();
    std::thread::spawn(move || {
        std::thread::sleep(Duration::from_secs(3));
        show_once(&late);
    });
    Ok(window)
}

// ---- local files ---------------------------------------------------------------------------------

/// The desktop's native services for the front: dialogs, the file manager, the recents list.
struct Host {
    app: AppHandle,
}

impl DesktopHost for Host {
    fn pick_open(&self) -> Option<PathBuf> {
        self.app
            .dialog()
            .file()
            .add_filter("Carnet document", &["carnet"])
            .blocking_pick_file()?
            .into_path()
            .ok()
    }

    fn pick_save(&self, suggested_name: &str) -> Option<PathBuf> {
        let path = self
            .app
            .dialog()
            .file()
            .set_file_name(suggested_name)
            .add_filter("Carnet document", &["carnet"])
            .blocking_save_file()?
            .into_path()
            .ok()?;
        Some(with_extension(path))
    }

    fn reveal(&self, path: &Path) {
        let _ = self.app.opener().reveal_item_in_dir(path);
    }

    fn recents_changed(&self, paths: &[PathBuf]) {
        let files = paths.to_vec();
        let _ = update_settings(&self.app, |s| s.files = files);
    }
}

fn with_extension(path: PathBuf) -> PathBuf {
    if path.extension().is_some_and(|e| e.eq_ignore_ascii_case("carnet")) {
        path
    } else {
        let mut name = path.into_os_string();
        name.push(".carnet");
        PathBuf::from(name)
    }
}

/// The first `.carnet` argument (file association, command line), resolved against `cwd` if relative.
fn file_arg(args: &[String], cwd: Option<&str>) -> Option<PathBuf> {
    args.iter().find_map(|a| {
        let p = PathBuf::from(a);
        if !p.extension().is_some_and(|e| e.eq_ignore_ascii_case("carnet")) {
            return None;
        }
        Some(match cwd {
            Some(dir) if p.is_relative() => Path::new(dir).join(p),
            _ => p,
        })
    })
}

/// Show an error in a native dialog (without blocking the caller).
fn report(app: &AppHandle, text: &str) {
    app.dialog()
        .message(text)
        .title("Carnet")
        .kind(MessageDialogKind::Error)
        .show(|_| {});
}

/// Open a `.carnet` file (argument or file association) and show its root page.
fn open_file(app: &AppHandle, path: PathBuf) {
    let state = app.state::<AppState>();
    let root = match state.front.open_path(&path) {
        Ok(root) => root,
        Err(e) => return report(app, &e),
    };
    let Some(window) = app.get_webview_window(MAIN) else {
        return;
    };
    let on_front = window
        .url()
        .is_ok_and(|u| core::same_origin(&u, &state.front_origin));
    if on_front {
        go_page(&window, &root);
    } else {
        *state.pending.lock().unwrap_or_else(|e| e.into_inner()) = Some(root);
        go_front(&window);
    }
}

fn static_dir(app: &AppHandle) -> Option<PathBuf> {
    // Bundled: the web app copied into the resources by CI. Dev: the server build's output.
    let bundled = app.path().resource_dir().ok()?.join("web");
    if bundled.join("index.html").is_file() {
        return Some(bundled);
    }
    let dev = PathBuf::from(env!("CARGO_MANIFEST_DIR")).join("../../carnet/static");
    dev.join("index.html").is_file().then_some(dev)
}

/// Re-ask the server every 30 s while the front runs without it.
fn watch_server(app: AppHandle) {
    std::thread::spawn(move || loop {
        std::thread::sleep(Duration::from_secs(30));
        let state = app.state::<AppState>();
        if !state.offline.load(Ordering::SeqCst) {
            continue;
        }
        let Some(base) = state.server() else { continue };
        if check(&base).is_ok() {
            state.front.set_server(Some(core::display(&base)));
            state.offline.store(false, Ordering::SeqCst);
        }
    });
}

// ---- updates ------------------------------------------------------------------------------------

/// How often a running app looks for a new release.
const UPDATE_EVERY: Duration = Duration::from_secs(6 * 60 * 60);

fn french() -> bool {
    sys_locale::get_locale().is_some_and(|l| l.to_lowercase().starts_with("fr"))
}

/// Ask a yes/no question in a native dialog (never on the main thread).
fn ask(app: &AppHandle, title: &str, text: &str, yes: &str, no: &str) -> bool {
    app.dialog()
        .message(text)
        .title(title)
        .kind(MessageDialogKind::Info)
        .buttons(MessageDialogButtons::OkCancelCustom(yes.into(), no.into()))
        .blocking_show()
}

/// Check, download, then offer to restart. `Ok(true)` = the user said "later":
/// stop asking until the next launch. Runs on the updater thread (the
/// dialog blocks it, never the main thread).
async fn update_once(app: &AppHandle) -> Result<bool, String> {
    let update = app
        .updater()
        .map_err(|e| e.to_string())?
        .check()
        .await
        .map_err(|e| e.to_string())?;
    let Some(update) = update else { return Ok(false) };
    let bytes = update
        .download(|_, _| {}, || {})
        .await
        .map_err(|e| e.to_string())?;
    let fr = french();
    let (title, text, yes, no) = if fr {
        (
            "Mise à jour de Carnet",
            format!("La version {} de Carnet est prête (vous avez la {}).\nRedémarrer maintenant pour l'installer ?", update.version, update.current_version),
            "Redémarrer",
            "Plus tard",
        )
    } else {
        (
            "Carnet update",
            format!("Carnet {} is ready (you have {}).\nRestart now to install it?", update.version, update.current_version),
            "Restart",
            "Later",
        )
    };
    let yes_now = ask(app, title, &text, yes, no);
    if !yes_now {
        return Ok(true);
    }
    update.install(bytes).map_err(|e| e.to_string())?;
    app.restart();
}

fn watch_updates(app: AppHandle) {
    if cfg!(debug_assertions) {
        return; // `tauri dev` builds aren't bundles: nothing to update
    }
    std::thread::spawn(move || {
        std::thread::sleep(Duration::from_secs(5)); // let the window open first
        loop {
            match tauri::async_runtime::block_on(update_once(&app)) {
                Ok(true) => return,
                Ok(false) => {}
                Err(e) => eprintln!("update check failed: {e}"),
            }
            std::thread::sleep(UPDATE_EVERY);
        }
    });
}

fn main() {
    tauri::Builder::default()
        .plugin(tauri_plugin_single_instance::init(|app, args, cwd| {
            if let Some(path) = file_arg(&args, Some(cwd.as_str())) {
                open_file(app, path);
            }
            if let Some(w) = app.get_webview_window(MAIN) {
                let _ = w.unminimize();
                let _ = w.show();
                let _ = w.set_focus();
            }
        }))
        .plugin(
            tauri_plugin_window_state::Builder::default()
                .with_state_flags(StateFlags::all() & !StateFlags::VISIBLE)
                .build(),
        )
        .plugin(tauri_plugin_opener::init())
        .plugin(tauri_plugin_dialog::init())
        .plugin(tauri_plugin_updater::Builder::new().build())
        .invoke_handler(tauri::generate_handler![boot, connect, use_local, back])
        .setup(|app| {
            let handle = app.handle().clone();
            let saved = load_settings(&handle);
            let server = saved.server.as_deref().and_then(|s| core::normalize(s).ok());
            let direct = server.is_none() && saved.local_only;

            let front = Front::start(FrontConfig {
                server: server.as_ref().map(core::display),
                static_dir: static_dir(&handle),
                recents: saved.files,
                allow_paths: false,
                port: 0,
                host: Arc::new(Host { app: handle.clone() }),
            })?;
            let mut front_origin = Url::parse(&front.url())?;
            front_origin.set_query(None);
            front_origin.set_path("/");
            let shell = Url::parse(if cfg!(windows) {
                "http://tauri.localhost/"
            } else {
                "tauri://localhost/"
            })?;
            let args: Vec<String> = std::env::args().collect();
            let argv_file = file_arg(&args, None);
            handle.manage(AppState {
                front,
                front_origin,
                shell,
                server: Mutex::new(server),
                offline: AtomicBool::new(false),
                shown: AtomicBool::new(false),
                pending: Mutex::new(None),
            });
            if let Some(path) = argv_file {
                // Before the window exists: the page opens once the front has loaded.
                let state = handle.state::<AppState>();
                match state.front.open_path(&path) {
                    Ok(root) => *state.pending.lock().unwrap_or_else(|e| e.into_inner()) = Some(root),
                    Err(e) => report(&handle, &e),
                }
            }
            build_main(&handle, direct)?;
            watch_server(handle.clone());
            watch_updates(handle.clone());
            Ok(())
        })
        .run(tauri::generate_context!())
        .expect("error while running Carnet");
}
