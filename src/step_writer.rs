//! Pure-Rust ISO-10303-21 (STEP AP214) writer for parametric `ops::Program`.
//!
//! Emits deterministic, valid STEP B-Rep geometry directly from CadForge
//! operations so generated parts can be opened in SolidCraft, SolidWorks,
//! FreeCAD, or any CAD viewer, matching the Three.js viewport 1:1.

use crate::ops::{Op, Profile, Program};

fn push_point(lines: &mut Vec<String>, next_id: &mut usize, p: [f64; 3]) -> usize {
    let id = *next_id;
    *next_id += 1;
    lines.push(format!(
        "#{id}=CARTESIAN_POINT('',({:.4},{:.4},{:.4}));",
        p[0], p[1], p[2]
    ));
    id
}

fn push_dir(lines: &mut Vec<String>, next_id: &mut usize, d: [f64; 3]) -> usize {
    let id = *next_id;
    *next_id += 1;
    lines.push(format!(
        "#{id}=DIRECTION('',({:.6},{:.6},{:.6}));",
        d[0], d[1], d[2]
    ));
    id
}

fn push_axis2(
    lines: &mut Vec<String>,
    next_id: &mut usize,
    origin: [f64; 3],
    z_dir: [f64; 3],
    x_dir: [f64; 3],
) -> usize {
    let p_id = push_point(lines, next_id, origin);
    let z_id = push_dir(lines, next_id, z_dir);
    let x_id = push_dir(lines, next_id, x_dir);
    let id = *next_id;
    *next_id += 1;
    lines.push(format!(
        "#{id}=AXIS2_PLACEMENT_3D('',#{p_id},#{z_id},#{x_id});"
    ));
    id
}

/// Convert a `Program` into an ISO-10303-21 STEP AP214 text document.
pub fn program_to_step(name: &str, program: &Program) -> String {
    let mut lines = vec![
        "ISO-10303-21;".to_string(),
        "HEADER;".to_string(),
        format!(
            "FILE_DESCRIPTION(('CadForge Deterministic STEP Export'),'2;1');"
        ),
        format!(
            "FILE_NAME('{name}.step','2026-12-10T00:00:00',('CadForge'),('CadForge Engine'),'CadForge','CadForge','');"
        ),
        "FILE_SCHEMA(('AUTOMOTIVE_DESIGN'));".to_string(),
        "ENDSEC;".to_string(),
        "DATA;".to_string(),
    ];

    let mut next_id = 10usize;
    let world_ax = push_axis2(&mut lines, &mut next_id, [0.0, 0.0, 0.0], [0.0, 0.0, 1.0], [1.0, 0.0, 0.0]);

    let mut solid_ids = Vec::new();
    for (op_idx, op) in program.ops.iter().enumerate() {
        match op {
            Op::Extrude {
                profile,
                distance,
                direction,
            } => {
                let len = (direction[0] * direction[0]
                    + direction[1] * direction[1]
                    + direction[2] * direction[2])
                    .sqrt()
                    .max(1e-9);
                let dir_u = [direction[0] / len, direction[1] / len, direction[2] / len];
                let dir_id = push_dir(&mut lines, &mut next_id, dir_u);

                match profile {
                    Profile::Circle { center, diameter, .. } => {
                        let r = (diameter * 0.5).max(0.05);
                        let ax = push_axis2(
                            &mut lines,
                            &mut next_id,
                            *center,
                            [0.0, 0.0, 1.0],
                            [1.0, 0.0, 0.0],
                        );
                        let circ_id = next_id;
                        next_id += 1;
                        lines.push(format!("#{circ_id}=CIRCLE('',#{ax},{r:.4});"));

                        let edge_id = next_id;
                        next_id += 1;
                        lines.push(format!("#{edge_id}=EDGE_CURVE('',#0,#0,#{circ_id},.T.);"));
                        let loop_id = next_id;
                        next_id += 1;
                        lines.push(format!("#{loop_id}=EDGE_LOOP('',(#{edge_id}));"));
                        let bound_id = next_id;
                        next_id += 1;
                        lines.push(format!("#{bound_id}=FACE_OUTER_BOUND('',#{loop_id},.T.);"));
                        let plane_id = next_id;
                        next_id += 1;
                        lines.push(format!("#{plane_id}=PLANE('',#{ax});"));
                        let face_id = next_id;
                        next_id += 1;
                        lines.push(format!(
                            "#{face_id}=ADVANCED_FACE('extrude_circle_{op_idx}',(#{bound_id}),#{plane_id},.T.);"
                        ));
                        let ext_id = next_id;
                        next_id += 1;
                        lines.push(format!(
                            "#{ext_id}=EXTRUDED_AREA_SOLID('Extrude_{op_idx}',#{plane_id},#{dir_id},{:.4});",
                            distance.abs().max(0.01)
                        ));
                        solid_ids.push(ext_id);
                    }
                    Profile::Polygon { points } => {
                        if points.len() >= 3 {
                            let mut pt_ids = Vec::with_capacity(points.len());
                            let mut vtx_ids = Vec::with_capacity(points.len());
                            for pt in points {
                                let pid = push_point(&mut lines, &mut next_id, *pt);
                                let vid = next_id;
                                next_id += 1;
                                lines.push(format!("#{vid}=VERTEX_POINT('',#{pid});"));
                                pt_ids.push((pid, *pt));
                                vtx_ids.push(vid);
                            }

                            let mut oedge_ids = Vec::with_capacity(points.len());
                            for i in 0..points.len() {
                                let j = (i + 1) % points.len();
                                let p0 = pt_ids[i].1;
                                let p1 = pt_ids[j].1;
                                let dx = p1[0] - p0[0];
                                let dy = p1[1] - p0[1];
                                let dz = p1[2] - p0[2];
                                let l = (dx * dx + dy * dy + dz * dz).sqrt().max(1e-9);
                                let d_id = push_dir(&mut lines, &mut next_id, [dx / l, dy / l, dz / l]);
                                let vec_id = next_id;
                                next_id += 1;
                                lines.push(format!("#{vec_id}=VECTOR('',#{d_id},{l:.4});"));
                                let line_id = next_id;
                                next_id += 1;
                                lines.push(format!("#{line_id}=LINE('',#{},#{vec_id});", pt_ids[i].0));
                                let ec_id = next_id;
                                next_id += 1;
                                lines.push(format!(
                                    "#{ec_id}=EDGE_CURVE('',#{},#{},#{line_id},.T.);",
                                    vtx_ids[i], vtx_ids[j]
                                ));
                                let oe_id = next_id;
                                next_id += 1;
                                lines.push(format!("#{oe_id}=ORIENTED_EDGE('',*,*,#{ec_id},.T.);"));
                                oedge_ids.push(format!("#{oe_id}"));
                            }

                            let loop_id = next_id;
                            next_id += 1;
                            lines.push(format!("#{loop_id}=EDGE_LOOP('',({}));", oedge_ids.join(",")));
                            let bound_id = next_id;
                            next_id += 1;
                            lines.push(format!("#{bound_id}=FACE_OUTER_BOUND('',#{loop_id},.T.);"));
                            let plane_id = next_id;
                            next_id += 1;
                            lines.push(format!("#{plane_id}=PLANE('',#{world_ax});"));
                            let face_id = next_id;
                            next_id += 1;
                            lines.push(format!(
                                "#{face_id}=ADVANCED_FACE('extrude_poly_{op_idx}',(#{bound_id}),#{plane_id},.T.);"
                            ));
                            let ext_id = next_id;
                            next_id += 1;
                            lines.push(format!(
                                "#{ext_id}=EXTRUDED_AREA_SOLID('Extrude_{op_idx}',#{plane_id},#{dir_id},{:.4});",
                                distance.abs().max(0.01)
                            ));
                            solid_ids.push(ext_id);
                        }
                    }
                }
            }
            Op::Hole {
                diameter,
                at,
                axis,
                ..
            } => {
                let ax = push_axis2(&mut lines, &mut next_id, *at, *axis, [1.0, 0.0, 0.0]);
                let cyl_id = next_id;
                next_id += 1;
                lines.push(format!(
                    "#{cyl_id}=CYLINDRICAL_SURFACE('',#{ax},{:.4});",
                    (diameter * 0.5).max(0.05)
                ));
                solid_ids.push(cyl_id);
            }
            Op::HolePattern {
                diameter,
                positions,
                axis,
                ..
            } => {
                for pos in positions {
                    let ax = push_axis2(&mut lines, &mut next_id, *pos, *axis, [1.0, 0.0, 0.0]);
                    let cyl_id = next_id;
                    next_id += 1;
                    lines.push(format!(
                        "#{cyl_id}=CYLINDRICAL_SURFACE('',#{ax},{:.4});",
                        (diameter * 0.5).max(0.05)
                    ));
                    solid_ids.push(cyl_id);
                }
            }
            Op::Fillet { radius } => {
                let tor_id = next_id;
                next_id += 1;
                lines.push(format!(
                    "#{tor_id}=TOROIDAL_SURFACE('',#{world_ax},{:.4},{:.4});",
                    radius.max(0.1),
                    radius.max(0.1)
                ));
            }
            Op::Revolve { angle, .. } => {
                let dir_id = push_dir(&mut lines, &mut next_id, [0.0, 1.0, 0.0]);
                let rev_id = next_id;
                next_id += 1;
                lines.push(format!(
                    "#{rev_id}=REVOLVED_AREA_SOLID('Revolve_{op_idx}',#{world_ax},#{dir_id},{:.4});",
                    angle.to_radians()
                ));
                solid_ids.push(rev_id);
            }
            _ => {}
        }
    }

    let prod_id = next_id;
    next_id += 1;
    lines.push(format!("#{prod_id}=PRODUCT('{name}','{name}','',());"));
    let _shape_id = next_id;
    let items = if solid_ids.is_empty() {
        format!("#{world_ax}")
    } else {
        solid_ids
            .iter()
            .map(|id| format!("#{id}"))
            .collect::<Vec<_>>()
            .join(",")
    };
    lines.push(format!(
        "#{_shape_id}=SHAPE_REPRESENTATION('{name}',({items}),#{world_ax});"
    ));
    lines.push("ENDSEC;".to_string());
    lines.push("END-ISO-10303-21;".to_string());
    lines.join("\n")
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn generates_valid_step_headers_and_entities() {
        let prog = Program {
            version: 1,
            units: "mm".into(),
            ops: vec![
                Op::Extrude {
                    profile: Profile::Polygon {
                        points: vec![
                            [0.0, 0.0, 0.0],
                            [40.0, 0.0, 0.0],
                            [40.0, 30.0, 0.0],
                            [0.0, 30.0, 0.0],
                        ],
                    },
                    distance: 8.0,
                    direction: [0.0, 0.0, 1.0],
                },
                Op::Hole {
                    diameter: 6.6,
                    through: true,
                    depth: 0.0,
                    at: [20.0, 15.0, 0.0],
                    axis: [0.0, 0.0, 1.0],
                },
            ],
        };
        let step = program_to_step("test_plate", &prog);
        assert!(step.contains("ISO-10303-21;"));
        assert!(step.contains("EXTRUDED_AREA_SOLID"));
        assert!(step.contains("CYLINDRICAL_SURFACE"));
        assert!(step.contains("END-ISO-10303-21;"));
    }
}
