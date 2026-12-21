fn main() {
    // The app's commands get an ACL: only a capability that grants `allow-<command>` (capabilities/shell.json,
    // the bundled start screen) can call them. The Carnet page is remote and gets no capability.
    tauri_build::try_build(
        tauri_build::Attributes::new().app_manifest(
            tauri_build::AppManifest::new().commands(&["boot", "connect", "use_local", "back"]),
        ),
    )
    .expect("tauri build script failed");
}

