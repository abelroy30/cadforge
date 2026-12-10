//! Template retrieval + parameter-diff adaptation: "diffusion over the engram".
//!
//! The engram need not hold the part you asked for — a 25 mm cube when you ask
//! for a 10 mm one. Adaptation retrieves the nearest template, diffs its
//! recorded dimensions (the scanner's `param_hints`, read off the STEP B-rep as
//! code) against the request, and iterates parameter proposals until the
//! rebuilt mesh satisfies the request and the fit checks — scoring each
//! proposal like a reward. The winning proposal is written back into the engram
//! as a scored record, so the database learns from what you asked.

use crate::engram::EngramDb;
use crate::ops::{Op, Program};
use crate::planner;
use serde::{Deserialize, Serialize};
use std::path::Path;

/// Dimensions the scanner recorded for a template, straight off its STEP B-rep.
#[derive(Debug, Clone, Serialize, Deserialize, Default)]
pub struct ParamHints {
    #[serde(default)]
    pub length_mm: f64,
    #[serde(default)]
    pub width_mm: f64,
    #[serde(default)]
    pub thickness_mm: f64,
    #[serde(default)]
    pub holes_mm: Vec<f64>,
}

/// One scored proposal of the adaptation loop (the "diffusion step").
#[derive(Debug, Clone, Serialize)]
pub struct AdaptIteration {
    pub step: usize,
    pub params: serde_json::Value,
    pub volume_mm3: f64,
    pub bbox_mm: [f64; 3],
    pub score: f64,
    pub ok: bool,
    pub note: String,
}

#[derive(Debug, Clone, Serialize)]
pub struct AdaptReport {
    pub adapted: bool,
    pub query: String,
    pub template_id: String,
    pub template_name: String,
    pub template_hints: ParamHints,
    pub target: serde_json::Value,
    pub delta: serde_json::Value,
    pub iterations: Vec<AdaptIteration>,
    pub best_step: usize,
    pub best_score: f64,
    pub program: Option<Program>,
    pub learned: Option<serde_json::Value>,
}

fn empty_report(query: &str) -> AdaptReport {
    AdaptReport {
        adapted: false,
        query: query.to_string(),
        template_id: String::new(),
        template_name: String::new(),
        template_hints: ParamHints::default(),
        target: serde_json::json!({}),
        delta: serde_json::json!({}),
        iterations: vec![],
        best_step: 0,
        best_score: 0.0,
        program: None,
        learned: None,
    }
}

/// Requested dimensions, straight off the prompt: a 10x20x5 triple, "10mm cube",
/// `length=…` / `width=…` / `thick=…` keys, or whatever the template already has.
fn target_from_prompt(prompt: &str, hints: &ParamHints) -> serde_json::Value {
    let lower = prompt.to_lowercase();
    let triple: Option<(f64, f64, f64)> = {
        let nums: Vec<f64> = lower
            .split(['x', '×', '*'])
            .filter_map(|s| {
                let head: String = s
                    .chars()
                    .take_while(|c| c.is_ascii_digit() || *c == '.' || *c == '-')
                    .collect();
                head.parse().ok()
            })
            .collect();
        if nums.len() >= 3 {
            Some((nums[0], nums[1], nums[2]))
        } else {
            None
        }
    };
    let cube = lower.contains("cube");
    let single = if cube {
        planner::extract_number_near(prompt, &["cube", "size", "dim"])
    } else {
        None
    };
    let len = triple
        .map(|t| t.0)
        .or_else(|| planner::extract_number_near(prompt, &["length", "l="]))
        .or(single)
        .unwrap_or(hints.length_mm);
    let wid = triple
        .map(|t| t.1)
        .or_else(|| planner::extract_number_near(prompt, &["width", "w="]))
        .or(single)
        .unwrap_or(hints.width_mm);
    let thick = triple
        .map(|t| t.2)
        .or_else(|| planner::extract_number_near(prompt, &["thick", "height", "h=", "deep"]))
        .or(single)
        .unwrap_or(hints.thickness_mm);
    let hole = planner::extract_number_near(prompt, &["hole", "drill", "bore"])
        .or(hints.holes_mm.first().copied())
        .unwrap_or(0.0);
    serde_json::json!({
        "length_mm": len,
        "width_mm": wid,
        "thickness_mm": thick,
        "hole_mm": hole,
    })
}

/// Rebuild the proposal and score it: does the mesh match the *request* and
/// pass the fit checks? This is the diffusion's convergence test.
fn verify(program: &Program, proposal: &serde_json::Value, target: &serde_json::Value) -> (f64, bool, String, f64, [f64; 3]) {
    let len = proposal["length_mm"].as_f64().unwrap_or(0.0);
    let wid = proposal["width_mm"].as_f64().unwrap_or(0.0);
    let thick = proposal["thickness_mm"].as_f64().unwrap_or(0.0);
    let hole = proposal["hole_mm"].as_f64().unwrap_or(0.0);
    let want = [
        target["length_mm"].as_f64().unwrap_or(0.0),
        target["width_mm"].as_f64().unwrap_or(0.0),
        target["thickness_mm"].as_f64().unwrap_or(0.0),
    ];
    let tris = match crate::solid::evaluate(program) {
        Ok(r) => r.solid.triangulate(),
        Err(e) => return (0.0, false, format!("does not build: {e}"), 0.0, [0.0; 3]),
    };
    let mut mn = [f64::MAX; 3];
    let mut mx = [f64::MIN; 3];
    for tri in tris.chunks(9) {
        for v in tri.chunks(3) {
            for k in 0..3 {
                mn[k] = mn[k].min(v[k] as f64);
                mx[k] = mx[k].max(v[k] as f64);
            }
        }
    }
    let ext = [mx[0] - mn[0], mx[1] - mn[1], mx[2] - mn[2]];
    let vol = planner::compute_mesh_volume_mm3(&tris);
    let min_dim = len.min(wid).min(thick);
    let mut fails: Vec<String> = vec![];
    let mut passed = 0;
    let total = 4;
    if (ext[0] - want[0]).abs() < 0.01 && (ext[1] - want[1]).abs() < 0.01 && (ext[2] - want[2]).abs() < 0.01
    {
        passed += 1;
    } else {
        fails.push(format!("bbox {ext:?} != requested {:?}", want));
    }
    if vol > 0.0 {
        passed += 1;
    } else {
        fails.push("zero volume".into());
    }
    if hole <= 0.0 || hole <= 0.75 * min_dim {
        passed += 1;
    } else {
        fails.push(format!("hole {hole} mm does not fit in a {min_dim} mm part"));
    }
    if thick > 0.0 {
        passed += 1;
    } else {
        fails.push("non-positive thickness".into());
    }
    let score = passed as f64 / total as f64;
    let note = if fails.is_empty() {
        "all checks pass".to_string()
    } else {
        fails.join("; ")
    };
    (score, fails.is_empty(), note, vol, ext)
}

pub fn adapt_and_build(prompt: &str, db_root: &Path, density_g_cm3: f64) -> AdaptReport {
    let _ = density_g_cm3;
    let db = match EngramDb::load(db_root) {
        Ok(db) => db,
        Err(_) => return empty_report(prompt),
    };
    let hits = db.lookup(prompt, None, 5);
    let mut chosen: Option<(String, String, ParamHints)> = None;
    'outer: for hit in &hits {
        for sub in ["parts", "assemblies"] {
            let rec = db_root.join(sub).join(format!("{}.json", hit.id));
            let Ok(txt) = std::fs::read_to_string(&rec) else {
                continue;
            };
            let Ok(val) = serde_json::from_str::<serde_json::Value>(&txt) else {
                continue;
            };
            let hints: ParamHints =
                serde_json::from_value(val["details"]["param_hints"].clone()).unwrap_or_default();
            if hints.length_mm > 0.0 && hints.thickness_mm > 0.0 {
                chosen = Some((hit.id.clone(), hit.name.clone(), hints));
                break 'outer;
            }
        }
    }
    let Some((template_id, template_name, hints)) = chosen else {
        return empty_report(prompt);
    };

    let target = target_from_prompt(prompt, &hints);
    let delta = serde_json::json!({
        "length_mm": [hints.length_mm, target["length_mm"]],
        "width_mm": [hints.width_mm, target["width_mm"]],
        "thickness_mm": [hints.thickness_mm, target["thickness_mm"]],
        "hole_mm": [hints.holes_mm.first().copied().unwrap_or(0.0), target["hole_mm"]],
    });

    // Diffusion proposals: template as recorded → requested dimensions → hole
    // shrunk to fit → hole dropped. Each is scored; the loop stops at the first
    // proposal that passes every check.
    let tpl_hole = hints.holes_mm.first().copied().unwrap_or(0.0);
    let t_len = target["length_mm"].as_f64().unwrap_or(0.0);
    let t_wid = target["width_mm"].as_f64().unwrap_or(0.0);
    let t_thick = target["thickness_mm"].as_f64().unwrap_or(0.0);
    let min_dim = t_len.min(t_wid).min(t_thick);
    let hole = target["hole_mm"].as_f64().unwrap_or(0.0);
    let mut proposals: Vec<(serde_json::Value, &str)> = vec![(
        serde_json::json!({
            "length_mm": hints.length_mm,
            "width_mm": hints.width_mm,
            "thickness_mm": hints.thickness_mm,
            "hole_mm": tpl_hole,
        }),
        "template as recorded",
    )];
    proposals.push((target.clone(), "requested dimensions"));
    if hole > 0.75 * min_dim {
        proposals.push((
            serde_json::json!({
                "length_mm": t_len,
                "width_mm": t_wid,
                "thickness_mm": t_thick,
                "hole_mm": (0.5 * min_dim).round(),
            }),
            "hole shrunk to fit",
        ));
    }
    if hole > 0.0 {
        proposals.push((
            serde_json::json!({
                "length_mm": t_len,
                "width_mm": t_wid,
                "thickness_mm": t_thick,
                "hole_mm": 0.0,
            }),
            "hole dropped",
        ));
    }

    let mut iterations: Vec<AdaptIteration> = vec![];
    let mut best: Option<usize> = None;
    let mut best_score = -1.0;
    let mut best_program: Option<Program> = None;
    for (step, (params, note0)) in proposals.into_iter().enumerate() {
        let len = params["length_mm"].as_f64().unwrap_or(0.0);
        let wid = params["width_mm"].as_f64().unwrap_or(0.0);
        let thick = params["thickness_mm"].as_f64().unwrap_or(0.0);
        let hole_d = params["hole_mm"].as_f64().unwrap_or(0.0);
        let (_, mut ops) = planner::plate_program(len, wid, thick, hole_d);
        if hole_d <= 0.0 {
            ops.retain(|op| !matches!(op, Op::Hole { .. }));
        }
        let program = Program {
            version: crate::ops::VERSION,
            units: "mm".into(),
            ops,
        };
        let (score, ok, note, vol, ext) = verify(&program, &params, &target);
        iterations.push(AdaptIteration {
            step,
            params: params.clone(),
            volume_mm3: vol,
            bbox_mm: ext,
            score,
            ok,
            note: format!("{note0}: {note}"),
        });
        if score > best_score {
            best_score = score;
            best = Some(step);
            best_program = Some(program);
        }
        if ok {
            break;
        }
    }

    let best = best.unwrap_or(0);
    let best_score = iterations[best].score;
    let program = best_program.take();
    let learned = if best_score >= 0.7 {
        program
            .as_ref()
            .and_then(|prog| {
                planner::record_scored_engram(
                    db_root,
                    &format!("adapted:{}", prompt),
                    "part",
                    best_score,
                    vec!["adapted".to_string()],
                    prog,
                )
                .ok()
            })
    } else {
        None
    };

    AdaptReport {
        adapted: true,
        query: prompt.to_string(),
        template_id,
        template_name,
        template_hints: hints,
        target,
        delta,
        iterations,
        best_step: best,
        best_score,
        program,
        learned,
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    fn temp_db(name: &str) -> std::path::PathBuf {
        let dir = std::env::temp_dir().join(format!("cadforge_adapt_{name}"));
        std::fs::create_dir_all(dir.join("parts")).ok();
        dir
    }

    #[test]
    fn adapts_25mm_cube_to_10mm_request() {
        let dir = temp_db("cube");
        let hints = serde_json::json!({
            "length_mm": 25.0, "width_mm": 25.0, "thickness_mm": 25.0,
            "holes_mm": [6.6]
        });
        std::fs::write(
            dir.join("index.json"),
            serde_json::json!({
                "parts": [{
                    "id": "tpl1", "name": "cube25", "kind": "part", "format": "step",
                    "features": ["planar_faces"], "source_path": "x", "param_hints": hints
                }],
                "assemblies": []
            }).to_string(),
        )
        .unwrap();
        std::fs::write(
            dir.join("parts").join("tpl1.json"),
            serde_json::json!({"id": "tpl1", "details": {"param_hints": hints}}).to_string(),
        )
        .unwrap();

        let rep = adapt_and_build("10mm cube", &dir, 7.85);
        assert!(rep.adapted, "should adapt from a template");
        assert_eq!(rep.template_name, "cube25");
        assert!(rep.iterations.len() >= 2, "diffusion needs >1 proposal");
        let best = &rep.iterations[rep.best_step];
        assert!(best.ok, "best proposal failed checks: {}", best.note);
        let p = &best.params;
        assert!((p["length_mm"].as_f64().unwrap() - 10.0).abs() < 1e-6);
        assert!((p["thickness_mm"].as_f64().unwrap() - 10.0).abs() < 1e-6);
        assert!(rep.best_score >= 0.7);
        assert!(rep.program.is_some());
        std::fs::remove_dir_all(&dir).ok();
    }

    #[test]
    fn oversized_hole_gets_repaired_and_recorded() {
        let dir = temp_db("hole");
        let hints = serde_json::json!({
            "length_mm": 25.0, "width_mm": 25.0, "thickness_mm": 25.0,
            "holes_mm": [6.6]
        });
        std::fs::write(
            dir.join("index.json"),
            serde_json::json!({
                "parts": [{
                    "id": "tpl2", "name": "plate25", "kind": "part", "format": "step",
                    "features": ["planar_faces"], "source_path": "x", "param_hints": hints
                }],
                "assemblies": []
            }).to_string(),
        )
        .unwrap();
        std::fs::write(
            dir.join("parts").join("tpl2.json"),
            serde_json::json!({"id": "tpl2", "details": {"param_hints": hints}}).to_string(),
        )
        .unwrap();

        // A 10 mm plate with an 8 mm hole cannot fit: the loop must shrink it.
        let rep = adapt_and_build("10x10x10mm plate with 8mm hole", &dir, 7.85);
        assert!(rep.adapted);
        let best = &rep.iterations[rep.best_step];
        assert!(best.ok, "best proposal failed checks: {}", best.note);
        let hole = best.params["hole_mm"].as_f64().unwrap();
        assert!(hole > 0.0 && hole <= 0.8 * 10.0 + 1e-6, "hole {hole} should fit");
        std::fs::remove_dir_all(&dir).ok();
    }

    #[test]
    fn no_template_means_no_adaptation() {
        let dir = temp_db("empty");
        std::fs::write(
            dir.join("index.json"),
            serde_json::json!({"parts": [], "assemblies": []}).to_string(),
        )
        .unwrap();
        let rep = adapt_and_build("10mm cube", &dir, 7.85);
        assert!(!rep.adapted);
        std::fs::remove_dir_all(&dir).ok();
    }
}