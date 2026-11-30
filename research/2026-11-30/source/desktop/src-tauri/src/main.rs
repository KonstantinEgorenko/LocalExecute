#![cfg_attr(not(debug_assertions), windows_subsystem = "windows")]

use serde::Deserialize;
use serde_json::Value;
use sha2::{Digest, Sha256};
use std::{
    fs,
    io::{Read, Write},
    os::windows::process::CommandExt,
    path::{Path, PathBuf},
    process::{Command, Stdio},
    thread,
    time::{Duration, Instant},
};

const CORE_ROOT: &str = env!("SWARM_DESKTOP_CORE");
const PYTHON_HASH: &str = "4d6f5f81a4bca11191c4c7c6b43632694d0a4ce74e068619d8fdc161d469859a";
const MAX_OUTPUT: u64 = 16 * 1024 * 1024;

#[derive(Deserialize)]
#[serde(rename_all = "kebab-case")]
enum Assurance {
    Independent,
    PublicOnly,
}

impl Assurance {
    fn flag(&self) -> &'static str {
        match self {
            Self::Independent => "--assurance=independent",
            Self::PublicOnly => "--assurance=public-only",
        }
    }
}

#[derive(Deserialize)]
#[serde(tag = "operation", rename_all = "snake_case")]
enum Request {
    Doctor,
    Setup,
    List,
    Projects,
    Models,
    Resources,
    Inspect { repository: String, objective: String, assurance: Assurance },
    Submit { repository: String, objective: String, assurance: Assurance, run_id: String, confirmed: bool },
    Status { run_id: String },
    Events { run_id: String, after: u64 },
    Stop { run_id: String },
    Result { run_id: String },
    Artifacts { run_id: String },
}

fn validated_run(id: String) -> Result<String, String> {
    if id.len() == 32 && id.bytes().all(|b| b.is_ascii_digit() || (b'a'..=b'f').contains(&b)) {
        Ok(id)
    } else {
        Err("INVALID_RUN_ID".into())
    }
}

impl Request {
    fn args(self) -> Result<Vec<String>, String> {
        let tokens = match self {
            Self::Doctor => vec!["doctor".into()],
            Self::Setup => vec!["setup".into()],
            Self::List => vec!["list".into()],
            Self::Projects => vec!["projects".into()],
            Self::Models => vec!["models".into()],
            Self::Resources => vec!["resources".into()],
            Self::Inspect { repository, objective, assurance } => vec![
                "inspect".into(), format!("--repo={repository}"), format!("--objective={objective}"),
                assurance.flag().into(),
            ],
            Self::Submit { repository, objective, assurance, run_id, confirmed } => {
                if !confirmed {
                    return Err("CONFIRMATION_REQUIRED".into());
                }
                vec![
                    "submit".into(), format!("--repo={repository}"), format!("--objective={objective}"),
                    assurance.flag().into(), format!("--request-id={}", validated_run(run_id)?),
                    "--confirm-execution".into(),
                ]
            }
            Self::Status { run_id } => vec!["status".into(), validated_run(run_id)?],
            Self::Events { run_id, after } => vec!["events".into(), validated_run(run_id)?, format!("--after={after}")],
            Self::Stop { run_id } => vec!["stop".into(), validated_run(run_id)?],
            Self::Result { run_id } => vec!["result".into(), validated_run(run_id)?],
            Self::Artifacts { run_id } => vec!["artifacts".into(), validated_run(run_id)?],
        };
        Ok(tokens)
    }
}

fn limited_read(reader: impl Read) -> std::io::Result<Vec<u8>> {
    let mut reader = reader;
    let mut data = Vec::new();
    reader.by_ref().take(MAX_OUTPUT + 1).read_to_end(&mut data)?;
    std::io::copy(&mut reader, &mut std::io::sink())?;
    Ok(data)
}

fn core(args: Vec<String>) -> Result<Value, String> {
    let root = Path::new(CORE_ROOT);
    let python = root.join("state/direct312-validated/Scripts/python.exe");
    let runtime = fs::read(&python).map_err(|_| "DIRECT_PYTHON_MISSING".to_string())?;
    if format!("{:x}", Sha256::digest(runtime)) != PYTHON_HASH
        || !root.join("scripts/swarm.ps1").is_file()
    {
        return Err("DIRECT_CORE_UNQUALIFIED".into());
    }
    let mut child = Command::new(python)
        .args(["-X", "utf8", "-E", "-B", "-s", "-m", "localexecute", "app", "--json-v1"])
        .args(args)
        .current_dir(root)
        .creation_flags(0x08000000) // CREATE_NO_WINDOW
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|e| format!("FACADE_START: {e}"))?;
    let stdout = child.stdout.take().ok_or("FACADE_PIPE")?;
    let output = thread::spawn(move || limited_read(stdout));
    let deadline = Instant::now() + Duration::from_secs(195);
    loop {
        if child.try_wait().map_err(|e| e.to_string())?.is_some() {
            break;
        }
        if Instant::now() >= deadline {
            let _ = child.kill();
            let _ = child.wait();
            return Err("FACADE_TIMEOUT".into());
        }
        thread::sleep(Duration::from_millis(40));
    }
    let data = output.join().map_err(|_| "FACADE_PIPE")?.map_err(|e| e.to_string())?;
    if data.len() as u64 > MAX_OUTPUT {
        return Err("FACADE_OUTPUT_TOO_LARGE".into());
    }
    let value: Value = serde_json::from_slice(&data).map_err(|e| format!("FACADE_JSON: {e}"))?;
    if value["schema_version"] != 1 {
        return Err("FACADE_SCHEMA_MISMATCH".into());
    }
    Ok(value["data"].clone())
}

#[tauri::command]
async fn application(request: Request) -> Result<Value, String> {
    let args = request.args()?;
    tauri::async_runtime::spawn_blocking(move || core(args)).await.map_err(|e| e.to_string())?
}

#[tauri::command]
async fn choose_repository() -> Result<Option<String>, String> {
    let selected = rfd::AsyncFileDialog::new().pick_folder().await;
    selected.map(|folder| folder.path().to_str().map(str::to_owned).ok_or("INVALID_REPOSITORY_PATH".into())).transpose()
}

fn artifact(run_id: String, kind: String) -> Result<(PathBuf, Vec<u8>), String> {
    let run_id = validated_run(run_id)?;
    let name = match kind.as_str() {
        "accepted_diff" => "accepted.diff",
        "public_diff" => "public.diff",
        "diagnostic_diff" => "worker.diff",
        "receipt" => "receipt.json",
        "summary" => "result.txt",
        "resources" => "resources.json",
        "public_verification" => "public-verification.json",
        _ => return Err("UNKNOWN_ARTIFACT".into()),
    };
    let rows = core(vec!["artifacts".into(), run_id.clone()])?;
    let row = rows.as_array().ok_or("ARTIFACTS_UNAVAILABLE")?.iter()
        .find(|row| row["kind"] == kind).ok_or("ARTIFACT_UNAVAILABLE")?;
    let directory = if kind == "diagnostic_diff" { "diagnostics" } else { "result" };
    let path = Path::new(CORE_ROOT).join("state/bootstrap-17/application").join(run_id).join(directory).join(name);
    if Path::new(row["path"].as_str().ok_or("INVALID_ARTIFACT_PATH")?) != path {
        return Err("INVALID_ARTIFACT_PATH".into());
    }
    // Canonicalize both parent and leaf to fail closed on a redirected file.
    let canonical = fs::canonicalize(&path).map_err(|e| e.to_string())?;
    let parent = fs::canonicalize(path.parent().ok_or("INVALID_ARTIFACT_PATH")?).map_err(|e| e.to_string())?;
    if canonical != parent.join(name) {
        return Err("INVALID_ARTIFACT_PATH".into());
    }
    let file = fs::File::open(&canonical).map_err(|e| e.to_string())?;
    let mut bytes = Vec::new();
    file.take(MAX_OUTPUT + 1).read_to_end(&mut bytes).map_err(|e| e.to_string())?;
    if bytes.len() as u64 > MAX_OUTPUT || row["sha256"] != format!("{:x}", Sha256::digest(&bytes)) {
        return Err("ARTIFACT_INTEGRITY_FAILED".into());
    }
    Ok((path, bytes))
}

#[tauri::command]
async fn preview(run_id: String, kind: String) -> Result<String, String> {
    tauri::async_runtime::spawn_blocking(move || {
        let (_, bytes) = artifact(run_id, kind)?;
        let text = String::from_utf8(bytes).map_err(|e| e.to_string())?;
        Ok(text.chars().take(32000).collect())
    }).await.map_err(|e| e.to_string())?
}

#[tauri::command]
async fn export(run_id: String, kind: String) -> Result<bool, String> {
    let (path, bytes) = tauri::async_runtime::spawn_blocking(move || artifact(run_id, kind))
        .await.map_err(|e| e.to_string())??;
    let name = path.file_name().and_then(|part| part.to_str()).ok_or("INVALID_ARTIFACT_PATH")?;
    let Some(destination) = rfd::AsyncFileDialog::new().set_file_name(name).save_file().await else {
        return Ok(false);
    };
    let mut file = fs::OpenOptions::new().write(true).create_new(true).open(destination.path())
        .map_err(|e| e.to_string())?;
    file.write_all(&bytes).map_err(|e| e.to_string())?;
    Ok(true)
}

fn main() {
    tauri::Builder::default()
        .invoke_handler(tauri::generate_handler![application, choose_repository, preview, export])
        .run(tauri::generate_context!())
        .expect("LocalExecute Desktop could not start");
}
