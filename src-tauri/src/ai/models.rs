//! Local model registry and installed-state scan for the VoxLab Models directory.
//! Models are never bundled and never downloaded implicitly (Gate E §3).

use serde::Serialize;
use std::path::Path;

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ModelSpec {
    pub id: &'static str,
    pub kind: &'static str,    // "asr" | "tts"
    pub engine: &'static str,  // "faster-whisper" | "omnivoice" | "chatterbox" | "qwen"
    pub runtime: &'static str, // sidecar runtime that can load it
    pub display_name: &'static str,
    pub approx_size_mb: u32,
    pub required_files: &'static [&'static str],
}

#[derive(Debug, Clone, Serialize)]
#[serde(rename_all = "camelCase")]
pub struct ModelStatus {
    #[serde(flatten)]
    pub spec: ModelSpec,
    pub path: String,
    pub installed: bool,
    pub weights_installed: bool,
    pub runtime_installed: bool,
    pub requires_cuda: bool,
    pub missing_files: Vec<String>,
    pub size_on_disk_mb: u64,
}

pub const MODELS: &[ModelSpec] = &[
    ModelSpec {
        id: "faster-whisper-large-v3-turbo",
        kind: "asr",
        engine: "faster-whisper",
        runtime: "core",
        display_name: "Whisper Large V3 Turbo",
        approx_size_mb: 1600,
        required_files: &["model.bin", "config.json", "tokenizer.json", "vocabulary.txt"],
    },
    ModelSpec {
        id: "faster-whisper-large-v3",
        kind: "asr",
        engine: "faster-whisper",
        runtime: "core",
        display_name: "Whisper Large V3",
        approx_size_mb: 3100,
        required_files: &["model.bin", "config.json", "tokenizer.json", "vocabulary.txt"],
    },
    ModelSpec {
        id: "faster-whisper-medium",
        kind: "asr",
        engine: "faster-whisper",
        runtime: "core",
        display_name: "Whisper Medium",
        approx_size_mb: 1500,
        required_files: &["model.bin", "config.json", "tokenizer.json", "vocabulary.txt"],
    },
    ModelSpec {
        id: "faster-whisper-small",
        kind: "asr",
        engine: "faster-whisper",
        runtime: "core",
        display_name: "Whisper Small",
        approx_size_mb: 464,
        required_files: &["model.bin", "config.json", "tokenizer.json", "vocabulary.txt"],
    },
    ModelSpec {
        id: "mms-300m-1130-forced-aligner",
        kind: "aligner",
        engine: "ctc",
        runtime: "core",
        display_name: "MMS-300M CTC Forced Aligner",
        approx_size_mb: 1205,
        required_files: &[
            "config.json",
            "model.safetensors",
            "preprocessor_config.json",
            "tokenizer_config.json",
            "vocab.json",
        ],
    },
    ModelSpec {
        id: "omnivoice",
        kind: "tts",
        engine: "omnivoice",
        runtime: "core",
        display_name: "OmniVoice",
        approx_size_mb: 3116,
        required_files: &["config.json", "model.safetensors", "tokenizer.json", "audio_tokenizer/model.safetensors", "audio_tokenizer/LICENSE"],
    },
    ModelSpec {
        id: "chatterbox-turbo",
        kind: "tts",
        engine: "chatterbox",
        runtime: "chatterbox",
        display_name: "Chatterbox Turbo",
        approx_size_mb: 2849,
        required_files: &[
            "ve.safetensors", "t3_turbo_v1.safetensors", "s3gen_meanflow.safetensors", "vocab.json", "merges.txt",
            "tokenizer_config.json", "special_tokens_map.json", "added_tokens.json", "conds.pt",
        ],
    },
    ModelSpec {
        id: "qwen3-tts-1.7b-base",
        kind: "tts",
        engine: "qwen",
        runtime: "qwen",
        display_name: "Qwen3-TTS 1.7B Base",
        approx_size_mb: 4334,
        required_files: &[
            "config.json", "generation_config.json", "model.safetensors", "vocab.json", "merges.txt",
            "tokenizer_config.json", "preprocessor_config.json", "speech_tokenizer/model.safetensors",
            "speech_tokenizer/config.json",
        ],
    },
];

pub fn decode_model_source_repo(model_id: &str) -> Option<String> {
    let raw = crate::security::obf::decode_ai_model_repos_json();
    let val: serde_json::Value = serde_json::from_slice(raw.as_bytes()).ok()?;
    val.get(model_id)?.as_str().map(|s| s.to_string())
}

fn dir_size(path: &Path) -> u64 {
    let Ok(entries) = std::fs::read_dir(path) else { return 0 };
    entries
        .flatten()
        .map(|e| match e.metadata() {
            Ok(m) if m.is_dir() => dir_size(&e.path()),
            Ok(m) => m.len(),
            Err(_) => 0,
        })
        .sum()
}

pub fn engine_marker_package(engine: &str) -> String {
    let raw = crate::security::obf::decode_ai_runtime_specs_json();
    if let Ok(val) = serde_json::from_slice::<serde_json::Value>(raw.as_bytes()) {
        if let Some(m) = val
            .get("markers")
            .and_then(|mk| mk.get(engine))
            .and_then(|v| v.as_str())
        {
            return m.to_string();
        }
    }
    engine.to_string()
}

pub fn engine_requires_cuda(engine: &str) -> bool {
    matches!(engine, "omnivoice" | "chatterbox" | "qwen")
}

fn runtime_venv_name(runtime: &str) -> &'static str {
    match runtime {
        "core" => ".venv",
        "chatterbox" => ".venv-chatterbox",
        "qwen" => ".venv-qwen",
        _ => ".venv",
    }
}

pub fn is_engine_runtime_installed(
    engine: &str,
    runtime: &str,
    app_data_dir: Option<&Path>,
    dev_sidecar_root: Option<&Path>,
) -> bool {
    let marker = engine_marker_package(engine);
    let mut sp_candidates = Vec::new();

    if let Some(app_data) = app_data_dir {
        sp_candidates.push(
            app_data
                .join("runtimes")
                .join(runtime)
                .join("Lib")
                .join("site-packages"),
        );
    }

    if let Ok(exe_path) = std::env::current_exe() {
        if let Some(exe_dir) = exe_path.parent() {
            sp_candidates.push(
                exe_dir
                    .join("data")
                    .join("runtimes")
                    .join(runtime)
                    .join("Lib")
                    .join("site-packages"),
            );
            let stem = format!("voxlab-sidecar-{}", runtime);
            sp_candidates.push(exe_dir.join("sidecar").join(&stem).join("site-packages"));
            sp_candidates.push(
                exe_dir
                    .join("sidecar")
                    .join(&stem)
                    .join("_internal")
                    .join("site-packages"),
            );
            sp_candidates.push(
                exe_dir
                    .join("resources")
                    .join("sidecar")
                    .join(&stem)
                    .join("site-packages"),
            );
            sp_candidates.push(
                exe_dir
                    .join("sidecar")
                    .join(runtime_venv_name(runtime))
                    .join("Lib")
                    .join("site-packages"),
            );
        }
    }

    if let Some(dev_root) = dev_sidecar_root {
        sp_candidates.push(
            dev_root
                .join(runtime_venv_name(runtime))
                .join("Lib")
                .join("site-packages"),
        );
    }

    sp_candidates.into_iter().any(|sp| {
        let pkg_dir = sp.join(&marker);
        let pkg_file = sp.join(format!("{}.py", marker));
        pkg_dir.is_dir() || pkg_file.is_file()
    })
}

pub fn scan(models_dir: &Path) -> Vec<ModelStatus> {
    scan_inner(models_dir, None, None, false)
}

pub fn scan_with_runtime(
    models_dir: &Path,
    app_data_dir: Option<&Path>,
    dev_sidecar_root: Option<&Path>,
) -> Vec<ModelStatus> {
    scan_inner(models_dir, app_data_dir, dev_sidecar_root, true)
}

fn scan_inner(
    models_dir: &Path,
    app_data_dir: Option<&Path>,
    dev_sidecar_root: Option<&Path>,
    check_runtime: bool,
) -> Vec<ModelStatus> {
    MODELS
        .iter()
        .map(|spec| {
            let dir = models_dir.join(spec.id);
            let missing: Vec<String> = spec
                .required_files
                .iter()
                .filter(|f| {
                    if **f == "vocabulary.txt" {
                        !dir.join("vocabulary.txt").is_file() && !dir.join("vocabulary.json").is_file()
                    } else {
                        !dir.join(f).is_file()
                    }
                })
                .map(|f| f.to_string())
                .collect();
            let weights_installed = missing.is_empty();
            let runtime_installed = if check_runtime {
                is_engine_runtime_installed(spec.engine, spec.runtime, app_data_dir, dev_sidecar_root)
            } else {
                true
            };
            ModelStatus {
                spec: spec.clone(),
                path: dir.to_string_lossy().to_string(),
                installed: weights_installed && runtime_installed,
                weights_installed,
                runtime_installed,
                requires_cuda: engine_requires_cuda(spec.engine),
                size_on_disk_mb: if dir.is_dir() { dir_size(&dir) / (1024 * 1024) } else { 0 },
                missing_files: missing,
            }
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn scan_reports_missing_and_installed() {
        let tmp = std::env::temp_dir().join(format!("voxlab-models-{}", std::process::id()));
        let _ = std::fs::remove_dir_all(&tmp);
        let whisper = tmp.join("faster-whisper-small");
        std::fs::create_dir_all(&whisper).unwrap();
        for f in ["model.bin", "config.json", "tokenizer.json", "vocabulary.txt"] {
            std::fs::write(whisper.join(f), b"x").unwrap();
        }
        let turbo = tmp.join("faster-whisper-large-v3-turbo");
        std::fs::create_dir_all(&turbo).unwrap();
        for f in ["model.bin", "config.json", "tokenizer.json", "vocabulary.json"] {
            std::fs::write(turbo.join(f), b"x").unwrap();
        }
        let result = scan(&tmp);
        let t = result.iter().find(|m| m.spec.id == "faster-whisper-large-v3-turbo").unwrap();
        assert!(t.installed && t.missing_files.is_empty());

        let w = result.iter().find(|m| m.spec.id == "faster-whisper-small").unwrap();
        assert!(w.installed && w.missing_files.is_empty());
        let o = result.iter().find(|m| m.spec.id == "omnivoice").unwrap();
        assert!(!o.installed);
        assert!(o.missing_files.contains(&"model.safetensors".to_string()));
        let c = result.iter().find(|m| m.spec.id == "chatterbox-turbo").unwrap();
        assert!(!c.installed && c.spec.runtime == "chatterbox");
        let q = result.iter().find(|m| m.spec.id == "qwen3-tts-1.7b-base").unwrap();
        assert!(!q.installed && q.spec.runtime == "qwen");
        let ctc = result.iter().find(|m| m.spec.id == "mms-300m-1130-forced-aligner").unwrap();
        assert!(!ctc.installed && ctc.spec.kind == "aligner" && ctc.spec.engine == "ctc" && ctc.spec.runtime == "core");
        assert!(ctc.missing_files.contains(&"model.safetensors".to_string()));
        std::fs::remove_dir_all(&tmp).unwrap();
    }
}
