use serde::{Deserialize, Serialize};
use std::path::{Path, PathBuf};

/// Kind of artifact the user dropped into the studio.
#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(rename_all = "lowercase")]
pub enum AssetKind {
    /// A triangulated mesh (STL). Rendered directly in the viewport.
    Mesh,
    /// A STEP/STP part. Carries the modelling history we want to learn from.
    Step,
    /// A SolidWorks part (`.SLDPRT`) - native feature tree inside.
    SwPart,
    /// A SolidWorks assembly (`.SLDASM`).
    SwAssembly,
    /// A SolidWorks drawing (`.SLDDRW`).
    SwDrawing,
    /// A feature-tree export from SolidWorks: the true modelling history,
    /// taken from inside the document rather than inferred from its geometry.
    History,
    /// An image used as conditioning input.
    Image,
    /// A video used as conditioning input.
    Video,
    /// Anything we keep but do not yet understand.
    Other,
}

/// One step in how a document was read or built: a short operation, what it
/// found, and any sub-steps. Rendered as a tree in the studio, so the whole
/// path from upload to result is visible.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Action {
    pub step: String,
    pub detail: String,
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub children: Vec<Action>,
}

impl Action {
    pub fn new(step: impl Into<String>, detail: impl Into<String>) -> Self {
        Self {
            step: step.into(),
            detail: detail.into(),
            children: Vec::new(),
        }
    }

    pub fn with(mut self, children: Vec<Action>) -> Self {
        self.children = children;
        self
    }
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Asset {
    pub id: String,
    pub name: String,
    pub ext: String,
    pub kind: AssetKind,
    pub size: u64,
    pub uploaded_at: String,
    /// Which door the file came in by: `sldworks`, `step`, `image`, `view`,
    /// `drawing` or `other`. It is what the two bulk upload lanes write, and it
    /// is how the studio and the trainer tell a part from a picture of one.
    #[serde(default)]
    pub lane: String,
    /// Set when the artifact was indexed from a folder rather than uploaded: the
    /// absolute path of the file where it lives. Nothing is copied, so pointing
    /// the studio at a 50 GB folder costs nothing.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub source_path: Option<String>,
    /// The folder source this came from, when it came from one.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub source_id: Option<String>,
    /// Triangle count, when the artifact is a mesh.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub triangles: Option<usize>,
    /// Axis-aligned bounding box as [min_x, min_y, min_z, max_x, max_y, max_z].
    #[serde(skip_serializing_if = "Option::is_none")]
    pub bbox: Option<[f32; 6]>,
    /// Free-form header we pulled out of a STEP file (schema, product name).
    #[serde(skip_serializing_if = "Option::is_none")]
    pub header: Option<String>,
    /// What the B-rep says about how the part was built.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub step: Option<crate::step::Summary>,
    /// What a SolidWorks document turned out to contain: its streams, and its
    /// embedded preview.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub catalogue: Option<crate::sldworks::Catalogue>,
    /// How the artifact was processed, step by step, as a tree the studio draws
    /// for every kind: uploaded, inspected, and what was found.
    #[serde(default, skip_serializing_if = "Vec::is_empty")]
    pub actions: Vec<Action>,
}

impl Asset {
    /// Is this a SolidWorks document of some kind?
    pub fn is_solidworks(&self) -> bool {
        matches!(
            self.kind,
            AssetKind::SwPart | AssetKind::SwAssembly | AssetKind::SwDrawing
        )
    }

    /// Where this artifact's bytes are. One accessor for the whole API, because
    /// an indexed file stays where the user keeps it while an uploaded one lives
    /// in the studio's own store.
    pub fn bytes_path(&self, root: &Path) -> PathBuf {
        match &self.source_path {
            Some(p) => PathBuf::from(p),
            None => assets_dir(root).join(format!("{}.{}", self.id, self.ext)),
        }
    }

    /// Was this indexed in place rather than copied in?
    pub fn is_referenced(&self) -> bool {
        self.source_path.is_some()
    }
}

/// A folder of training data the user pointed the studio at.
///
/// A source is an *index*, never a copy: files are read where they live, so
/// pointing at a large folder costs nothing and removing a source never touches
/// the user's files. The trade is that moving or renaming them behind the
/// studio's back breaks the index, which is why a source can be re-scanned.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Source {
    pub id: String,
    /// Absolute path to the folder.
    pub path: String,
    /// What to call it in the interface: the folder's own name unless the user
    /// says otherwise.
    pub label: String,
    pub state: SourceState,
    /// Files the last scan understood.
    pub indexed: usize,
    /// Files it walked past because nothing here reads them.
    pub skipped: usize,
    /// Total bytes of the indexed files: the honest 'physical size of the data'.
    pub bytes: u64,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub last_scan: Option<String>,
    pub added_at: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(rename_all = "lowercase")]
pub enum SourceState {
    Idle,
    Scanning,
    Ready,
    Error,
}

/// How many folders one studio watches. Ten covers how people actually keep
/// data - a parts library, a drawings share, a captures folder - without the
/// panel turning into a file manager.
pub const MAX_SOURCES: usize = 10;

/// A base model the user points the studio at, or a model they define themselves.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct BaseModel {
    pub id: String,
    pub name: String,
    /// `base` = an existing pretrained model; `custom` = a user-defined architecture.
    pub kind: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub params: Option<u64>,
    /// Architecture family, e.g. `Qwen3-VL`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub architecture: Option<String>,
    /// Quantization method, e.g. `bitsandbytes nf4`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub quantization: Option<String>,
    /// Compute dtype, e.g. `bfloat16`.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub dtype: Option<String>,
    /// Context window in tokens.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub context_tokens: Option<u64>,
    /// Transformer layers.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub layers: Option<u32>,
    /// Hidden size.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub hidden_size: Option<u32>,
    /// Attention heads.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub heads: Option<u32>,
    /// Key/value heads (GQA).
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub kv_heads: Option<u32>,
    /// Vocabulary size.
    #[serde(default, skip_serializing_if = "Option::is_none")]
    pub vocab_size: Option<u64>,
    #[serde(default)]
    pub notes: String,
    pub created_at: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Dataset {
    pub id: String,
    pub name: String,
    pub asset_ids: Vec<String>,
    pub created_at: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct LogLine {
    pub at: String,
    pub level: String,
    pub message: String,
}

#[derive(Debug, Clone, Serialize, Deserialize, PartialEq)]
#[serde(rename_all = "lowercase")]
pub enum RunStatus {
    Queued,
    Running,
    Succeeded,
    Failed,
    Cancelled,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Run {
    pub id: String,
    pub name: String,
    pub base_model_id: String,
    pub dataset_id: String,
    pub status: RunStatus,
    pub stage: String,
    pub progress: f32,
    pub log: Vec<LogLine>,
    pub created_at: String,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub finished_at: Option<String>,
    /// Checkpoints or reports the run produced.
    #[serde(default)]
    pub outputs: Vec<String>,
    /// The reward curve the trainer reported, step by step, so the studio can
    /// draw what training is doing while it is still doing it.
    #[serde(default)]
    pub curve: Vec<CurvePoint>,
    /// What the trainer concluded. A run that hit its ceiling without
    /// converging is not a converged run and must never be reported as one, so
    /// the verdict is recorded rather than inferred from the status.
    #[serde(default)]
    pub note: String,
}

/// One point on a run's reward curve, as its trainer reports it.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CurvePoint {
    pub step: u64,
    /// The mean reward of the group sampled at this step.
    pub reward: f64,
    /// The moving average the convergence test actually watches.
    #[serde(default)]
    pub mean: f64,
    /// Which curriculum stage this step belongs to.
    #[serde(default)]
    pub stage: u32,
    /// The best single program score seen so far.
    #[serde(default)]
    pub best: f64,
}

/// One term in the reward a training run is paid with.
///
/// A reward is data, not code: the user can add, weight, disable and re-tune
/// them without a rebuild, because what a model is paid for is the single most
/// consequential choice in the whole system and it should not be buried in a
/// training script.
#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct Reward {
    pub id: String,
    pub name: String,
    /// `geometry`, `recorded_history`, `simplicity` or `scale`.
    pub kind: String,
    pub weight: f64,
    /// A disabled reward is left in place but does not vote. Turning one off is
    /// the most common thing to want while tuning, and deleting it would lose
    /// the setting.
    #[serde(default = "enabled_default")]
    pub enabled: bool,
    /// Kind-specific settings, so a reward can be tuned without a code change.
    #[serde(default)]
    pub params: serde_json::Value,
    pub created_at: String,
}

fn enabled_default() -> bool {
    true
}

/// What is serving answers right now.
///
/// Deliberately a single record rather than a flag on every run. "Which run is
/// live" has exactly one answer, and a flag would let two runs claim it at once
/// with nothing to say which one the studio would actually use.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct Deployment {
    pub run_id: String,
    /// Absolute path to the adapter the run produced.
    pub adapter: String,
    /// The base model it was adapted from, by name, so the record reads on its
    /// own after the model row itself is gone.
    pub base_model: String,
    /// The base model's id, so a deployment can say which weights the adapter
    /// belongs to. A LoRA adapter is meaningless against a different base, and
    /// without this the vision command falls back to its own default model.
    #[serde(default)]
    pub base_model_id: String,
    pub deployed_at: String,
}

/// Everything the studio knows, persisted as one JSON document.
#[derive(Debug, Clone, Default, Serialize, Deserialize)]
pub struct Db {
    #[serde(default)]
    pub assets: Vec<Asset>,
    /// Folders of training data. Referenced, never copied.
    #[serde(default)]
    pub sources: Vec<Source>,
    #[serde(default)]
    pub models: Vec<BaseModel>,
    /// The reward a run is paid with. Seeded with defaults on first load.
    #[serde(default)]
    pub rewards: Vec<Reward>,
    #[serde(default)]
    pub datasets: Vec<Dataset>,
    #[serde(default)]
    pub runs: Vec<Run>,
    /// The run whose adapter is answering. One at a time, by construction.
    #[serde(default)]
    pub deployment: Option<Deployment>,
}

impl Db {
    pub fn load(root: &Path) -> Db {
        let path = db_path(root);
        match std::fs::read(&path) {
            Ok(bytes) => serde_json::from_slice(&bytes).unwrap_or_else(|e| {
                tracing::error!("db is corrupt ({}), starting fresh", e);
                Db::default()
            }),
            Err(_) => Db::default(),
        }
    }

    pub fn save(&self, root: &Path) -> std::io::Result<()> {
        std::fs::create_dir_all(root)?;
        let bytes = serde_json::to_vec_pretty(self)?;
        let tmp = db_path(root).with_extension("json.tmp");
        std::fs::write(&tmp, bytes)?;
        std::fs::rename(&tmp, db_path(root))?;
        Ok(())
    }

    pub fn asset(&self, id: &str) -> Option<&Asset> {
        self.assets.iter().find(|a| a.id == id)
    }
}

/// Scan a `models/` folder for weight directories and register any that are not
/// registered yet.
///
/// Registration used to be hand-typed architecture specs, which is exactly the
/// kind of thing that produces duplicate rows and typos. Each weights folder's
/// own `config.json` already knows its architecture, quantization and context
/// length, so reading that is more honest than typing it. A model already
/// registered under the same folder name is left alone, so manual edits survive.
pub fn discover_models(dir: &Path, db: &mut Db) -> usize {
    let mut added = 0;
    let entries = match std::fs::read_dir(dir) {
        Ok(e) => e,
        Err(_) => return 0,
    };
    for entry in entries.flatten() {
        let path = entry.path();
        if !path.is_dir() {
            continue;
        }
        let config_path = path.join("config.json");
        let Ok(bytes) = std::fs::read(&config_path) else {
            continue;
        };
        let Ok(config) = serde_json::from_slice::<serde_json::Value>(&bytes) else {
            continue;
        };
        let name = entry.file_name().to_string_lossy().to_string();
        if db.models.iter().any(|m| m.name == name) {
            continue;
        }
        let model_type = config
            .get("model_type")
            .and_then(|v| v.as_str())
            .unwrap_or("");
        let architectures = config
            .get("architectures")
            .and_then(|a| a.as_array())
            .and_then(|a| a.first())
            .and_then(|a| a.as_str())
            .unwrap_or("");
        let is_vision = config.get("vision_config").is_some()
            || architectures.contains("VL")
            || model_type.contains("vl");
        let quantization = config.get("quantization_config").map(|q| {
            let method = q
                .get("quant_method")
                .and_then(|v| v.as_str())
                .unwrap_or("quantized");
            match q.get("bnb_4bit_quant_type").and_then(|v| v.as_str()) {
                Some(qtype) => format!("{method} {qtype}"),
                None => method.to_string(),
            }
        });
        let context_tokens = config
            .get("max_position_embeddings")
            .or_else(|| {
                config
                    .get("text_config")
                    .and_then(|t| t.get("max_position_embeddings"))
            })
            .and_then(|v| v.as_u64());
        db.models.push(BaseModel {
            id: uuid::Uuid::new_v4().to_string(),
            name,
            kind: if is_vision { "vision" } else { "base" }.to_string(),
            params: None,
            architecture: if model_type.is_empty() {
                None
            } else {
                Some(model_type.to_string())
            },
            quantization,
            dtype: None,
            context_tokens,
            layers: None,
            hidden_size: None,
            heads: None,
            kv_heads: None,
            vocab_size: None,
            notes: format!("discovered from {}", config_path.display()),
            created_at: now(),
        });
        added += 1;
    }
    added
}

/// Collapse registry rows that share a name. The registry grew by hand, so it
/// ended up with the same model registered two or three times; every run and
/// the deployment then had to guess which row was real. The row to keep is the
/// one the deployment points at, else the oldest - the others are removed.
pub fn dedupe_models(db: &mut Db) -> usize {
    let deployed_id = db.deployment.as_ref().map(|d| d.base_model_id.clone());
    // Decide, per name, which row survives: the one the deployment points at if
    // there is one, else the oldest row with that name.
    let mut survivor: std::collections::HashMap<String, usize> =
        std::collections::HashMap::new();
    for (i, m) in db.models.iter().enumerate() {
        match survivor.get(&m.name) {
            None => {
                survivor.insert(m.name.clone(), i);
            }
            Some(&cur) => {
                let is_deployed = |id: &str| {
                    deployed_id.as_deref() == Some(id)
                };
                let replace = if is_deployed(&m.id) && !is_deployed(&db.models[cur].id) {
                    true
                } else if is_deployed(&m.id) == is_deployed(&db.models[cur].id) {
                    // same standing: keep the older row
                    db.models[cur].created_at > m.created_at
                } else {
                    false
                };
                if replace {
                    survivor.insert(m.name.clone(), i);
                }
            }
        }
    }
    let survivors: std::collections::HashSet<usize> = survivor.into_values().collect();
    let before = db.models.len();
    let mut next = 0;
    db.models.retain(|_| {
        let keep = survivors.contains(&next);
        next += 1;
        keep
    });
    before - db.models.len()
}

pub fn db_path(root: &Path) -> PathBuf {
    root.join("db.json")
}

pub fn assets_dir(root: &Path) -> PathBuf {
    root.join("assets")
}

/// Where an artifact's extracted preview image lives. The format is worked out
/// from the bytes when it is served, so no extension is needed here.
pub fn preview_path(root: &Path, id: &str) -> PathBuf {
    assets_dir(root).join(format!("{id}.preview"))
}

pub fn now() -> String {
    chrono::Utc::now().to_rfc3339_opts(chrono::SecondsFormat::Secs, true)
}

pub fn classify(name: &str) -> (String, AssetKind) {
    let ext = Path::new(name)
        .extension()
        .and_then(|e| e.to_str())
        .unwrap_or("")
        .to_ascii_lowercase();
    let kind = match ext.as_str() {
        "stl" => AssetKind::Mesh,
        "step" | "stp" => AssetKind::Step,
        "sldprt" => AssetKind::SwPart,
        "sldasm" => AssetKind::SwAssembly,
        "slddrw" => AssetKind::SwDrawing,
        "json" => AssetKind::History,
        "png" | "jpg" | "jpeg" | "webp" | "gif" => AssetKind::Image,
        "mp4" | "mov" | "webm" => AssetKind::Video,
        _ => AssetKind::Other,
    };
    (ext, kind)
}

/// The upload lane a file belongs to when the browser does not say.
///
/// The studio has two bulk lanes - SolidWorks documents and STEP files - plus
/// pictures; the lane is what a dataset is actually made of, so it is recorded
/// rather than guessed again later.
pub fn lane_for(ext: &str, kind: &AssetKind) -> &'static str {
    match ext {
        "sldprt" | "sldasm" | "slddrw" => "sldworks",
        "step" | "stp" => "step",
        "png" | "jpg" | "jpeg" | "webp" | "gif" | "bmp" => "image",
        _ => match kind {
            AssetKind::SwPart | AssetKind::SwAssembly | AssetKind::SwDrawing => "sldworks",
            AssetKind::Step => "step",
            AssetKind::Image => "image",
            _ => "other",
        },
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn model(id: &str, name: &str, created: &str) -> BaseModel {
        BaseModel {
            id: id.to_string(),
            name: name.to_string(),
            kind: "vision".to_string(),
            params: None,
            architecture: None,
            quantization: None,
            dtype: None,
            context_tokens: None,
            layers: None,
            hidden_size: None,
            heads: None,
            kv_heads: None,
            vocab_size: None,
            notes: String::new(),
            created_at: created.to_string(),
        }
    }

    fn db() -> Db {
        Db {
            assets: vec![],
            sources: vec![],
            models: vec![],
            rewards: vec![],
            datasets: vec![],
            runs: vec![],
            deployment: None,
        }
    }

    #[test]
    fn duplicate_names_collapse_keeping_the_oldest() {
        let mut db = db();
        db.models = vec![
            model("a", "Qwen3-VL-4B-Instruct", "2026-11-20T00:00:00Z"),
            model("b", "Qwen3-VL-4B-Instruct", "2026-11-30T00:00:00Z"),
            model("c", "other-model", "2026-11-30T00:00:00Z"),
        ];
        assert_eq!(dedupe_models(&mut db), 1);
        assert_eq!(db.models[0].id, "a");
        assert_eq!(db.models[1].name, "other-model");
    }

    #[test]
    fn the_deployed_row_survives_even_when_it_is_newer() {
        let mut db = db();
        db.models = vec![
            model("old", "Qwen3-VL-4B-Instruct", "2026-11-20T00:00:00Z"),
            model("new", "Qwen3-VL-4B-Instruct", "2026-11-30T00:00:00Z"),
        ];
        db.deployment = Some(Deployment {
            run_id: "r".into(),
            adapter: "a".into(),
            base_model: "Qwen3-VL-4B-Instruct".into(),
            base_model_id: "new".into(),
            deployed_at: "2026-12-01T00:00:00Z".into(),
        });
        assert_eq!(dedupe_models(&mut db), 1);
        assert_eq!(db.models[0].id, "new");
    }

    #[test]
    fn distinct_names_are_untouched() {
        let mut db = db();
        db.models = vec![
            model("a", "one", "2026-11-20T00:00:00Z"),
            model("b", "two", "2026-11-20T00:00:00Z"),
        ];
        assert_eq!(dedupe_models(&mut db), 0);
        assert_eq!(db.models.len(), 2);
    }
}
