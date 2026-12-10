//! Collect-First, Generate-Last Recursive CAD Planner & Score-to-Learn Loop.
//!
//! Combines:
//! 1. Multi-pass Engram Lookup (`crate::engram::EngramDb`)
//! 2. Deterministic CAD Math & Standards (`crate::cad_math`)
//! 3. Native Rust Solid Mesh + STEP AP214 Writer (`crate::solid`, `crate::step_writer`)
//! 4. Score-to-Learn feedback persistence into the Engram database.

use crate::cad_math;
use crate::engram::EngramDb;
use crate::ops::{Op, Profile, Program};
use crate::step_writer::program_to_step;
use serde::{Deserialize, Serialize};
use std::path::Path;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PlanSpec {
    pub intent_kind: String,
    pub prompt: String,
    pub is_assembly: bool,
    pub subcomponents: Vec<String>,
    pub parameters: serde_json::Value,
    pub engram_matches: Vec<String>,
    pub math_equations_applied: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct PlannedOutput {
    pub spec: PlanSpec,
    pub program: Program,
    pub step_code: String,
    pub triangle_count: usize,
    pub volume_mm3: f64,
    pub estimated_mass_g: f64,
}

/// Find the number that sits next to any of the keywords, in either order:
/// "24 teeth", "teeth 24", "teeth=24", "z=24" or "module 2.0". The old version
/// only looked after the keyword and stripped arbitrary letters, so
/// "24 teeth module 2" read the *module* number and clamped teeth to its floor.
pub fn extract_number_near(text: &str, keys: &[&str]) -> Option<f64> {
    let chars: Vec<char> = text.chars().collect();
    let is_num = |c: char| c.is_ascii_digit() || c == '.';

    fn num_after(chars: &[char], mut i: usize) -> Option<f64> {
        while i < chars.len() && matches!(chars[i], ' ' | '=' | ':' | '\t') {
            i += 1;
        }
        if i >= chars.len() || !chars[i].is_ascii_digit() {
            return None;
        }
        let start = i;
        while i < chars.len() && (chars[i].is_ascii_digit() || chars[i] == '.') {
            i += 1;
        }
        chars[start..i].iter().collect::<String>().parse().ok()
    }

    fn num_before(chars: &[char], mut pos: usize) -> Option<f64> {
        // Separators first.
        while pos > 0 && matches!(chars[pos - 1], ' ' | '-' | '_') {
            pos -= 1;
        }
        // A number directly before the keyword: "24 teeth".
        if pos > 0 && (chars[pos - 1].is_ascii_digit() || chars[pos - 1] == '.') {
            let end = pos;
            while pos > 0 && (chars[pos - 1].is_ascii_digit() || chars[pos - 1] == '.') {
                pos -= 1;
            }
            if let Some(v) = chars[pos..end].iter().collect::<String>().parse::<f64>().ok() {
                return Some(v);
            }
        }
        // Otherwise one unit token may sit between: "12mm thick". At most one
        // token, so "wheels and thick" never reaches back to the 4 of "4 wheels".
        let mut j = pos;
        let mut letters = 0;
        while j > 0 && chars[j - 1].is_alphabetic() && letters < 8 {
            j -= 1;
            letters += 1;
        }
        if letters == 0 {
            return None;
        }
        while j > 0 && matches!(chars[j - 1], ' ' | '-' | '_') {
            j -= 1;
        }
        if j == 0 || !(chars[j - 1].is_ascii_digit() || chars[j - 1] == '.') {
            return None;
        }
        let end = j;
        while j > 0 && (chars[j - 1].is_ascii_digit() || chars[j - 1] == '.') {
            j -= 1;
        }
        chars[j..end].iter().collect::<String>().parse().ok()
    }

    for k in keys {
        let mut from = 0usize;
        while let Some(rel) = text[from..].find(*k) {
            let abs = from + rel;
            if let Some(v) = num_after(&chars, abs + k.chars().count()) {
                return Some(v);
            }
            if let Some(v) = num_before(&chars, abs) {
                return Some(v);
            }
            from = abs + k.chars().count();
        }
    }
    None
}

/// Stage 1 & 2 & 3 & 4: Collect requirements -> Engram lookup -> Math lock-in -> Program + STEP + Mesh.
/// Plate / cube family builder, shared by the planner and the template-adaptation
/// loop (`src/adapt.rs`): retrieval-adapted programs stay identical to
/// planner-generated ones, so rewards, STEP export and the viewer all agree.
pub fn plate_program(len: f64, wid: f64, thick: f64, hole_d: f64) -> (serde_json::Value, Vec<Op>) {
    let hx = len * 0.5;
    let hy = wid * 0.5;
    let ops = vec![
        Op::Extrude {
            profile: Profile::Polygon {
                points: vec![
                    [-hx, -hy, 0.0],
                    [hx, -hy, 0.0],
                    [hx, hy, 0.0],
                    [-hx, hy, 0.0],
                ],
            },
            distance: thick,
            direction: [0.0, 0.0, 1.0],
        },
        Op::Hole {
            diameter: hole_d,
            through: true,
            depth: 0.0,
            at: [0.0, 0.0, 0.0],
            axis: [0.0, 0.0, 1.0],
        },
    ];
    (
        serde_json::json!({
            "length_mm": len,
            "width_mm": wid,
            "thickness_mm": thick,
            "hole_diameter_mm": hole_d
        }),
        ops,
    )
}

pub fn plan_and_build(prompt: &str, db_root: &Path, material_density_g_cm3: f64) -> PlannedOutput {
    let lower = prompt.to_ascii_lowercase();

    let engram_matches: Vec<String> = EngramDb::load(db_root)
        .map(|db| {
            db.lookup(prompt, None, 5)
                .into_iter()
                .map(|h| format!("[{}] {} ({})", h.kind, h.name, h.features.join(",")))
                .collect()
        })
        .unwrap_or_default();

    let mut equations = Vec::new();
    let (intent_kind, is_assembly, subcomponents, params, ops) = if lower.contains("gear") {
        let teeth = extract_number_near(&lower, &["teeth", "tooth", "z="])
            .unwrap_or(20.0)
            .clamp(6.0, 120.0) as usize;
        let module_mm = extract_number_near(&lower, &["module", "m="])
            .unwrap_or(2.0)
            .clamp(0.5, 10.0);
        let thickness = extract_number_near(&lower, &["thick", "height", "h="])
            .unwrap_or(10.0)
            .clamp(2.0, 100.0);
        let bore = extract_number_near(&lower, &["bore", "hole"])
            .unwrap_or_else(|| cad_math::iso_clearance_hole_mm("M6", cad_math::FitClass::Normal).unwrap_or(6.6));

        let pitch_d = cad_math::gear_pitch_diameter(module_mm, teeth);
        let outer_d = cad_math::gear_outer_diameter(module_mm, teeth);
        let poly = cad_math::spur_gear_polygon(module_mm, teeth, 20.0);
        let pcd = (pitch_d * 0.55).max(bore + 8.0);
        let bolt_pts = cad_math::bolt_circle_positions([0.0, 0.0, 0.0], pcd, 4, 45.0);
        let m3_clear = cad_math::iso_clearance_hole_mm("M3", cad_math::FitClass::Normal).unwrap_or(3.4);

        equations.push(format!("d_pitch = m * z = {module_mm} * {teeth} = {pitch_d:.2} mm"));
        equations.push(format!("d_outer = m * (z + 2) = {outer_d:.2} mm"));
        equations.push(format!("bolt_circle = 4x M3 clearance ({m3_clear:.1} mm) on PCD {pcd:.2} mm"));

        (
            "spur_gear".to_string(),
            false,
            vec!["gear_blank".into(), "center_bore".into(), "mounting_bolt_circle".into()],
            serde_json::json!({
                "teeth": teeth,
                "module_mm": module_mm,
                "pitch_diameter_mm": pitch_d,
                "outer_diameter_mm": outer_d,
                "bore_mm": bore,
                "thickness_mm": thickness
            }),
            vec![
                Op::Extrude {
                    profile: Profile::Polygon { points: poly },
                    distance: thickness,
                    direction: [0.0, 0.0, 1.0],
                },
                Op::Hole {
                    diameter: bore,
                    through: true,
                    depth: 0.0,
                    at: [0.0, 0.0, 0.0],
                    axis: [0.0, 0.0, 1.0],
                },
                Op::HolePattern {
                    diameter: m3_clear,
                    through: true,
                    depth: 0.0,
                    positions: bolt_pts,
                    axis: [0.0, 0.0, 1.0],
                },
            ],
        )
    } else if lower.contains("robot") || lower.contains("rover") || lower.contains("wheel") || lower.contains("chassis") {
        let len = extract_number_near(&lower, &["length", "l="]).unwrap_or(160.0).clamp(40.0, 600.0);
        let wid = extract_number_near(&lower, &["width", "w="]).unwrap_or(110.0).clamp(40.0, 400.0);
        let thick = extract_number_near(&lower, &["thick", "h="]).unwrap_or(6.0).clamp(2.0, 30.0);
        let wheel_d = extract_number_near(&lower, &["wheel", "diameter"]).unwrap_or(56.0).clamp(20.0, 200.0);
        let m4_clear = cad_math::iso_clearance_hole_mm("M4", cad_math::FitClass::Normal).unwrap_or(4.5);

        let hx = len * 0.5;
        let hy = wid * 0.5;
        let mount_dx = hx - 16.0;
        let mount_dy = hy - 14.0;
        let wheel_pts = if lower.contains("3 wheel") || lower.contains("three wheel") || lower.contains("3-wheel") {
            vec![
                [-mount_dx, -mount_dy, 0.0],
                [-mount_dx, mount_dy, 0.0],
                [mount_dx, 0.0, 0.0],
            ]
        } else {
            vec![
                [-mount_dx, -mount_dy, 0.0],
                [mount_dx, -mount_dy, 0.0],
                [mount_dx, mount_dy, 0.0],
                [-mount_dx, mount_dy, 0.0],
            ]
        };
        let n_wheels = wheel_pts.len();
        equations.push(format!("chassis = {len:.1} x {wid:.1} x {thick:.1} mm"));
        equations.push(format!("{n_wheels}-wheel mount symmetry with M4 clearance ({m4_clear:.1} mm)"));
        equations.push(format!("wheel_outer_diameter = {wheel_d:.1} mm"));

        let mut ops = vec![
            Op::Extrude {
                profile: Profile::Polygon {
                    points: vec![[-hx, -hy, 0.0], [hx, -hy, 0.0], [hx, hy, 0.0], [-hx, hy, 0.0]],
                },
                distance: thick,
                direction: [0.0, 0.0, 1.0],
            },
            Op::HolePattern {
                diameter: m4_clear,
                through: true,
                depth: 0.0,
                positions: wheel_pts.clone(),
                axis: [0.0, 0.0, 1.0],
            },
        ];
        // Add cylindrical wheel hubs positioned symmetrically around the chassis
        for wp in &wheel_pts {
            let side_y = if wp[1] >= 0.0 { hy + 10.0 } else { -hy - 10.0 };
            ops.push(Op::Extrude {
                profile: Profile::Circle {
                    center: [wp[0], side_y, 0.0],
                    diameter: wheel_d * 0.5,
                    normal: [0.0, 0.0, 1.0],
                },
                distance: thick * 2.5,
                direction: [0.0, 0.0, 1.0],
            });
        }

        (
            "robot_chassis_assembly".to_string(),
            true,
            vec!["base_chassis_plate".into(), "motor_mounts".into(), format!("wheels_x{n_wheels}")],
            serde_json::json!({
                "length_mm": len,
                "width_mm": wid,
                "thickness_mm": thick,
                "wheel_count": n_wheels,
                "wheel_diameter_mm": wheel_d,
                "mount_hole_mm": m4_clear
            }),
            ops,
        )
    } else {
        let len = extract_number_near(&lower, &["length", "l="]).unwrap_or(80.0).clamp(10.0, 500.0);
        let wid = extract_number_near(&lower, &["width", "w="]).unwrap_or(50.0).clamp(10.0, 500.0);
        let thick = extract_number_near(&lower, &["thick", "height", "h="]).unwrap_or(8.0).clamp(1.0, 200.0);
        let hole_d = extract_number_near(&lower, &["hole", "bore", "d="])
            .unwrap_or_else(|| cad_math::iso_clearance_hole_mm("M5", cad_math::FitClass::Normal).unwrap_or(5.5));
        equations.push(format!("plate = {len:.1} x {wid:.1} x {thick:.1} mm"));
        equations.push(format!("center_hole = {hole_d:.2} mm"));

        let (params, ops) = plate_program(len, wid, thick, hole_d);
        (
            "parametric_plate".to_string(),
            false,
            vec!["base_plate".into(), "center_bore".into()],
            params,
            ops,
        )
    };

    let program = Program {
        version: crate::ops::VERSION,
        units: "mm".into(),
        ops,
    };
    let step_code = program_to_step(&intent_kind, &program);
    let tris = crate::solid::evaluate(&program)
        .map(|r| r.solid.triangulate())
        .unwrap_or_default();
    let tri_count = tris.len() / 9;
    let vol_mm3 = compute_mesh_volume_mm3(&tris);
    let mass_g = cad_math::mass_grams(vol_mm3, material_density_g_cm3);

    PlannedOutput {
        spec: PlanSpec {
            intent_kind,
            prompt: prompt.to_string(),
            is_assembly,
            subcomponents,
            parameters: params,
            engram_matches,
            math_equations_applied: equations,
        },
        program,
        step_code,
        triangle_count: tri_count,
        volume_mm3: vol_mm3,
        estimated_mass_g: mass_g,
    }
}

pub fn compute_mesh_volume_mm3(tris: &[f32]) -> f64 {
    let mut vol6 = 0.0f64;
    for t in tris.chunks_exact(9) {
        let a = [t[0] as f64, t[1] as f64, t[2] as f64];
        let b = [t[3] as f64, t[4] as f64, t[5] as f64];
        let c = [t[6] as f64, t[7] as f64, t[8] as f64];
        let cx = b[1] * c[2] - b[2] * c[1];
        let cy = b[2] * c[0] - b[0] * c[2];
        let cz = b[0] * c[1] - b[1] * c[0];
        vol6 += a[0] * cx + a[1] * cy + a[2] * cz;
    }
    (vol6 / 6.0).abs()
}

/// Record a positively scored generation back into the Engram DB so the system learns over time.
pub fn record_scored_engram(
    db_root: &Path,
    name: &str,
    kind: &str,
    score: f64,
    features: Vec<String>,
    program: &Program,
) -> Result<serde_json::Value, String> {
    if score < 0.7 {
        return Ok(serde_json::json!({
            "learned": false,
            "reason": "score below 0.7 threshold; not added to Engram DB"
        }));
    }
    let sub = if kind == "assembly" { "assemblies" } else { "parts" };
    let out_dir = db_root.join(sub);
    std::fs::create_dir_all(&out_dir).map_err(|e| format!("mkdir failed: {e}"))?;

    let id = uuid::Uuid::new_v4().to_string().replace('-', "")[..16].to_string();
    let step_text = program_to_step(name, program);
    let step_path = out_dir.join(format!("{id}.step"));
    std::fs::write(&step_path, step_text).map_err(|e| format!("write step failed: {e}"))?;

    let record = serde_json::json!({
        "id": id,
        "name": name,
        "kind": kind,
        "format": "cadforge_learned_step",
        "score": score,
        "features": features,
        "program": program,
        "source_path": step_path.to_string_lossy(),
    });
    std::fs::write(out_dir.join(format!("{id}.json")), serde_json::to_string_pretty(&record).unwrap())
        .map_err(|e| format!("write json failed: {e}"))?;

    // Append into index.json if it exists
    let idx_path = db_root.join("index.json");
    if let Ok(raw) = std::fs::read_to_string(&idx_path) {
        if let Ok(mut idx) = serde_json::from_str::<serde_json::Value>(&raw) {
            let key = if kind == "assembly" { "assemblies" } else { "parts" };
            let count_key = if kind == "assembly" { "assemblies_count" } else { "parts_count" };
            if let Some(arr) = idx.get_mut(key).and_then(|v| v.as_array_mut()) {
                arr.push(serde_json::json!({
                    "id": id,
                    "name": name,
                    "kind": kind,
                    "format": "cadforge_learned_step",
                    "features": features,
                    "source_path": step_path.to_string_lossy(),
                }));
                let n = arr.len();
                idx[count_key] = serde_json::json!(n);
            }
            let _ = std::fs::write(&idx_path, serde_json::to_string_pretty(&idx).unwrap());
        }
    }

    Ok(serde_json::json!({
        "learned": true,
        "id": id,
        "kind": kind,
        "step_path": step_path.to_string_lossy(),
    }))
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn planner_builds_real_spur_gear_and_step() {
        let dir = std::env::temp_dir().join(format!("cadforge-plan-{}", uuid::Uuid::new_v4()));
        let out = plan_and_build("24 teeth module 2.0 spur gear", &dir, 2.70);
        assert_eq!(out.spec.intent_kind, "spur_gear");
        assert!(out.triangle_count > 100);
        assert!(out.step_code.contains("EXTRUDED_AREA_SOLID"));
        assert!(out.volume_mm3 > 0.0);
    }

    #[test]
    fn planner_reads_leading_numbers_too() {
        // "24 teeth" used to read the *module* number and clamp teeth to 6.
        let dir = std::env::temp_dir().join(format!("cadforge-plan-num-{}", uuid::Uuid::new_v4()));
        let out = plan_and_build("24 teeth module 2.0 spur gear, 12mm thick, 8mm bore", &dir, 2.70);
        assert_eq!(out.spec.parameters["teeth"], 24);
        assert_eq!(out.spec.parameters["module_mm"], 2.0);
        assert_eq!(out.spec.parameters["thickness_mm"], 12.0);
        assert_eq!(out.spec.parameters["bore_mm"], 8.0);
    }

    #[test]
    fn planner_builds_3_wheel_robot_chassis_assembly() {
        let dir = std::env::temp_dir().join(format!("cadforge-robot-{}", uuid::Uuid::new_v4()));
        let out = plan_and_build("3 wheel robot chassis", &dir, 1.24);
        assert_eq!(out.spec.intent_kind, "robot_chassis_assembly");
        assert!(out.spec.is_assembly);
        assert_eq!(out.spec.parameters["wheel_count"], 3);
        assert!(out.triangle_count > 0);
    }
}
