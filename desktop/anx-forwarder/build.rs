//! The Windows version resource (product, company, description, version) on `anx.exe`: an unsigned exe without
//! one looks like malware to more antivirus engines. The version is the desktop app's
//! (desktop/src-tauri/Cargo.toml), so this crate never needs its own bump.
fn desktop_version() -> String {
    let text = std::fs::read_to_string("../src-tauri/Cargo.toml").unwrap_or_default();
    let mut in_package = false;
    for line in text.lines() {
        let line = line.trim();
        if line.starts_with('[') { in_package = line == "[package]"; continue; }
        if in_package {
            if let Some(value) = line.strip_prefix("version").map(str::trim).and_then(|rest| rest.strip_prefix('=')) {
                return value.trim().trim_matches('"').to_string();
            }
        }
    }
    "0.0.0".into()
}

fn main() {
    println!("cargo:rerun-if-changed=../src-tauri/Cargo.toml");
    println!("cargo:rerun-if-changed=build.rs");
    if std::env::var("CARGO_CFG_TARGET_OS").as_deref() != Ok("windows") { return; }
    #[cfg(windows)]
    {
        let version = desktop_version();
        let numbers: Vec<u32> = version.split(['.', '-']).take(3).map(|part| part.parse().unwrap_or(0)).collect();
        let quad = format!("{},{},{},0", numbers.first().unwrap_or(&0), numbers.get(1).unwrap_or(&0), numbers.get(2).unwrap_or(&0));
        let rc = format!(concat!(
            "1 VERSIONINFO\nFILEVERSION {quad}\nPRODUCTVERSION {quad}\nFILEOS 0x40004\nFILETYPE 0x1\nBEGIN\n",
            "  BLOCK \"StringFileInfo\"\n  BEGIN\n    BLOCK \"040904B0\"\n    BEGIN\n",
            "      VALUE \"CompanyName\", \"Agent Nexus\"\n",
            "      VALUE \"FileDescription\", \"Agent Nexus command line (anx)\"\n",
            "      VALUE \"FileVersion\", \"{version}\"\n",
            "      VALUE \"InternalName\", \"anx\"\n",
            "      VALUE \"OriginalFilename\", \"anx.exe\"\n",
            "      VALUE \"ProductName\", \"Agent Nexus\"\n",
            "      VALUE \"ProductVersion\", \"{version}\"\n",
            "      VALUE \"LegalCopyright\", \"Apache-2.0\"\n",
            "    END\n  END\n  BLOCK \"VarFileInfo\"\n  BEGIN\n    VALUE \"Translation\", 0x409, 1200\n  END\nEND\n"),
            quad = quad, version = version);
        let path = std::path::PathBuf::from(std::env::var_os("OUT_DIR").unwrap()).join("anx.rc");
        std::fs::write(&path, rc).expect("anx.rc");
        embed_resource::compile(&path, embed_resource::NONE).manifest_optional().expect("version resource");
    }
    #[cfg(not(windows))]
    let _ = desktop_version;
}
