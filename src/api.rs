//! HTTP API. JSON in, JSON out; one SSE stream carries live run progress.

use crate::model::{
    now, Asset, AssetKind, BaseModel, Dataset, Db, Run, RunStatus, Source, SourceState, MAX_SOURCES,
};
use crate::{ingest, stl, App};
use axum::body::{Body, Bytes};
use axum::extract::{Path, Query, State};
use axum::http::{header, HeaderMap, HeaderValue, StatusCode};
use axum::response::sse::{Event, KeepAlive, Sse};
use axum::response::{IntoResponse, Response};
use axum::Json;
use futures::StreamExt;
use serde::Deserialize;
use std::convert::Infallible;
use std::sync::Arc;
use tokio_stream::wrappers::BroadcastStream;

/// Everything the browser needs to render the whole studio on load.
async fn state(State(app): State<Arc<App>>) -> Json<Db> {
    Json(app.db.lock().unwrap().clone())
}

/// The pipeline the studio will run, so the UI can show the stages up front.
async fn trainer() -> Json<serde_json::Value> {
    use crate::pipeline::Trainer;
    let external = std::env::var("CADFORGE_TRAINER")
        .ok()
        .filter(|s| !s.trim().is_empty());
    // The ladder has to be what a run will actually do. With CADFORGE_TRAINER
    // set, every run is handed to that command and the simulated ladder below
    // never runs; showing it anyway would be eight stages of theatre.
    let stages: Vec<serde_json::Value> = match external.clone() {
        Some(cmd) => vec![serde_json::json!({
            "label": "External trainer",
            "detail": format!("the studio hands the manifest to `{cmd}` and streams its output"),
        })],
        None => crate::pipeline::DefaultTrainer
            .stages()
            .iter()
            .map(|s| serde_json::json!({ "label": s.label, "detail": s.detail }))
            .collect(),
    };
    Json(serde_json::json!({
        "name": crate::pipeline::trainer_name(&external),
        "external": external,
        "stages": stages,
    }))
}

#[derive(Deserialize)]
struct UploadQuery {
    name: String,
    /// Which bulk lane the file came in by. Optional: a file dropped straight on
    /// the viewport is classified from its extension instead.
    #[serde(default)]
    lane: Option<String>,
}

/// Upload one artifact. The body is the raw file; the name arrives as a query
/// parameter, which keeps the upload path free of multipart parsing.
async fn upload_asset(
    State(app): State<Arc<App>>,
    Query(q): Query<UploadQuery>,
    body: Bytes,
) -> Result<Json<Asset>, ApiError> {
    let asset =
        ingest::upload(&app, &q.name, q.lane.clone(), &body).map_err(ApiError::bad_request)?;
    Ok(Json(asset))
}

/// The stream catalogue of a stored document.
///
/// Recomputed on demand when it is missing, so documents uploaded before they
/// could be read still work.
async fn asset_streams(
    State(app): State<Arc<App>>,
    Path(id): Path<String>,
) -> Result<Json<serde_json::Value>, ApiError> {
    let asset = {
        let db = app.db.lock().unwrap();
        db.asset(&id)
            .cloned()
            .ok_or_else(|| ApiError::not_found("asset"))?
    };

    if let Some(catalogue) = &asset.catalogue {
        return Ok(Json(serde_json::json!({
            "id": asset.id,
            "name": asset.name,
            "catalogue": catalogue,
            "preview_url": catalogue.preview.as_ref().map(|_| format!("/api/assets/{id}/preview")),
        })));
    }

    let ext = std::path::Path::new(&asset.name)
        .extension()
        .and_then(|e| e.to_str())
        .unwrap_or("")
        .to_ascii_lowercase();
    let path = asset.bytes_path(&app.root);
    let bytes = std::fs::read(&path).map_err(|_| ApiError::not_found("asset file"))?;
    let inspected = crate::sldworks::inspect(&bytes, &ext).map_err(ApiError::bad_request)?;

    if let Some(preview) = &inspected.preview {
        let ppath = crate::model::preview_path(&app.root, &asset.id);
        let _ = std::fs::write(&ppath, &preview.bytes);
    }
    let mut db = app.db.lock().unwrap();
    let updated = if let Some(a) = db.assets.iter_mut().find(|a| a.id == asset.id) {
        a.catalogue = Some(inspected.catalogue.clone());
        a.header = Some(inspected.catalogue.headline());
        a.actions = ingest::actions_for(a);
        Some(a.clone())
    } else {
        None
    };
    db.save(&app.root).map_err(ApiError::internal)?;
    drop(db);
    if let Some(a) = updated {
        let _ = app.asset_bus.send(a);
    }

    Ok(Json(serde_json::json!({
        "id": asset.id,
        "name": asset.name,
        "catalogue": inspected.catalogue,
        "preview_url": inspected.preview.as_ref().map(|_| format!("/api/assets/{id}/preview")),
    })))
}

/// The preview image extracted from a document, if it had one.
async fn asset_preview(
    State(app): State<Arc<App>>,
    Path(id): Path<String>,
) -> Result<impl IntoResponse, ApiError> {
    let stored = {
        let db = app.db.lock().unwrap();
        let asset = db.asset(&id).ok_or_else(|| ApiError::not_found("asset"))?;
        asset
            .catalogue
            .as_ref()
            .and_then(|c| c.preview.as_ref())
            .map(|p| p.content_type.clone())
    };
    let path = crate::model::preview_path(&app.root, &id);
    let bytes = std::fs::read(&path).map_err(|_| ApiError::not_found("preview image"))?;
    // Trust the bytes over the record: the file may outlive a stale catalogue.
    let content_type = crate::sldworks::sniff_image(&bytes)
        .map(|(_, ct)| ct.to_string())
        .or(stored)
        .unwrap_or_else(|| "application/octet-stream".to_string());
    Ok(([("content-type", content_type)], bytes))
}

/// Triangle soup for the viewport, as a flat float array.
async fn asset_mesh(
    State(app): State<Arc<App>>,
    Path(id): Path<String>,
) -> Result<Json<serde_json::Value>, ApiError> {
    let (path, meta) = {
        let db = app.db.lock().unwrap();
        let asset = db.asset(&id).ok_or_else(|| ApiError::not_found("asset"))?;
        (asset.bytes_path(&app.root), asset.clone())
    };
    let bytes = std::fs::read(&path).map_err(|_| ApiError::not_found("asset file"))?;
    let mesh = stl::parse(&bytes).map_err(ApiError::bad_request)?;
    Ok(Json(serde_json::json!({
        "id": meta.id,
        "triangles": mesh.triangles,
        "bbox": mesh.bbox,
        "positions": mesh.positions,
    })))
}

/// Which rebuild engines this machine has.
async fn engines() -> Json<serde_json::Value> {
    let freecad = crate::freecad::command();
    Json(serde_json::json!({
        "engines": [
            {
                "id": "native",
                "name": "cadforge native",
                "available": true,
                "note": "built in: extrudes a profile and drills holes. Cannot fillet."
            },
            {
                "id": "freecad",
                "name": "FreeCAD",
                "available": freecad.is_some(),
                "path": freecad,
                "note": "emits a FreeCAD macro and runs it; needs freecadcmd on PATH."
            }
        ]
    }))
}

#[derive(Deserialize)]
struct RebuildRequest {
    #[serde(default)]
    asset_id: Option<String>,
    #[serde(default)]
    program: Option<crate::ops::Program>,
    #[serde(default)]
    engine: Option<String>,
}

/// Rebuild a part from an operation program and say how close it came.
async fn rebuild(
    State(app): State<Arc<App>>,
    Json(body): Json<RebuildRequest>,
) -> Result<Json<serde_json::Value>, ApiError> {
    // Either we were handed a program, or we read one back out of a stored part.
    let (program, target) = match (&body.program, &body.asset_id) {
        (Some(p), _) => (p.clone(), None),
        (None, Some(id)) => {
            let (path, _) = asset_path(&app, id)?;
            let bytes = std::fs::read(&path).map_err(|_| ApiError::not_found("asset file"))?;
            let text = String::from_utf8_lossy(&bytes).into_owned();
            let analysis = crate::step::analyze(&text).map_err(ApiError::bad_request)?;
            let file = crate::step::StepFile::parse(&text).map_err(ApiError::bad_request)?;
            (crate::step::to_program(&file), Some(analysis.triangles))
        }
        (None, None) => return Err(ApiError::bad_request("give me an asset_id or a program")),
    };
    program.validate().map_err(ApiError::bad_request)?;

    let engine = body.engine.clone().unwrap_or_else(|| "native".into());
    let mut script = None;
    let mut ran = true;
    let mut note;
    let triangles;
    let ops_applied;

    match engine.as_str() {
        "native" => {
            let r = crate::solid::evaluate(&program).map_err(ApiError::bad_request)?;
            note = format!("{} face(s) built", r.solid.faces.len());
            triangles = r.solid.triangulate();
            ops_applied = r.ops_applied;
            if !r.warnings.is_empty() {
                note.push_str("; see warnings");
            }
            return Ok(Json(finish(
                app.as_ref(),
                program,
                engine,
                ran,
                ops_applied,
                r.warnings,
                triangles,
                target,
                script,
                note,
            )));
        }
        "freecad" => {
            let out_dir = app.root.join("rebuilds");
            let s = crate::freecad::script(&program, &out_dir).map_err(ApiError::bad_request)?;
            script = Some(s);
            if crate::freecad::command().is_none() {
                ran = false;
                note = "FreeCAD is not installed here, so the macro was generated but not run. It is returned in `script`.".into();
                return Ok(Json(finish(
                    app.as_ref(),
                    program,
                    engine,
                    ran,
                    0,
                    Vec::new(),
                    Vec::new(),
                    target,
                    script,
                    note,
                )));
            }
            let log = crate::freecad::run(&program, &out_dir).map_err(ApiError::bad_request)?;
            let stl_path = out_dir.join("rebuilt.stl");
            let bytes = std::fs::read(&stl_path).map_err(|e| {
                ApiError::internal(format!(
                    "FreeCAD did not produce {}: {e}",
                    stl_path.display()
                ))
            })?;
            let mesh = crate::stl::parse(&bytes).map_err(ApiError::internal)?;
            note = log.trim().to_string();
            triangles = mesh.positions;
            ops_applied = program.ops.len();
            return Ok(Json(finish(
                app.as_ref(),
                program,
                engine,
                ran,
                ops_applied,
                Vec::new(),
                triangles,
                target,
                script,
                note,
            )));
        }
        other => return Err(ApiError::bad_request(format!("unknown engine {other}"))),
    }
}

fn asset_path(app: &App, id: &str) -> Result<(std::path::PathBuf, String), ApiError> {
    let db = app.db.lock().unwrap();
    let asset = db.asset(id).ok_or_else(|| ApiError::not_found("asset"))?;
    Ok((asset.bytes_path(&app.root), asset.name.clone()))
}

/// Copy the named assets into a temp directory and write the manifest the
/// vision command reads: their images, in order, plus the prompt that came
/// with them. Returns the manifest path and the directory to clean up after.
fn stage_images(
    app: &App,
    ids: &[String],
    prompt: Option<&str>,
) -> Result<(std::path::PathBuf, std::path::PathBuf), ApiError> {
    let dir = std::env::temp_dir().join(format!("cadforge-images-{}", uuid::Uuid::new_v4()));
    std::fs::create_dir_all(&dir).map_err(|e| ApiError::bad_request(e.to_string()))?;
    let mut images = Vec::new();
    for (i, id) in ids.iter().enumerate() {
        let (path, _) = asset_path(app, id)?;
        let ext = path
            .extension()
            .and_then(|e| e.to_str())
            .unwrap_or("img")
            .to_string();
        let dst = dir.join(format!("image-{}.{ext}", i + 1));
        std::fs::copy(&path, &dst)
            .map_err(|e| ApiError::bad_request(format!("could not stage {id}: {e}")))?;
        images.push(dst.to_string_lossy().into_owned());
    }
    if images.is_empty() {
        return Err(ApiError::bad_request("none of the image_ids resolved to a file"));
    }
    let manifest = serde_json::json!({ "images": images, "prompt": prompt.unwrap_or("") });
    let mpath = dir.join("manifest.json");
    std::fs::write(
        &mpath,
        serde_json::to_string_pretty(&manifest).unwrap_or_default(),
    )
    .map_err(|e| ApiError::bad_request(e.to_string()))?;
    Ok((mpath, dir))
}

#[allow(clippy::too_many_arguments)]
fn finish(
    _app: &App,
    program: crate::ops::Program,
    engine: String,
    ran: bool,
    ops_applied: usize,
    warnings: Vec<String>,
    triangles: Vec<f32>,
    target: Option<Vec<f32>>,
    script: Option<String>,
    note: String,
) -> serde_json::Value {
    let score = match &target {
        Some(t) if !triangles.is_empty() => crate::score::compare(&triangles, t),
        _ => None,
    };
    let bounds = if triangles.is_empty() {
        None
    } else {
        let mut lo = [f32::MAX; 3];
        let mut hi = [f32::MIN; 3];
        for p in triangles.chunks_exact(3) {
            for k in 0..3 {
                lo[k] = lo[k].min(p[k]);
                hi[k] = hi[k].max(p[k]);
            }
        }
        Some((lo, hi))
    };
    let ops = program.op_names();
    serde_json::json!({
        "program": program,
        "ops": ops,
        "engine": engine,
        "ran": ran,
        "ops_applied": ops_applied,
        "warnings": warnings,
        "note": note,
        "script": script,
        "score": score,
        "bounds": bounds,
        "triangles": triangles,
    })
}

/// The build history reconstructed from a STEP part, plus a preview to draw.
async fn asset_history(
    State(app): State<Arc<App>>,
    Path(id): Path<String>,
) -> Result<Json<serde_json::Value>, ApiError> {
    let (path, meta) = {
        let db = app.db.lock().unwrap();
        let asset = db.asset(&id).ok_or_else(|| ApiError::not_found("asset"))?;
        (asset.bytes_path(&app.root), asset.clone())
    };
    let bytes = std::fs::read(&path).map_err(|_| ApiError::not_found("asset file"))?;
    let analysis =
        crate::step::analyze(&String::from_utf8_lossy(&bytes)).map_err(ApiError::bad_request)?;
    let (mode, positions) = if !analysis.triangles.is_empty() {
        ("triangles", analysis.triangles)
    } else if !analysis.points.is_empty() {
        ("points", analysis.points)
    } else {
        ("none", Vec::new())
    };
    Ok(Json(serde_json::json!({
        "id": meta.id,
        "name": meta.name,
        "summary": analysis.summary,
        "preview": { "mode": mode, "positions": positions },
    })))
}

/// Raw bytes back out, for download.
async fn asset_file(
    State(app): State<Arc<App>>,
    Path(id): Path<String>,
) -> Result<impl IntoResponse, ApiError> {
    let (path, name) = {
        let db = app.db.lock().unwrap();
        let asset = db.asset(&id).ok_or_else(|| ApiError::not_found("asset"))?;
        (asset.bytes_path(&app.root), asset.name.clone())
    };
    let bytes = std::fs::read(&path).map_err(|_| ApiError::not_found("asset file"))?;
    Ok((
        [(
            "content-disposition",
            format!("attachment; filename=\"{name}\""),
        )],
        bytes,
    ))
}

async fn delete_asset(
    State(app): State<Arc<App>>,
    Path(id): Path<String>,
) -> Result<StatusCode, ApiError> {
    let mut db = app.db.lock().unwrap();
    let before = db.assets.len();
    let (ext, referenced) = db
        .asset(&id)
        .map(|a| (a.ext.clone(), a.is_referenced()))
        .ok_or_else(|| ApiError::not_found("asset"))?;
    db.assets.retain(|a| a.id != id);
    if db.assets.len() == before {
        return Err(ApiError::not_found("asset"));
    }
    for ds in db.datasets.iter_mut() {
        ds.asset_ids.retain(|a| a != &id);
    }
    db.save(&app.root).map_err(ApiError::internal)?;
    drop(db);

    // Take the files with the record - but only the ones this studio owns. A
    // referenced file lives in the user's own folder and is left alone.
    if !referenced {
        let _ =
            std::fs::remove_file(crate::model::assets_dir(&app.root).join(format!("{id}.{ext}")));
    }
    let _ = std::fs::remove_file(crate::model::preview_path(&app.root, &id));
    Ok(StatusCode::NO_CONTENT)
}

#[derive(Deserialize)]
struct NewModel {
    name: String,
    #[serde(default = "default_kind")]
    kind: String,
    #[serde(default)]
    params: Option<u64>,
    #[serde(default)]
    architecture: Option<String>,
    #[serde(default)]
    quantization: Option<String>,
    #[serde(default)]
    dtype: Option<String>,
    #[serde(default)]
    context_tokens: Option<u64>,
    #[serde(default)]
    layers: Option<u32>,
    #[serde(default)]
    hidden_size: Option<u32>,
    #[serde(default)]
    heads: Option<u32>,
    #[serde(default)]
    kv_heads: Option<u32>,
    #[serde(default)]
    vocab_size: Option<u64>,
    #[serde(default)]
    notes: String,
}

fn default_kind() -> String {
    "base".into()
}

async fn create_model(
    State(app): State<Arc<App>>,
    Json(body): Json<NewModel>,
) -> Result<Json<BaseModel>, ApiError> {
    if body.name.trim().is_empty() {
        return Err(ApiError::bad_request("model needs a name"));
    }
    let model = BaseModel {
        id: uuid::Uuid::new_v4().to_string(),
        name: body.name.trim().to_string(),
        kind: body.kind,
        params: body.params,
        architecture: body.architecture,
        quantization: body.quantization,
        dtype: body.dtype,
        context_tokens: body.context_tokens,
        layers: body.layers,
        hidden_size: body.hidden_size,
        heads: body.heads,
        kv_heads: body.kv_heads,
        vocab_size: body.vocab_size,
        notes: body.notes,
        created_at: now(),
    };
    let mut db = app.db.lock().unwrap();
    db.models.push(model.clone());
    db.save(&app.root).map_err(ApiError::internal)?;
    Ok(Json(model))
}

#[derive(Deserialize)]
struct NewDataset {
    name: String,
    #[serde(default)]
    asset_ids: Vec<String>,
}

async fn create_dataset(
    State(app): State<Arc<App>>,
    Json(body): Json<NewDataset>,
) -> Result<Json<Dataset>, ApiError> {
    let ds = Dataset {
        id: uuid::Uuid::new_v4().to_string(),
        name: if body.name.trim().is_empty() {
            "Untitled dataset".into()
        } else {
            body.name.trim().to_string()
        },
        asset_ids: body.asset_ids,
        created_at: now(),
    };
    let mut db = app.db.lock().unwrap();
    db.datasets.push(ds.clone());
    db.save(&app.root).map_err(ApiError::internal)?;
    Ok(Json(ds))
}

/// Is a run still working with this model or dataset? Deleting something a live
/// run is using would leave that run with nothing to record against, so it is
/// refused and the reason is given. Past runs keep the id they recorded.
async fn delete_model(
    State(app): State<Arc<App>>,
    Path(id): Path<String>,
) -> Result<StatusCode, ApiError> {
    let mut db = app.db.lock().unwrap();
    if !db.models.iter().any(|m| m.id == id) {
        return Err(ApiError::not_found("model"));
    }
    if let Some(run) = db.runs.iter().find(|r| {
        r.base_model_id == id && (r.status == RunStatus::Queued || r.status == RunStatus::Running)
    }) {
        return Err(ApiError::bad_request(format!(
            "\"{}\" is still running against that model - cancel it first",
            run.name
        )));
    }
    if let Some(d) = &db.deployment {
        if db
            .runs
            .iter()
            .any(|r| r.id == d.run_id && r.base_model_id == id)
        {
            return Err(ApiError::bad_request(
                "that model is what the deployed run is serving - undeploy it first",
            ));
        }
    }
    db.models.retain(|m| m.id != id);
    db.save(&app.root).map_err(ApiError::internal)?;
    Ok(StatusCode::NO_CONTENT)
}

/// Remove a dataset. Its artifacts are untouched: a dataset is only ever a list
/// of ids, so nothing on disk belongs to it.
async fn delete_dataset(
    State(app): State<Arc<App>>,
    Path(id): Path<String>,
) -> Result<StatusCode, ApiError> {
    let mut db = app.db.lock().unwrap();
    if !db.datasets.iter().any(|d| d.id == id) {
        return Err(ApiError::not_found("dataset"));
    }
    if let Some(run) = db.runs.iter().find(|r| {
        r.dataset_id == id && (r.status == RunStatus::Queued || r.status == RunStatus::Running)
    }) {
        return Err(ApiError::bad_request(format!(
            "\"{}\" is still training on that dataset - cancel it first",
            run.name
        )));
    }
    db.datasets.retain(|d| d.id != id);
    db.save(&app.root).map_err(ApiError::internal)?;
    Ok(StatusCode::NO_CONTENT)
}

#[derive(Deserialize)]
struct NewRun {
    #[serde(default)]
    name: String,
    base_model_id: String,
    dataset_id: String,
}

async fn create_run(
    State(app): State<Arc<App>>,
    Json(body): Json<NewRun>,
) -> Result<Json<Run>, ApiError> {
    let run = {
        let mut db = app.db.lock().unwrap();
        if !db.models.iter().any(|m| m.id == body.base_model_id) {
            return Err(ApiError::bad_request("unknown base model"));
        }
        let ds = db
            .datasets
            .iter()
            .find(|d| d.id == body.dataset_id)
            .ok_or_else(|| ApiError::bad_request("unknown dataset"))?;
        if ds.asset_ids.is_empty() {
            return Err(ApiError::bad_request("dataset has no artifacts in it"));
        }
        // Before anything is spawned: is there anything to learn from? A dataset
        // whose only pairs are held out is a run that cannot work, and saying so
        // now beats a trainer dying with a message nobody reads.
        let (usable, train) = crate::dataset::trainable(&app.root, &db, &body.dataset_id)
            .map_err(ApiError::bad_request)?;
        if usable == 0 {
            return Err(ApiError::bad_request(
                "nothing in this dataset carries an operation program. A program comes from a STEP part or a SolidWorks export; a picture on its own has nothing to learn from.",
            ));
        }
        if train == 0 {
            return Err(ApiError::bad_request(format!(
                "{usable} pair(s) carry a program, but all of them fell on the held-out side of the split, so there is nothing to train on. Add more parts, or lower CADFORGE_VAL_PCT in the studio's own environment."
            )));
        }
        let run = Run {
            id: uuid::Uuid::new_v4().to_string(),
            name: if body.name.trim().is_empty() {
                "Training run".into()
            } else {
                body.name.trim().to_string()
            },
            base_model_id: body.base_model_id,
            dataset_id: body.dataset_id,
            status: RunStatus::Queued,
            stage: "Queued".into(),
            progress: 0.0,
            log: Vec::new(),
            created_at: now(),
            finished_at: None,
            outputs: Vec::new(),
            curve: Vec::new(),
            note: String::new(),
        };
        db.runs.push(run.clone());
        db.save(&app.root).map_err(ApiError::internal)?;
        run
    };

    // Announce the queued run before the trainer starts: the UI watches the
    // event stream for state changes, and queued is the first one a run goes
    // through.
    let _ = app.bus.send(run.clone());

    let app2 = app.clone();
    let id = run.id.clone();
    tokio::spawn(async move { crate::pipeline::execute(app2, id).await });
    Ok(Json(run))
}

async fn cancel_run(
    State(app): State<Arc<App>>,
    Path(id): Path<String>,
) -> Result<Json<Run>, ApiError> {
    let mut db = app.db.lock().unwrap();
    let run = db
        .runs
        .iter_mut()
        .find(|r| r.id == id)
        .ok_or_else(|| ApiError::not_found("run"))?;
    if matches!(run.status, RunStatus::Queued | RunStatus::Running) {
        run.status = RunStatus::Cancelled;
        run.stage = "Cancelling".into();
    }
    let out = run.clone();
    db.save(&app.root).map_err(ApiError::internal)?;
    drop(db);
    let _ = app.bus.send(out.clone());
    Ok(Json(out))
}

/// Delete a finished run and its files. Runs used to accumulate forever, so a
/// history of failed attempts became indistinguishable from noise. A run that
/// is still going, or one a deployment is serving, is refused with a reason.
async fn delete_run(
    State(app): State<Arc<App>>,
    Path(id): Path<String>,
) -> Result<StatusCode, ApiError> {
    let mut db = app.db.lock().unwrap();
    let run = db
        .runs
        .iter()
        .find(|r| r.id == id)
        .cloned()
        .ok_or_else(|| ApiError::not_found("run"))?;
    if matches!(run.status, RunStatus::Queued | RunStatus::Running) {
        return Err(ApiError::bad_request(
            "that run is still going - cancel it before deleting it",
        ));
    }
    if let Some(d) = &db.deployment {
        if d.run_id == id {
            return Err(ApiError::bad_request(
                "that run is what the studio is serving - undeploy it first",
            ));
        }
    }
    db.runs.retain(|r| r.id != id);
    db.save(&app.root).map_err(ApiError::internal)?;
    // The run's own folder goes with it: the record and its outputs are one job.
    let dir = app.root.join("runs").join(&id);
    if dir.is_dir() {
        let _ = std::fs::remove_dir_all(&dir);
    }
    Ok(StatusCode::NO_CONTENT)
}

/// Live run updates. Every committed change to a run is pushed here.
async fn events(
    State(app): State<Arc<App>>,
) -> Sse<impl futures::Stream<Item = Result<Event, Infallible>>> {
    let rx = app.bus.subscribe();
    let stream = BroadcastStream::new(rx).filter_map(|item| async move {
        match item {
            Ok(run) => {
                let data = serde_json::to_string(&run).unwrap_or_default();
                Some(Ok(Event::default().event("run").data(data)))
            }
            Err(_) => None,
        }
    });
    Sse::new(stream).keep_alive(KeepAlive::default())
}

/// Live artifact updates: every artifact is pushed here the moment it has been
/// processed, so a bulk upload appears in the studio as it happens.
async fn asset_events(
    State(app): State<Arc<App>>,
) -> Sse<impl futures::Stream<Item = Result<Event, Infallible>>> {
    let rx = app.asset_bus.subscribe();
    let stream = BroadcastStream::new(rx).filter_map(|item| async move {
        match item {
            Ok(asset) => {
                let data = serde_json::to_string(&asset).unwrap_or_default();
                Some(Ok(Event::default().event("asset").data(data)))
            }
            Err(_) => None,
        }
    });
    Sse::new(stream).keep_alive(KeepAlive::default())
}

/// What the machine can do: the graphics card, the Python stack, and what to
/// install if something is missing. The studio shows this before a run, so a
/// four-billion-parameter plan is grounded in the hardware that will run it.
async fn system() -> Json<crate::system::SystemInfo> {
    // Probing shells out to nvidia-smi and python, which are slow enough to be
    // worth keeping off the async worker.
    let info = tokio::task::spawn_blocking(crate::system::detect)
        .await
        .unwrap_or_else(|_| crate::system::detect());
    Json(info)
}

#[derive(Deserialize)]
struct PredictQuery {
    #[serde(default)]
    w: usize,
    #[serde(default)]
    h: usize,
    #[serde(default)]
    asset_id: Option<String>,
    #[serde(default)]
    prompt: Option<String>,
    /// Comma-separated asset ids: several pictures at once. The studio stages
    /// them into a manifest the vision command reads, so one image, a set of
    /// views, or a photo plus a reference all take the same road.
    #[serde(default)]
    image_ids: Option<String>,
}

/// Turn a picture into build steps.
///
/// The body is the picture's raw RGBA pixels - the browser has already decoded
/// whatever the user dropped, so the studio needs no image decoder of its own.
/// If `CADFORGE_VISION` names a command, that model is asked first; otherwise,
/// or if it fails, the built-in geometric baseline answers, and says so.
async fn predict(
    State(app): State<Arc<App>>,
    Query(q): Query<PredictQuery>,
    body: Bytes,
) -> Result<Json<serde_json::Value>, ApiError> {
    let prompt = q.prompt.as_deref().map(str::trim).filter(|s| !s.is_empty());
    let image_ids: Vec<String> = q
        .image_ids
        .as_deref()
        .map(|s| {
            s.split(',')
                .map(|t| t.trim().to_string())
                .filter(|t| !t.is_empty())
                .collect()
        })
        .unwrap_or_default();
    if body.is_empty() && prompt.is_none() && image_ids.is_empty() {
        return Err(ApiError::bad_request(
            "Provide a picture (raw RGBA pixels), image_ids, or a text prompt to generate CAD",
        ));
    }
    if !body.is_empty() && (q.w == 0 || q.h == 0 || q.w * q.h > 4096 * 4096) {
        return Err(ApiError::bad_request(
            "w and h must describe a sensible picture",
        ));
    }

    let mut notes: Vec<String> = Vec::new();

    // A named adapter wins, then whatever has been deployed. Deployment has to
    // change what answers, or it is only a note to self - and it carries the
    // base model it was trained against, because an adapter against different
    // weights is not the trained model, and a silent mismatch is worse than a
    // failure the notes can report.
    let (adapter, adapter_model) = {
        let db = app.db.lock().unwrap();
        let named = std::env::var("CADFORGE_ADAPTER")
            .ok()
            .filter(|a| !a.trim().is_empty());
        match named {
            Some(named) => (Some(named), None),
            None => match &db.deployment {
                // The *name* of the base model, not its registry id: the id is a
                // UUID that no trainer can load, and the name is what
                // `from_pretrained` understands (a local folder or a hub id).
                Some(d) => (
                    Some(d.adapter.clone()),
                    if d.base_model.is_empty() {
                        None
                    } else {
                        Some(d.base_model.clone())
                    },
                ),
                None => (None, None),
            },
        }
    };

    // Several pictures at once: stage the named assets into a manifest the
    // vision command reads, so one image, a set of views, or a photo plus a
    // reference all take the same road.
    let staged: Option<(std::path::PathBuf, std::path::PathBuf)> = if image_ids.is_empty() {
        None
    } else {
        Some(stage_images(&app, &image_ids, prompt)?)
    };

    if let Some(cmd) = std::env::var("CADFORGE_VISION")
        .ok()
        .filter(|c| !c.trim().is_empty())
    {
        match vision_command(
            &cmd,
            adapter.as_deref(),
            adapter_model.as_deref(),
            &body,
            q.w,
            q.h,
            prompt,
            staged.as_ref().map(|(m, _)| m.as_path()),
        )
        .await
        {
            Ok(mut inference) => {
                if let Some((_, dir)) = &staged {
                    let _ = std::fs::remove_dir_all(dir);
                }
                inference.source = format!("model: {cmd}");
                return Ok(Json(serde_json::to_value(inference).unwrap_or_default()));
            }
            Err(e) => notes.push(format!(
                "the configured vision model ({cmd}) did not answer, so the built-in geometric baseline was used instead: {e}"
            )),
        }
    }

    if let Some((_, dir)) = &staged {
        let _ = std::fs::remove_dir_all(dir);
    }

    if body.is_empty() {
        return Err(ApiError::bad_request(if notes.is_empty() {
            if image_ids.is_empty() {
                "Text-to-CAD prompt generation requires CADFORGE_VISION (Qwen3-VL) to be configured".into()
            } else {
                "Picture-to-CAD generation requires CADFORGE_VISION (Qwen3-VL) to be configured".into()
            }
        } else {
            notes.join("; ")
        }));
    }

    let mut inference = match crate::vision::infer(&body, q.w, q.h) {
        Ok(inference) => inference,
        // A failing baseline must not swallow why the configured model did not
        // answer. Otherwise a broken adapter is reported as a bad picture, and
        // the one message the user sees points at the wrong thing entirely.
        Err(baseline) if !notes.is_empty() => {
            return Err(ApiError::bad_request(format!(
                "{baseline} - and the configured vision model did not answer either: {}",
                notes.join("; ")
            )));
        }
        Err(baseline) => return Err(ApiError::bad_request(baseline.to_string())),
    };
    inference.notes.splice(0..0, notes);
    let mut value = serde_json::to_value(&inference).unwrap_or_default();
    if let Some(id) = &q.asset_id {
        value["asset_id"] = serde_json::json!(id);
    }
    Ok(Json(value))
}

/// Ask a configured vision model for the steps.
///
/// The pixels go to a temporary file, whose path is handed over in
/// `CADFORGE_IMAGE` along with the width and height; the model must print an
/// object shaped like `vision::Inference` (at minimum `steps` and `program`) as
/// JSON on stdout. That is the only contract, so a script, a Python process or
/// a compiled binary all plug in the same way.
async fn try_vision_server(
    cmd: &str,
    adapter: Option<&str>,
    model: Option<&str>,
    image_path: Option<&std::path::Path>,
    w: usize,
    h: usize,
    prompt: Option<&str>,
    manifest: Option<&std::path::Path>,
) -> Option<Result<crate::vision::Inference, String>> {
    use tokio::io::{AsyncReadExt, AsyncWriteExt};
    if std::env::var("CADFORGE_VISION_PERSIST").ok().as_deref() == Some("0") {
        return None;
    }
    let url = match std::env::var("CADFORGE_VISION_URL") {
        Ok(v) if !v.trim().is_empty() => v,
        _ if cmd.contains("predict.py") => "http://127.0.0.1:8788/predict".to_string(),
        _ => return None,
    };
    let rest = url.strip_prefix("http://")?;
    let (host_port, req_path) = rest.split_once('/').map(|(hp, p)| (hp, format!("/{p}"))).unwrap_or((rest, "/predict".to_string()));

    let mut stream = match tokio::net::TcpStream::connect(host_port).await {
        Ok(s) => s,
        Err(_) => {
            if !std::path::Path::new("ml/predict_server.py").is_file() {
                return None;
            }
            let py = std::env::var("CADFORGE_PYTHON").unwrap_or_else(|_| {
                if std::path::Path::new(".venv/Scripts/python.exe").is_file() {
                    ".venv\\Scripts\\python.exe".to_string()
                } else {
                    "python".to_string()
                }
            });
            let port = host_port.rsplit_once(':').map(|(_, p)| p).unwrap_or("8788");
            let mut srv = std::process::Command::new(&py);
            srv.arg("ml/predict_server.py")
                .env("CADFORGE_VISION_PORT", port)
                .stdin(std::process::Stdio::null())
                .stdout(std::process::Stdio::null())
                .stderr(std::process::Stdio::null());
            if let Ok(cuda_vis) = std::env::var("CUDA_VISIBLE_DEVICES") {
                srv.env("CUDA_VISIBLE_DEVICES", cuda_vis);
            }
            if srv.spawn().is_err() {
                return None;
            }
            let mut connected = None;
            for _ in 0..24 {
                tokio::time::sleep(std::time::Duration::from_millis(250)).await;
                if let Ok(s) = tokio::net::TcpStream::connect(host_port).await {
                    connected = Some(s);
                    break;
                }
            }
            connected?
        }
    };

    let payload = serde_json::json!({
        "image_path": image_path.map(|p| p.to_string_lossy().to_string()),
        "images_manifest": manifest.map(|p| p.to_string_lossy().to_string()),
        "width": w,
        "height": h,
        "prompt": prompt,
        "adapter": adapter,
        "model": model,
    });
    let body = payload.to_string();
    let req = format!(
        "POST {req_path} HTTP/1.1\r\nHost: {host_port}\r\nContent-Type: application/json\r\nContent-Length: {}\r\nConnection: close\r\n\r\n{body}",
        body.len()
    );
    if let Err(e) = stream.write_all(req.as_bytes()).await {
        return Some(Err(format!("vision server write failed: {e}")));
    }
    let mut raw = Vec::new();
    if let Err(e) = stream.read_to_end(&mut raw).await {
        return Some(Err(format!("vision server read failed: {e}")));
    }
    let text = String::from_utf8_lossy(&raw);
    let (head, resp_body) = match text.split_once("\r\n\r\n") {
        Some(parts) => parts,
        None => return Some(Err("malformed response from vision server".to_string())),
    };
    let status_line = head.lines().next().unwrap_or("");
    if !status_line.contains(" 200 ") {
        return Some(Err(format!("vision server {status_line}: {}", resp_body.trim())));
    }
    match serde_json::from_str::<crate::vision::Inference>(resp_body) {
        Ok(mut inf) => {
            inf.source = format!("vram-server: {cmd}");
            Some(Ok(inf))
        }
        Err(e) => Some(Err(format!("invalid JSON from vision server: {e}"))),
    }
}

async fn vision_command(
    cmd: &str,
    adapter: Option<&str>,
    model: Option<&str>,
    rgba: &[u8],
    w: usize,
    h: usize,
    prompt: Option<&str>,
    manifest: Option<&std::path::Path>,
) -> Result<crate::vision::Inference, String> {
    let path = if rgba.is_empty() {
        None
    } else {
        let p = std::env::temp_dir().join(format!("cadforge-predict-{}.rgba", uuid::Uuid::new_v4()));
        std::fs::write(&p, rgba).map_err(|e| format!("could not stage the picture: {e}"))?;
        Some(p)
    };

    if let Some(res) = try_vision_server(cmd, adapter, model, path.as_deref(), w, h, prompt, manifest).await {
        if let Some(p) = &path {
            let _ = std::fs::remove_file(p);
        }
        return res;
    }

    let mut command = if cfg!(windows) {
        let mut c = tokio::process::Command::new("cmd");
        c.raw_arg("/C").raw_arg(cmd);
        c
    } else {
        let mut c = tokio::process::Command::new("sh");
        c.arg("-c").arg(cmd);
        c
    };
    if let Some(m) = manifest {
        // The multi-picture road: the command reads every image from the
        // manifest, so CADFORGE_IMAGE (one raw RGBA file) is not needed.
        command.env("CADFORGE_IMAGES", m);
    } else if let Some(p) = &path {
        command
            .env("CADFORGE_IMAGE", p)
            .env("CADFORGE_WIDTH", w.to_string())
            .env("CADFORGE_HEIGHT", h.to_string());
    }
    if let Some(pr) = prompt {
        command.env("CADFORGE_PROMPT", pr);
    }
    if let Ok(cuda_vis) = std::env::var("CUDA_VISIBLE_DEVICES") {
        command.env("CUDA_VISIBLE_DEVICES", cuda_vis);
    }
    if let Some(adapter) = adapter {
        command.env("CADFORGE_ADAPTER", adapter);
    }
    // The base the adapter was trained against, so the command loads the weights
    // the adapter actually belongs to instead of its own default.
    if let Some(model) = model {
        command.env("CADFORGE_MODEL", model);
    }
    let out = command.output().await;
    if let Some(p) = &path {
        let _ = std::fs::remove_file(p);
    }

    let out = out.map_err(|e| format!("could not run it: {e}"))?;
    if !out.status.success() {
        return Err(format!(
            "it exited with {}: {}",
            out.status,
            String::from_utf8_lossy(&out.stderr).trim()
        ));
    }

    // A model that logs before it answers is normal; take the last line that
    // is a whole JSON object. Scanning backwards line by line beats hunting for
    // braces: the answer nests a whole program object, so the last '{' in the
    // text is never the answer's opening brace.
    let text = String::from_utf8_lossy(&out.stdout);
    let mut inference: Option<crate::vision::Inference> = None;
    for line in text.lines().rev() {
        let line = line.trim();
        if !line.starts_with('{') {
            continue;
        }
        if let Ok(parsed) = serde_json::from_str(line) {
            inference = Some(parsed);
            break;
        }
    }
    let mut inference = inference.ok_or_else(|| "it printed no JSON".to_string())?;
    inference.source = format!("model: {cmd}");
    Ok(inference)
}

/// The dataset in the form a trainer wants: every picture paired with the
/// operations that make what it shows, ready to be written to disk.
async fn export_dataset(
    State(app): State<Arc<App>>,
    Path(id): Path<String>,
) -> Result<Json<serde_json::Value>, ApiError> {
    let manifest = {
        let db = app.db.lock().unwrap();
        crate::dataset::manifest(&app.root, &db, &id).map_err(ApiError::not_found_msg)?
    };
    Ok(Json(manifest))
}

#[derive(Deserialize)]
struct NewSource {
    path: String,
    #[serde(default)]
    label: String,
}

/// Point the studio at a folder of training data.
///
/// Nothing is copied: the folder is recorded and scanned, and its files become
/// artifacts that point back at where they live. Only the folder is checked
/// here - what it holds is the scan's business, and the scan reports as it goes.
async fn create_source(
    State(app): State<Arc<App>>,
    Json(body): Json<NewSource>,
) -> Result<Json<Source>, ApiError> {
    let raw = body.path.trim();
    if raw.is_empty() {
        return Err(ApiError::bad_request("a source needs a folder path"));
    }
    let path = std::path::Path::new(raw);
    if !path.is_absolute() {
        return Err(ApiError::bad_request(
            "give an absolute path, so the folder means the same thing every time it is scanned",
        ));
    }
    if !path.is_dir() {
        return Err(ApiError::bad_request(format!(
            "{} is not a folder",
            path.display()
        )));
    }
    let label = if body.label.trim().is_empty() {
        path.file_name()
            .and_then(|s| s.to_str())
            .unwrap_or("source")
            .to_string()
    } else {
        body.label.trim().to_string()
    };

    let source = {
        let mut db = app.db.lock().unwrap();
        if db.sources.len() >= MAX_SOURCES {
            return Err(ApiError::bad_request(format!(
                "{MAX_SOURCES} folders is the limit - remove one first"
            )));
        }
        let canonical = std::fs::canonicalize(path).unwrap_or_else(|_| path.to_path_buf());
        let wanted = canonical.to_string_lossy().to_string();
        if db.sources.iter().any(|s| s.path == wanted) {
            return Err(ApiError::bad_request("that folder is already a source"));
        }
        let source = Source {
            id: uuid::Uuid::new_v4().to_string(),
            path: wanted,
            label,
            state: SourceState::Idle,
            indexed: 0,
            skipped: 0,
            bytes: 0,
            error: None,
            last_scan: None,
            added_at: now(),
        };
        db.sources.push(source.clone());
        db.save(&app.root).map_err(ApiError::internal)?;
        source
    };

    // Index it straight away: pointing at a folder and seeing nothing happen
    // would be its own kind of lie.
    start_scan(app.clone(), source.id.clone());
    Ok(Json(source))
}

/// Remove a source and forget the artifacts it indexed. The files themselves
/// belong to the user and are left exactly where they are.
async fn delete_source(
    State(app): State<Arc<App>>,
    Path(id): Path<String>,
) -> Result<StatusCode, ApiError> {
    let mut db = app.db.lock().unwrap();
    if !db.sources.iter().any(|s| s.id == id) {
        return Err(ApiError::not_found("source"));
    }
    db.sources.retain(|s| s.id != id);
    let keep: Vec<Asset> = db
        .assets
        .iter()
        .filter(|a| a.source_id.as_deref() != Some(id.as_str()))
        .cloned()
        .collect();
    let dropped = db.assets.len() - keep.len();
    db.assets = keep;
    db.save(&app.root).map_err(ApiError::internal)?;
    drop(db);
    tracing::info!("source {id} removed; {dropped} artifact record(s) forgotten");
    Ok(StatusCode::NO_CONTENT)
}

/// Re-read a folder. This is also the answer to 'I have added files since'.
async fn scan_source(
    State(app): State<Arc<App>>,
    Path(id): Path<String>,
) -> Result<Json<Source>, ApiError> {
    let source = {
        let db = app.db.lock().unwrap();
        db.sources
            .iter()
            .find(|s| s.id == id)
            .cloned()
            .ok_or_else(|| ApiError::not_found("source"))?
    };
    if source.state == SourceState::Scanning {
        return Err(ApiError::bad_request(
            "that folder is already being scanned",
        ));
    }
    start_scan(app.clone(), id);
    Ok(Json(source))
}

/// Run a scan off the request path. The reply is immediate and the progress
/// arrives on the work stream, because a folder of thousands of files would
/// otherwise hold the request open for minutes with nothing to show.
fn start_scan(app: Arc<App>, id: String) {
    tokio::task::spawn_blocking(move || crate::ingest::scan_worker(app, id));
}

/// What the data and the models weigh.
async fn storage(State(app): State<Arc<App>>) -> Json<serde_json::Value> {
    let report = {
        let db = app.db.lock().unwrap();
        ingest::storage_report(&app.root, &db)
    };
    Json(report)
}

/// Live ingest progress: folders being walked, files being read. One event per
/// file, so the interface can show work happening rather than a spinner.
async fn work_events(
    State(app): State<Arc<App>>,
) -> Sse<impl futures::Stream<Item = Result<Event, Infallible>>> {
    let rx = app.work_bus.subscribe();
    let stream = BroadcastStream::new(rx).filter_map(|item| async move {
        match item {
            Ok(work) => {
                let data = serde_json::to_string(&work).unwrap_or_default();
                Some(Ok(Event::default().event("work").data(data)))
            }
            Err(_) => None,
        }
    });
    Sse::new(stream).keep_alive(KeepAlive::default())
}

#[derive(Deserialize)]
struct NewReward {
    name: String,
    kind: String,
    #[serde(default = "weight_one")]
    weight: f64,
    #[serde(default)]
    params: serde_json::Value,
}

fn weight_one() -> f64 {
    1.0
}

/// Add a reward.
///
/// The kind has to be one this build can actually compute. A reward that can
/// never vote is worse than no reward at all, because it looks like it is doing
/// something while the model learns from the terms that remain.
async fn create_reward(
    State(app): State<Arc<App>>,
    Json(body): Json<NewReward>,
) -> Result<Json<crate::model::Reward>, ApiError> {
    if body.name.trim().is_empty() {
        return Err(ApiError::bad_request("a reward needs a name"));
    }
    if !crate::reward::KINDS.contains(&body.kind.as_str()) {
        return Err(ApiError::bad_request(format!(
            "unknown reward kind {:?}; this build can compute {}",
            body.kind,
            crate::reward::KINDS.join(", ")
        )));
    }
    if !body.weight.is_finite() || body.weight <= 0.0 {
        return Err(ApiError::bad_request(
            "a weight has to be a positive number",
        ));
    }
    let reward = crate::model::Reward {
        id: uuid::Uuid::new_v4().to_string(),
        name: body.name.trim().to_string(),
        kind: body.kind,
        weight: body.weight,
        enabled: true,
        params: body.params,
        created_at: now(),
    };
    let mut db = app.db.lock().unwrap();
    db.rewards.push(reward.clone());
    db.save(&app.root).map_err(ApiError::internal)?;
    Ok(Json(reward))
}

#[derive(Deserialize)]
struct RewardEdit {
    #[serde(default)]
    name: Option<String>,
    #[serde(default)]
    weight: Option<f64>,
    #[serde(default)]
    enabled: Option<bool>,
    #[serde(default)]
    params: Option<serde_json::Value>,
}

/// Change a reward in place.
///
/// Weight and enabled are the two that get touched constantly while tuning, so
/// both are editable without leaving the page - and a disabled reward is kept
/// rather than deleted, because turning one off is how you find out what it was
/// contributing.
async fn update_reward(
    State(app): State<Arc<App>>,
    Path(id): Path<String>,
    Json(body): Json<RewardEdit>,
) -> Result<Json<crate::model::Reward>, ApiError> {
    if let Some(w) = body.weight {
        if !w.is_finite() || w <= 0.0 {
            return Err(ApiError::bad_request(
                "a weight has to be a positive number",
            ));
        }
    }
    let mut db = app.db.lock().unwrap();
    let reward = db
        .rewards
        .iter_mut()
        .find(|r| r.id == id)
        .ok_or_else(|| ApiError::not_found("reward"))?;
    if let Some(name) = body.name {
        if name.trim().is_empty() {
            return Err(ApiError::bad_request("a reward needs a name"));
        }
        reward.name = name.trim().to_string();
    }
    if let Some(w) = body.weight {
        reward.weight = w;
    }
    if let Some(enabled) = body.enabled {
        reward.enabled = enabled;
    }
    if let Some(params) = body.params {
        reward.params = params;
    }
    let out = reward.clone();
    db.save(&app.root).map_err(ApiError::internal)?;
    Ok(Json(out))
}

/// Deploy a finished run: from now on its adapter is what answers.
///
async fn deploy_run(
    State(app): State<Arc<App>>,
    Path(id): Path<String>,
) -> Result<Json<crate::model::Deployment>, ApiError> {
    let mut db = app.db.lock().unwrap();
    let run = db
        .runs
        .iter()
        .find(|r| r.id == id)
        .cloned()
        .ok_or_else(|| ApiError::not_found("run"))?;
    if run.status != RunStatus::Succeeded {
        return Err(ApiError::bad_request(
            "only a run that finished successfully can be deployed",
        ));
    }
    let base_model = db
        .models
        .iter()
        .find(|m| m.id == run.base_model_id)
        .map(|m| m.name.clone())
        .unwrap_or_else(|| "a model that is no longer registered".into());

    // An adapter is whatever the trainer called it, so the output named like one
    // is the one deployed. A run that trained nothing has nothing to serve, and
    // saying that beats deploying a folder that is not there.
    let adapter = run
        .outputs
        .iter()
        .find(|o| o.to_lowercase().contains("adapter"))
        .map(|o| {
            o.split('/')
                .find(|s| s.to_lowercase().contains("adapter"))
                .unwrap_or(o.as_str())
                .to_string()
        });
    let Some(adapter) = adapter else {
        return Err(ApiError::bad_request(format!(
            "this run produced no adapter to deploy - it wrote {}. Nothing was trained to serve.",
            if run.outputs.is_empty() {
                "nothing".to_string()
            } else {
                run.outputs.join(", ")
            }
        )));
    };

    let deployment = crate::model::Deployment {
        run_id: run.id.clone(),
        adapter: app
            .root
            .join("runs")
            .join(&run.id)
            .join(adapter)
            .to_string_lossy()
            .to_string(),
        base_model,
        base_model_id: run.base_model_id.clone(),
        deployed_at: now(),
    };
    db.deployment = Some(deployment.clone());
    db.save(&app.root).map_err(ApiError::internal)?;
    tracing::info!("run {} deployed: {}", run.id, deployment.adapter);
    Ok(Json(deployment))
}

/// Stop serving: the studio goes back to whatever it answers with by default.
async fn undeploy(State(app): State<Arc<App>>) -> Result<StatusCode, ApiError> {
    let mut db = app.db.lock().unwrap();
    if db.deployment.take().is_none() {
        return Err(ApiError::bad_request("nothing is deployed"));
    }
    db.save(&app.root).map_err(ApiError::internal)?;
    Ok(StatusCode::NO_CONTENT)
}

/// What is serving right now.
async fn deployment(State(app): State<Arc<App>>) -> Json<serde_json::Value> {
    let db = app.db.lock().unwrap();
    let value = match &db.deployment {
        Some(d) => {
            let name = db
                .runs
                .iter()
                .find(|r| r.id == d.run_id)
                .map(|r| r.name.clone())
                .unwrap_or_else(|| "a run that is no longer listed".into());
            serde_json::json!({
                "deployed": true,
                "run_id": d.run_id,
                "run_name": name,
                "adapter": d.adapter,
                "base_model": d.base_model,
                "deployed_at": d.deployed_at,
            })
        }
        None => serde_json::json!({ "deployed": false }),
    };
    Json(value)
}

async fn delete_reward(
    State(app): State<Arc<App>>,
    Path(id): Path<String>,
) -> Result<StatusCode, ApiError> {
    let mut db = app.db.lock().unwrap();
    if !db.rewards.iter().any(|r| r.id == id) {
        return Err(ApiError::not_found("reward"));
    }
    db.rewards.retain(|r| r.id != id);
    db.save(&app.root).map_err(ApiError::internal)?;
    Ok(StatusCode::NO_CONTENT)
}

#[derive(Deserialize)]
struct RewardPreview {
    asset_id: String,
    #[serde(default)]
    program: Option<crate::ops::Program>,
}

/// Score a program against a part and show the working.
///
/// This is what makes a reward set arguable *before* hours of training are spent
/// on it: the same numbers the trainer will use, on one part, right now.
async fn preview_reward(
    State(app): State<Arc<App>>,
    Json(body): Json<RewardPreview>,
) -> Result<Json<crate::reward::Verdict>, ApiError> {
    let (target, inferred) = target_and_program(&app, &body.asset_id)?;
    let program = match body.program.or(inferred) {
        Some(p) => p,
        None => {
            return Err(ApiError::bad_request(
                "this artifact carries no program of its own - hand me one to score",
            ))
        }
    };
    let verdict = {
        let db = app.db.lock().unwrap();
        crate::reward::preview(&program, &target, &db)
    };
    Ok(Json(verdict))
}

/// The truth about one artifact: its geometry, and the history it recorded.
///
/// Either half can be missing, and that is reported rather than papered over: a
/// STEP part carries geometry but not the history it was built with, and a
/// SolidWorks export carries the history but no geometry at all.
fn target_and_program(
    app: &App,
    id: &str,
) -> Result<(crate::reward::Target, Option<crate::ops::Program>), ApiError> {
    let asset = {
        let db = app.db.lock().unwrap();
        db.asset(id)
            .cloned()
            .ok_or_else(|| ApiError::not_found("asset"))?
    };
    let bytes = std::fs::read(asset.bytes_path(&app.root))
        .map_err(|_| ApiError::not_found("asset file"))?;
    match asset.kind {
        AssetKind::Step => {
            let text = String::from_utf8_lossy(&bytes).into_owned();
            let analysis = crate::step::analyze(&text).map_err(ApiError::bad_request)?;
            let file = crate::step::StepFile::parse(&text).map_err(ApiError::bad_request)?;
            let program = crate::step::to_program(&file);
            let target = crate::reward::Target {
                triangles: analysis.triangles,
                // A STEP part records no history, so the operations reconstructed
                // from its geometry stand in as the reference for this part.
                reference_ops: program.op_names().iter().map(|s| s.to_string()).collect(),
                masked: None,
            };
            Ok((target, Some(program)))
        }
        AssetKind::History => {
            let export = crate::swhist::parse(&String::from_utf8_lossy(&bytes))
                .map_err(ApiError::bad_request)?;
            let summary = crate::swhist::summary(&export);
            let ops: Vec<String> = summary.steps.iter().skip(1).map(|l| l.op.clone()).collect();
            if ops.is_empty() {
                return Err(ApiError::bad_request("that export has no operations in it"));
            }
            Ok((
                crate::reward::Target {
                    triangles: Vec::new(),
                    reference_ops: ops,
                    masked: None,
                },
                None,
            ))
        }
        _ => Err(ApiError::bad_request(
            "only a STEP part or a feature-tree export can be scored: they are the ones that carry a build history",
        )),
    }
}

#[derive(Deserialize)]
struct ScoreItem {
    asset_id: String,
    program: crate::ops::Program,
    #[serde(default)]
    masked: Option<crate::reward::Masked>,
}

#[derive(Deserialize)]
struct ScoreRequest {
    items: Vec<ScoreItem>,
}

/// Score a batch of programs against the parts they were asked for.
///
/// A trainer runs its loop in Python and asks for every verdict here, so there is
/// exactly one implementation of a reward instead of a copy inside the trainer
/// that drifts away from what the interface promised. The targets are read once
/// per part rather than once per program: sampling thirty candidates for one part
/// should not re-parse the same file thirty times.
async fn score_rewards(
    State(app): State<Arc<App>>,
    Json(body): Json<ScoreRequest>,
) -> Result<Json<serde_json::Value>, ApiError> {
    if body.items.is_empty() {
        return Err(ApiError::bad_request("no programs to score"));
    }
    if body.items.len() > 512 {
        return Err(ApiError::bad_request("at most 512 programs at a time"));
    }

    let mut cache: std::collections::HashMap<String, crate::reward::Target> =
        std::collections::HashMap::new();
    let mut verdicts = Vec::with_capacity(body.items.len());

    for item in &body.items {
        let base = match cache.get(&item.asset_id) {
            Some(t) => t.clone(),
            None => {
                let (t, _) = target_and_program(&app, &item.asset_id)?;
                cache.insert(item.asset_id.clone(), t.clone());
                t
            }
        };
        let target = crate::reward::Target {
            masked: item.masked.clone(),
            ..base
        };
        let verdict = {
            let db = app.db.lock().unwrap();
            crate::reward::evaluate(&item.program, &target, &db.rewards)
        };
        verdicts.push(serde_json::json!({
            "asset_id": item.asset_id,
            "verdict": verdict,
        }));
    }

    Ok(Json(serde_json::json!({ "verdicts": verdicts })))
}

#[derive(Deserialize)]
struct CodegenRequest {
    program: crate::ops::Program,
}

#[derive(Deserialize)]
struct ExportRequest {
    /// A name for the downloaded bundle; anything non-filename goes in.
    #[serde(default)]
    name: String,
    /// The program to draw and export. Either this or an asset_id.
    #[serde(default)]
    program: Option<crate::ops::Program>,
    #[serde(default)]
    asset_id: Option<String>,
}

/// One click from program to bundle: STEP part, STL mesh, dimensioned DXF
/// sheet, per-view SVGs, the program itself, and the macros that rebuild it -
/// zipped into a single download. The heavy lifting happens in FreeCAD (the
/// rebuild macro, then the TechDraw macro); this handler just orchestrates and
/// hands back the bytes.
async fn export_part(
    State(app): State<Arc<App>>,
    Json(body): Json<ExportRequest>,
) -> Result<Response, ApiError> {
    // Same resolution as rebuild: a program in the body, or one read back out
    // of a stored STEP asset.
    let program = match (&body.program, &body.asset_id) {
        (Some(p), _) => p.clone(),
        (None, Some(id)) => {
            let (path, _) = asset_path(&app, id)?;
            let bytes = std::fs::read(&path).map_err(|_| ApiError::not_found("asset file"))?;
            let text = String::from_utf8_lossy(&bytes).into_owned();
            let file = crate::step::StepFile::parse(&text).map_err(ApiError::bad_request)?;
            crate::step::to_program(&file)
        }
        (None, None) => return Err(ApiError::bad_request("give me an asset_id or a program")),
    };
    program.validate().map_err(ApiError::bad_request)?;

    let name = body.name.clone();
    let (bytes, filename) = tokio::task::spawn_blocking(move || -> Result<(Bytes, String), String> {
        let id = uuid::Uuid::new_v4().to_string();
        let out_dir = app.root.join("exports").join(&id);
        std::fs::create_dir_all(&out_dir).map_err(|e| e.to_string())?;
        // The program rides along in the bundle so the part can be regenerated.
        std::fs::write(
            out_dir.join("program.json"),
            serde_json::to_string_pretty(&program).unwrap_or_default(),
        )
        .map_err(|e| e.to_string())?;
        // The part: STEP + STL through the existing FreeCAD rebuild macro.
        crate::freecad::run(&program, &out_dir)?;
        // The sheet: TechDraw page -> DXF/SVG, then everything zipped.
        let drawing_src = crate::drawing::script(&program, &out_dir)?;
        crate::drawing::run_macro(&drawing_src, &out_dir, "draw.py")?;
        let bundle = out_dir.join("cadforge_export.zip");
        if !bundle.exists() {
            return Err("FreeCAD did not produce the export bundle".to_string());
        }
        let bytes = std::fs::read(&bundle).map_err(|e| e.to_string())?;
        let safe: String = name
            .chars()
            .map(|c| {
                if c.is_alphanumeric() || c == '-' || c == '_' {
                    c
                } else {
                    '-'
                }
            })
            .collect();
        let safe = if safe.is_empty() { "part".to_string() } else { safe };
        Ok((Bytes::from(bytes), format!("cadforge-{safe}.zip")))
    })
    .await
    .map_err(|e| ApiError::bad_request(e.to_string()))?
    .map_err(ApiError::bad_request)?;

    let mut headers = HeaderMap::new();
    headers.insert(header::CONTENT_TYPE, HeaderValue::from_static("application/zip"));
    headers.insert(
        header::CONTENT_DISPOSITION,
        HeaderValue::from_str(&format!("attachment; filename=\"{filename}\""))
            .map_err(|_| ApiError::bad_request("bad filename"))?,
    );
    let mut res = Response::new(Body::from(bytes));
    *res.headers_mut() = headers;
    Ok(res)
}

/// Generate both FreeCAD Python macro and SolidWorks VBA macro (.bas) from an operation program.
async fn codegen(
    State(app): State<Arc<App>>,
    Json(body): Json<CodegenRequest>,
) -> Result<Json<serde_json::Value>, ApiError> {
    body.program.validate().map_err(ApiError::bad_request)?;
    let out_dir = app.root.join("rebuild").join("preview");
    let freecad = crate::freecad::script(&body.program, &out_dir).map_err(ApiError::bad_request)?;
    let solidworks = crate::swmacro::script(&body.program).map_err(ApiError::bad_request)?;
    let json_text = serde_json::to_string_pretty(&body.program).unwrap_or_default();
    Ok(Json(serde_json::json!({
        "freecad": freecad,
        "solidworks": solidworks,
        "json": json_text,
    })))
}

/// Return full persisted training history, checkpoints, and TensorBoard path for a run.
async fn run_history(
    State(app): State<Arc<App>>,
    Path(id): Path<String>,
) -> Result<Json<serde_json::Value>, ApiError> {
    let run = {
        let db = app.db.lock().unwrap();
        db.runs
            .iter()
            .find(|r| r.id == id)
            .cloned()
            .ok_or_else(|| ApiError::not_found("run"))?
    };

    let run_dir = app.root.join("runs").join(&id);
    let history_path = run_dir.join("history.jsonl");
    let mut history_rows: Vec<serde_json::Value> = Vec::new();
    if let Ok(raw) = std::fs::read_to_string(&history_path) {
        for line in raw.lines() {
            if let Ok(val) = serde_json::from_str::<serde_json::Value>(line) {
                history_rows.push(val);
            }
        }
    }

    let report_path = run_dir.join("training-report.json");
    let report: Option<serde_json::Value> = std::fs::read_to_string(&report_path)
        .ok()
        .and_then(|s| serde_json::from_str(&s).ok());

    let mut checkpoints: Vec<String> = Vec::new();
    let trainer_dir = run_dir.join("trainer");
    if let Ok(entries) = std::fs::read_dir(&trainer_dir) {
        for entry in entries.flatten() {
            let name = entry.file_name().to_string_lossy().to_string();
            if name.starts_with("checkpoint-") && entry.path().is_dir() {
                checkpoints.push(name);
            }
        }
    }
    checkpoints.sort();

    let has_tb = run_dir.join("tb_logs").is_dir();

    Ok(Json(serde_json::json!({
        "run": run,
        "history": history_rows,
        "report": report,
        "checkpoints": checkpoints,
        "has_tensorboard": has_tb,
    })))
}

/// Launch local TensorBoard on port 6006 pointing at `data/runs`.
async fn launch_tensorboard(
    State(app): State<Arc<App>>,
) -> Result<Json<serde_json::Value>, ApiError> {
    let runs_dir = app.root.join("runs");
    let _ = std::fs::create_dir_all(&runs_dir);

    // Check if port 6006 is already listening on IPv4
    let already_up = std::net::TcpStream::connect("127.0.0.1:6006").is_ok();
    if !already_up {
        let py = std::env::var("CADFORGE_PYTHON").unwrap_or_else(|_| "python".to_string());
        let mut cmd = std::process::Command::new(py);
        cmd.args([
            "-m",
            "tensorboard.main",
            "--logdir",
            &runs_dir.to_string_lossy(),
            "--port",
            "6006",
            "--bind_all",
        ])
        .stdout(std::process::Stdio::null())
        .stderr(std::process::Stdio::null());
        cmd.spawn()
            .map_err(|e| ApiError::bad_request(format!("could not launch TensorBoard: {e}")))?;

        // Wait up to 8 seconds for TensorBoard to bind port 6006 so the browser
        // does not hit ERR_CONNECTION_REFUSED when opening the tab.
        for _ in 0..32 {
            if std::net::TcpStream::connect("127.0.0.1:6006").is_ok() {
                break;
            }
            tokio::time::sleep(std::time::Duration::from_millis(250)).await;
        }
    }

    Ok(Json(serde_json::json!({
        "url": "http://127.0.0.1:6006",
        "already_running": already_up,
        "logdir": runs_dir.to_string_lossy(),
    })))
}

#[derive(Deserialize)]
struct SwExtractRequest {
    input_dir: String,
    #[serde(default)]
    output_dir: String,
    #[serde(default)]
    limit: usize,
}

/// Launch automated SolidWorks extraction (feature tree + parameters + mates + 6-8 views).
async fn extract_solidworks(
    State(app): State<Arc<App>>,
    Json(body): Json<SwExtractRequest>,
) -> Result<Json<serde_json::Value>, ApiError> {
    let in_dir = body.input_dir.trim();
    if in_dir.is_empty() || !std::path::Path::new(in_dir).is_dir() {
        return Err(ApiError::bad_request("input_dir must be an existing folder"));
    }
    let out_dir = if body.output_dir.trim().is_empty() {
        app.root.join("sw_extracted").to_string_lossy().to_string()
    } else {
        body.output_dir.trim().to_string()
    };

    let log_path = app.root.join("sw_extract.log");
    let log_file = std::fs::File::create(&log_path)
        .map_err(|e| ApiError::bad_request(format!("could not create log file: {e}")))?;
    let log_err = log_file
        .try_clone()
        .map_err(|e| ApiError::bad_request(format!("could not clone log handle: {e}")))?;

    let py = std::env::var("CADFORGE_PYTHON").unwrap_or_else(|_| "python".to_string());
    let mut cmd = std::process::Command::new(py);
    cmd.args([
        "-u",
        "scripts/extract_solidworks_dataset.py",
        "-i",
        in_dir,
        "-o",
        &out_dir,
    ]);
    if body.limit > 0 {
        cmd.args(["--limit", &body.limit.to_string()]);
    }
    cmd.stdout(std::process::Stdio::from(log_file))
        .stderr(std::process::Stdio::from(log_err))
        .spawn()
        .map_err(|e| ApiError::bad_request(format!("could not start extractor: {e}")))?;

    Ok(Json(serde_json::json!({
        "started": true,
        "input_dir": in_dir,
        "output_dir": out_dir,
        "log_file": log_path.to_string_lossy(),
    })))
}

/// Return recent SolidWorks extraction log lines.
async fn extract_solidworks_status(State(app): State<Arc<App>>) -> Json<serde_json::Value> {
    let log_path = app.root.join("sw_extract.log");
    let raw = std::fs::read_to_string(&log_path).unwrap_or_default();
    let lines: Vec<&str> = raw.lines().collect();
    let tail_start = lines.len().saturating_sub(30);
    let done = lines.iter().any(|l| l.starts_with("[Done]"));
    Json(serde_json::json!({
        "done": done,
        "lines": &lines[tail_start..],
    }))
}

/// Group indexed assets into an Album of parts & assemblies with their 6-8 views.
async fn datasets_album(State(app): State<Arc<App>>) -> Json<serde_json::Value> {
    use std::collections::BTreeMap;
    let db = app.db.lock().unwrap();
    let mut groups: BTreeMap<String, Vec<&Asset>> = BTreeMap::new();
    for a in &db.assets {
        let base = crate::dataset::base_name(&a.name).to_lowercase();
        groups.entry(base).or_default().push(a);
    }

    let mut items: Vec<serde_json::Value> = Vec::new();
    for (_key, assets) in groups {
        let doc = assets
            .iter()
            .filter(|a| {
                matches!(
                    a.kind,
                    AssetKind::Step
                        | AssetKind::History
                        | AssetKind::SwPart
                        | AssetKind::SwAssembly
                        | AssetKind::Mesh
                )
            })
            .max_by_key(|a| match a.kind {
                AssetKind::Step | AssetKind::History => 3,
                AssetKind::SwAssembly | AssetKind::SwPart => 2,
                _ => 1,
            })
            .copied();

        let views: Vec<serde_json::Value> = assets
            .iter()
            .filter(|a| a.kind == AssetKind::Image || a.lane == "image" || a.lane == "view")
            .map(|v| {
                serde_json::json!({
                    "id": v.id,
                    "name": v.name,
                    "url": format!("/api/assets/{}/file", v.id),
                })
            })
            .collect();

        let title = doc
            .map(|d| crate::dataset::base_name(&d.name))
            .or_else(|| assets.first().map(|a| crate::dataset::base_name(&a.name)))
            .unwrap_or_default();
        let kind_label = match doc.map(|d| &d.kind) {
            Some(AssetKind::SwAssembly) => "assembly",
            Some(AssetKind::SwPart) => "swpart",
            Some(AssetKind::Step) => "step",
            Some(AssetKind::History) => "history",
            Some(AssetKind::Mesh) => "mesh",
            _ => "images",
        };
        let has_program = assets.iter().any(|a| {
            matches!(a.kind, AssetKind::Step | AssetKind::History)
        });
        let asset_ids: Vec<&str> = assets.iter().map(|a| a.id.as_str()).collect();
        let thumb = views
            .iter()
            .find(|v| v["name"].as_str().unwrap_or("").contains("-iso"))
            .or_else(|| views.first())
            .and_then(|v| v["url"].as_str())
            .map(str::to_string);

        items.push(serde_json::json!({
            "title": title,
            "kind": kind_label,
            "doc_id": doc.map(|d| d.id.clone()),
            "doc_name": doc.map(|d| d.name.clone()),
            "has_program": has_program,
            "view_count": views.len(),
            "views": views,
            "thumb": thumb,
            "asset_ids": asset_ids,
        }));
    }

    Json(serde_json::json!({ "items": items }))
}

async fn solidcraft_status() -> impl IntoResponse {
    let py = std::env::var("CADFORGE_PYTHON").unwrap_or_else(|_| "python".to_string());
    let out = tokio::process::Command::new(&py)
        .args(["scripts/solidcraft_bridge.py", "--status"])
        .output()
        .await;
    match out {
        Ok(o) if o.status.success() => {
            let v: serde_json::Value = serde_json::from_slice(&o.stdout)
                .unwrap_or_else(|_| serde_json::json!({"installed": false}));
            (StatusCode::OK, Json(v)).into_response()
        }
        _ => (StatusCode::OK, Json(serde_json::json!({"installed": false}))).into_response(),
    }
}

#[derive(Deserialize)]
struct SolidCraftExecBody {
    program: serde_json::Value,
    out: Option<String>,
    save: Option<String>,
}

async fn solidcraft_execute(Json(body): Json<SolidCraftExecBody>) -> impl IntoResponse {
    let py = std::env::var("CADFORGE_PYTHON").unwrap_or_else(|_| "python".to_string());
    let tmp = std::env::temp_dir().join(format!("cadforge-sc-{}.json", uuid::Uuid::new_v4()));
    if let Err(e) = std::fs::write(&tmp, body.program.to_string()) {
        return (StatusCode::INTERNAL_SERVER_ERROR, Json(serde_json::json!({"ok": false, "error": e.to_string()}))).into_response();
    }
    let mut cmd = tokio::process::Command::new(&py);
    cmd.arg("scripts/solidcraft_bridge.py").arg("--program").arg(&tmp);
    if let Some(out) = &body.out {
        cmd.arg("--out").arg(out);
    }
    if let Some(save) = &body.save {
        cmd.arg("--save").arg(save);
    }
    let out = cmd.output().await;
    let _ = std::fs::remove_file(&tmp);
    match out {
        Ok(o) => {
            let v: serde_json::Value = serde_json::from_slice(&o.stdout).unwrap_or_else(|_| {
                serde_json::json!({
                    "ok": o.status.success(),
                    "stdout": String::from_utf8_lossy(&o.stdout).to_string(),
                    "stderr": String::from_utf8_lossy(&o.stderr).to_string(),
                })
            });
            let code = if o.status.success() { StatusCode::OK } else { StatusCode::BAD_REQUEST };
            (code, Json(v)).into_response()
        }
        Err(e) => (StatusCode::INTERNAL_SERVER_ERROR, Json(serde_json::json!({"ok": false, "error": e.to_string()}))).into_response(),
    }
}

#[derive(Deserialize, Default)]
struct ScannerConfigBody {
    default_db: Option<String>,
    folders: Option<Vec<String>>,
    urls: Option<Vec<String>>,
}

fn read_scanner_config_file() -> serde_json::Value {
    let p = std::path::Path::new("data/scanner_config.json");
    if let Ok(raw) = std::fs::read_to_string(p) {
        if let Ok(v) = serde_json::from_str::<serde_json::Value>(&raw) {
            return v;
        }
    }
    serde_json::json!({
        "default_db": "E:\\CAD_DATABASE",
        "folders": ["data/assets", "data/dataset_1000parts"],
        "urls": []
    })
}

fn active_cad_db_path() -> std::path::PathBuf {
    let cfg = read_scanner_config_file();
    let p = cfg.get("default_db").and_then(|v| v.as_str()).unwrap_or("E:\\CAD_DATABASE");
    std::path::PathBuf::from(p)
}

async fn scanner_config_get() -> impl IntoResponse {
    let mut cfg = read_scanner_config_file();
    let db_path = active_cad_db_path();
    let idx_path = db_path.join("index.json");
    if let Ok(raw) = std::fs::read_to_string(&idx_path) {
        if let Ok(idx) = serde_json::from_str::<serde_json::Value>(&raw) {
            cfg["index_summary"] = serde_json::json!({
                "parts_count": idx.get("parts_count").cloned().unwrap_or(serde_json::json!(0)),
                "assemblies_count": idx.get("assemblies_count").cloned().unwrap_or(serde_json::json!(0)),
                "stats": idx.get("stats").cloned().unwrap_or(serde_json::json!({})),
                "elapsed_s": idx.get("elapsed_s").cloned().unwrap_or(serde_json::json!(0)),
            });
        }
    }
    (StatusCode::OK, Json(cfg)).into_response()
}

async fn scanner_config_set(Json(body): Json<ScannerConfigBody>) -> impl IntoResponse {
    let mut cur = read_scanner_config_file();
    if let Some(db) = body.default_db {
        let trimmed = db.trim();
        if !trimmed.is_empty() {
            cur["default_db"] = serde_json::json!(trimmed);
        }
    }
    if let Some(folders) = body.folders {
        cur["folders"] = serde_json::json!(folders);
    }
    if let Some(urls) = body.urls {
        cur["urls"] = serde_json::json!(urls);
    }
    let _ = std::fs::create_dir_all("data");
    if let Err(e) = std::fs::write("data/scanner_config.json", serde_json::to_string_pretty(&cur).unwrap_or_default()) {
        return (StatusCode::INTERNAL_SERVER_ERROR, Json(serde_json::json!({"ok": false, "error": e.to_string()}))).into_response();
    }
    (StatusCode::OK, Json(cur)).into_response()
}

async fn scanner_progress() -> impl IntoResponse {
    let p = active_cad_db_path().join("scan_progress.json");
    if let Ok(raw) = std::fs::read_to_string(&p) {
        if let Ok(v) = serde_json::from_str::<serde_json::Value>(&raw) {
            return (StatusCode::OK, Json(v)).into_response();
        }
    }
    (StatusCode::OK, Json(serde_json::json!({
        "running": false,
        "scanned": 0,
        "accepted_parts": 0,
        "accepted_assemblies": 0,
        "rejected": 0,
        "current_file": ""
    }))).into_response()
}

async fn scanner_run() -> impl IntoResponse {
    let py = std::env::var("CADFORGE_PYTHON").unwrap_or_else(|_| "python".to_string());
    let out = tokio::process::Command::new(&py)
        .args(["scripts/cad_scanner.py", "--use-config", "--copy-files"])
        .output()
        .await;
    match out {
        Ok(o) => {
            let v: serde_json::Value = serde_json::from_slice(&o.stdout).unwrap_or_else(|_| {
                serde_json::json!({
                    "ok": o.status.success(),
                    "stdout": String::from_utf8_lossy(&o.stdout).to_string(),
                    "stderr": String::from_utf8_lossy(&o.stderr).to_string(),
                })
            });
            let code = if o.status.success() { StatusCode::OK } else { StatusCode::BAD_REQUEST };
            (code, Json(v)).into_response()
        }
        Err(e) => (StatusCode::INTERNAL_SERVER_ERROR, Json(serde_json::json!({"ok": false, "error": e.to_string()}))).into_response(),
    }
}

#[derive(Deserialize)]
struct EngramSearchQuery {
    q: Option<String>,
    kind: Option<String>,
    limit: Option<usize>,
}

async fn engram_search(Query(q): Query<EngramSearchQuery>) -> impl IntoResponse {
    let db_path = active_cad_db_path();
    match crate::engram::EngramDb::load(&db_path) {
        Ok(db) => {
            let limit = q.limit.unwrap_or(20);
            let mut hits = db.lookup(
                q.q.as_deref().unwrap_or(""),
                q.kind.as_deref(),
                limit,
            );
            let mut note = String::new();
            if hits.is_empty() && db.entries.len() > limit {
                // No exact match: show what the database does hold rather than
                // a silent zero, so the Lookup button always answers something.
                note = "no exact match — showing all indexed entries".to_string();
                for e in db.entries.iter().take(limit) {
                    hits.push(crate::engram::EngramHit {
                        id: e.id.clone(),
                        name: e.name.clone(),
                        kind: e.kind.clone(),
                        format: e.format.clone(),
                        features: e.features.clone(),
                        source_path: e.source_path.clone(),
                        score: 0.0,
                        matched_terms: vec![],
                    });
                }
            }
            (StatusCode::OK, Json(serde_json::json!({
                "db_root": db.db_root,
                "total_entries": db.entries.len(),
                "hits": hits,
                "note": note,
            }))).into_response()
        }
        Err(e) => (StatusCode::OK, Json(serde_json::json!({
            "db_root": db_path.to_string_lossy(),
            "total_entries": 0,
            "hits": [],
            "note": e,
        }))).into_response(),
    }
}

async fn engram_optimize() -> impl IntoResponse {
    let db_path = active_cad_db_path();
    match crate::engram::EngramDb::load(&db_path).and_then(|db| db.optimize_and_save()) {
        Ok(report) => (StatusCode::OK, Json(report)).into_response(),
        Err(e) => (StatusCode::BAD_REQUEST, Json(serde_json::json!({"ok": false, "error": e}))).into_response(),
    }
}

#[derive(Deserialize)]
struct PlannerGenerateBody {
    prompt: String,
    density_g_cm3: Option<f64>,
}

async fn planner_generate(Json(body): Json<PlannerGenerateBody>) -> impl IntoResponse {
    let db_path = active_cad_db_path();
    let density = body.density_g_cm3.unwrap_or(2.70);
    let out = crate::planner::plan_and_build(&body.prompt, &db_path, density);
    (StatusCode::OK, Json(out)).into_response()
}

#[derive(Deserialize)]
struct PlannerAdaptBody {
    prompt: String,
    density_g_cm3: Option<f64>,
}

/// Template retrieval + parameter-diff adaptation: when the engram holds a
/// similar part (a 25 mm cube) but not the one asked for (10 mm), retrieve it,
/// diff its dimensions against the request and iterate proposals until the
/// rebuilt mesh passes the fit checks.
async fn planner_adapt(Json(body): Json<PlannerAdaptBody>) -> impl IntoResponse {
    let db_path = active_cad_db_path();
    let report =
        crate::adapt::adapt_and_build(&body.prompt, &db_path, body.density_g_cm3.unwrap_or(7.85));
    (StatusCode::OK, Json(report)).into_response()
}

#[derive(serde::Serialize)]
struct PickFolderReply {
    ok: bool,
    path: String,
    cancelled: bool,
    error: String,
}

/// The studio runs in a browser tab, and a browser tab cannot show a native
/// folder picker by itself. Let the OS show one: spawn the Windows folder
/// dialog and hand the chosen path back to the page.
async fn pick_folder() -> impl IntoResponse {
    let script = "Add-Type -AssemblyName System.Windows.Forms; \
        $d = New-Object System.Windows.Forms.FolderBrowserDialog; \
        $d.Description = 'Choose the CAD folder to add to cadforge'; \
        $d.ShowNewFolderButton = $true; \
        if ($d.ShowDialog() -eq [System.Windows.Forms.DialogResult]::OK) { Write-Output $d.SelectedPath }";
    let reply = match std::process::Command::new("powershell")
        .args(["-NoProfile", "-STA", "-Command", script])
        .output()
    {
        Ok(out) => {
            let stdout = String::from_utf8_lossy(&out.stdout).trim().to_string();
            let stderr = String::from_utf8_lossy(&out.stderr).trim().to_string();
            if !stdout.is_empty() {
                PickFolderReply { ok: true, path: stdout, cancelled: false, error: String::new() }
            } else if !stderr.is_empty() {
                PickFolderReply { ok: false, path: String::new(), cancelled: false, error: stderr }
            } else {
                PickFolderReply { ok: false, path: String::new(), cancelled: true, error: String::new() }
            }
        }
        Err(e) => PickFolderReply { ok: false, path: String::new(), cancelled: false, error: e.to_string() },
    };
    (StatusCode::OK, Json(reply)).into_response()
}

#[derive(Deserialize)]
struct PlannerScoreBody {
    name: String,
    kind: String,
    score: f64,
    features: Vec<String>,
    program: crate::ops::Program,
}

async fn planner_score(Json(body): Json<PlannerScoreBody>) -> impl IntoResponse {
    let db_path = active_cad_db_path();
    match crate::planner::record_scored_engram(
        &db_path,
        &body.name,
        &body.kind,
        body.score,
        body.features,
        &body.program,
    ) {
        Ok(res) => (StatusCode::OK, Json(res)).into_response(),
        Err(e) => (StatusCode::BAD_REQUEST, Json(serde_json::json!({"ok": false, "error": e}))).into_response(),
    }
}

pub fn router(app: Arc<App>) -> axum::Router {
    use axum::extract::DefaultBodyLimit;
    use axum::routing::{delete, get, post, put};

    axum::Router::new()
        .route("/api/state", get(state))
        .route("/api/system", get(system))
        .route("/api/trainer", get(trainer))
        .route("/api/engines", get(engines))
        .route("/api/predict", post(predict))
        .route("/api/rebuild", post(rebuild))
        .route("/api/codegen", post(codegen))
        .route("/api/export", post(export_part))
        .route("/api/solidcraft/status", get(solidcraft_status))
        .route("/api/solidcraft/execute", post(solidcraft_execute))
        .route("/api/scanner/config", get(scanner_config_get).post(scanner_config_set))
        .route("/api/scanner/scan", post(scanner_run))
        .route("/api/scanner/progress", get(scanner_progress))
        .route("/api/engram/search", get(engram_search))
        .route("/api/engram/optimize", post(engram_optimize))
        .route("/api/planner/generate", post(planner_generate))
        .route("/api/planner/adapt", post(planner_adapt))
        .route("/api/pick-folder", post(pick_folder))
        .route("/api/planner/score", post(planner_score))
        .route("/api/tensorboard", post(launch_tensorboard))
        .route("/api/events", get(events))
        .route("/api/assets/events", get(asset_events))
        .route("/api/assets", post(upload_asset))
        .route("/api/assets/{id}", delete(delete_asset))
        .route("/api/assets/{id}/mesh", get(asset_mesh))
        .route("/api/assets/{id}/history", get(asset_history))
        .route("/api/assets/{id}/streams", get(asset_streams))
        .route("/api/assets/{id}/preview", get(asset_preview))
        .route("/api/assets/{id}/file", get(asset_file))
        .route("/api/models", post(create_model))
        .route("/api/models/{id}", delete(delete_model))
        .route("/api/datasets", post(create_dataset))
        .route("/api/datasets/album", get(datasets_album))
        .route("/api/datasets/{id}", delete(delete_dataset))
        .route("/api/datasets/{id}/export", get(export_dataset))
        .route("/api/extract/solidworks", post(extract_solidworks))
        .route("/api/extract/solidworks/status", get(extract_solidworks_status))
        .route("/api/runs", post(create_run))
        .route("/api/runs/{id}", delete(delete_run))
        .route("/api/runs/{id}/cancel", post(cancel_run))
        .route("/api/runs/{id}/deploy", post(deploy_run))
        .route("/api/runs/{id}/history", get(run_history))
        .route("/api/deployment", get(deployment).delete(undeploy))
        .route("/api/rewards", post(create_reward))
        .route(
            "/api/rewards/{id}",
            put(update_reward).delete(delete_reward),
        )
        .route("/api/rewards/preview", post(preview_reward))
        .route("/api/rewards/score", post(score_rewards))
        .route("/api/sources", post(create_source))
        .route("/api/sources/{id}", delete(delete_source))
        .route("/api/sources/{id}/scan", post(scan_source))
        .route("/api/storage", get(storage))
        .route("/api/work/events", get(work_events))
        .layer(DefaultBodyLimit::max(512 * 1024 * 1024))
        .with_state(app)
}

/// One error shape for the whole API.
pub struct ApiError {
    status: StatusCode,
    message: String,
}

impl ApiError {
    fn bad_request(msg: impl Into<String>) -> Self {
        Self {
            status: StatusCode::BAD_REQUEST,
            message: msg.into(),
        }
    }
    fn not_found(what: &str) -> Self {
        Self {
            status: StatusCode::NOT_FOUND,
            message: format!("{what} not found"),
        }
    }
    fn not_found_msg(message: impl Into<String>) -> Self {
        Self {
            status: StatusCode::NOT_FOUND,
            message: message.into(),
        }
    }
    fn internal(e: impl std::fmt::Display) -> Self {
        Self {
            status: StatusCode::INTERNAL_SERVER_ERROR,
            message: e.to_string(),
        }
    }
}

impl IntoResponse for ApiError {
    fn into_response(self) -> axum::response::Response {
        (
            self.status,
            Json(serde_json::json!({ "error": self.message })),
        )
            .into_response()
    }
}
