// No console window behind the app in release builds.
#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

//! Carnet desktop: a native window around a Carnet server.
//!
//! The window first loads a small bundled page (`ui/`, the "shell") which
//! asks for the server address or explains why it can't be reached. Once
//! the server answers, the window navigates to it. The Carnet page itself
//! never gets access to Tauri's IPC: the only capability is bound to the
//! bundled shell, so a compromised server can't call native code.
//!
//! Updates come from the GitHub releases (`latest.json`, signed with the
//! updater key): checked at launch and every 6 hours, downloaded in the
//! background, then installed after the user agrees in a native dialog.

use std::{
    fs,
    path::PathBuf,
    sync::{atomic::AtomicBool, atomic::Ordering, Mutex},
    time::Duration,
};

use carnet_desktop_core::{self as core, Nav};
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

#[derive(Default, Serialize, Deserialize)]
struct Settings {
    server: Option<String>,
}

struct AppState {
    server: Mutex<Option<Url>>,
    shell: Mutex<Option<Url>>,
    shown: AtomicBool,
}

impl AppState {
    fn server(&self) -> Option<Url> {
        self.server.lock().unwrap().clone()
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

/// What the shell page should display.
#[derive(Serialize)]
#[serde(tag = "state", rename_all = "lowercase")]
enum Screen {
    /// Ask for an address (`error` explains a refused one).
    Setup {
        server: Option<String>,
        error: Option<String>,
        back: bool,
    },
    /// The saved server doesn't answer.
    Unreachable { server: String, error: String },
    /// Navigating to Carnet now.
    Opening { server: String },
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

fn go_to(window: &WebviewWindow, url: &Url) {
    let _ = window.navigate(url.clone());
}

fn shell_url(app: &AppHandle) -> Option<Url> {
    app.state::<AppState>().shell.lock().unwrap().clone()
}

fn show_settings(app: &AppHandle) {
    let (Some(window), Some(mut url)) = (app.get_webview_window(MAIN), shell_url(app)) else {
        return;
    };
    url.set_fragment(Some("settings"));
    go_to(&window, &url);
}

/// Called by the shell on load. `settings` = the user asked for the
/// settings screen (Ctrl+,), so don't jump straight back to Carnet.
#[tauri::command]
async fn boot(app: AppHandle, window: WebviewWindow, settings: bool) -> Screen {
    let state = app.state::<AppState>();
    let server = state.server();
    let shown = server.as_ref().map(core::display);
    if settings || server.is_none() {
        return Screen::Setup {
            back: server.is_some(),
            server: shown,
            error: None,
        };
    }
    let base = server.unwrap();
    let probe = base.clone();
    match tauri::async_runtime::spawn_blocking(move || check(&probe)).await {
        Ok(Ok(_)) => {
            go_to(&window, &base);
            Screen::Opening {
                server: core::display(&base),
            }
        }
        Ok(Err(code)) => Screen::Unreachable {
            server: core::display(&base),
            error: code.into(),
        },
        Err(_) => Screen::Unreachable {
            server: core::display(&base),
            error: "unreachable".into(),
        },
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
    save_settings(
        &app,
        &Settings {
            server: Some(core::display(&base)),
        },
    )?;
    *app.state::<AppState>().server.lock().unwrap() = Some(base.clone());
    go_to(&window, &base);
    Ok(Screen::Opening {
        server: core::display(&base),
    })
}

/// "Search the network": only ever started by the user from the start screen.
#[tauri::command]
async fn discover() -> Result<Vec<String>, String> {
    tauri::async_runtime::spawn_blocking(|| {
        use core::discover::{hosts, local_addresses, scan, PORTS};
        scan(&hosts(&local_addresses()), &PORTS)
    })
    .await
    .map_err(|_| "unreachable".to_string())
}

/// Leave the settings screen without changing anything.
#[tauri::command]
fn back(app: AppHandle, window: WebviewWindow) {
    if let Some(base) = app.state::<AppState>().server() {
        go_to(&window, &base);
    }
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

fn build_main(app: &AppHandle) -> tauri::Result<WebviewWindow> {
    let init = INIT_SCRIPT
        .replace("__VERSION__", env!("CARGO_PKG_VERSION"))
        .replace("__PLATFORM__", std::env::consts::OS)
        .replace("__SETTINGS__", core::SETTINGS_URL);

    let nav_app = app.clone();
    let popup_app = app.clone();

    let window = WebviewWindowBuilder::new(app, MAIN, WebviewUrl::App("index.html".into()))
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
            let shell = state.shell.lock().unwrap().clone();
            let Some(shell) = shell else { return true }; // first load of the shell itself
            match core::classify(url, state.server().as_ref(), &shell) {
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
            if payload.event() == PageLoadEvent::Finished {
                show_once(&window);
            }
        })
        .build()?;

    // Origin of the bundled start screen. Don't ask `window.url()`: right after
    // the build WebView2 still reports `about:blank`, which made the shell's own
    // navigation count as foreign (grey window + the browser opening tauri.localhost).
    let shell = Url::parse(if cfg!(windows) {
        "http://tauri.localhost/"
    } else {
        "tauri://localhost/"
    })
    .ok();
    *app.state::<AppState>().shell.lock().unwrap() = shell;

    // Never leave the user without a window if the page is slow to load.
    let late = window.clone();
    std::thread::spawn(move || {
        std::thread::sleep(Duration::from_secs(3));
        show_once(&late);
    });
    Ok(window)
}

// ---- updates ------------------------------------------------------------------------------------------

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
        .plugin(tauri_plugin_single_instance::init(|app, _args, _cwd| {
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
        .manage(AppState {
            server: Mutex::new(None),
            shell: Mutex::new(None),
            shown: AtomicBool::new(false),
        })
        .invoke_handler(tauri::generate_handler![boot, connect, discover, back])
        .setup(|app| {
            let handle = app.handle();
            let saved = load_settings(handle)
                .server
                .and_then(|s| core::normalize(&s).ok());
            *handle.state::<AppState>().server.lock().unwrap() = saved;
            build_main(handle)?;
            watch_updates(handle.clone());
            Ok(())
        })
        .run(tauri::generate_context!())
        .expect("error while running Carnet");
}
