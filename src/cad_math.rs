//! Deterministic CAD Engineering Math & Standards ("Absolute Truth" Layer).
//!
//! Exact equations for gears, ISO fastener clearances, polar bolt circles,
//! tessellation chord tolerances, and mass/material calculations so the AI
//! never has to guess geometry or engineering math.

use std::f64::consts::PI;

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum FitClass {
    Close,
    Normal,
    Loose,
}

#[derive(Debug, Clone, Copy, PartialEq, Eq)]
pub enum MeshQuality {
    Standard,
    Fine,
    Finest,
}

/// ISO 273 metric fastener clearance hole diameter in mm.
pub fn iso_clearance_hole_mm(thread: &str, fit: FitClass) -> Option<f64> {
    let key = thread.trim().to_ascii_uppercase();
    let (close, normal, loose) = match key.as_str() {
        "M2" => (2.2, 2.4, 2.6),
        "M2.5" => (2.7, 2.9, 3.1),
        "M3" => (3.2, 3.4, 3.6),
        "M4" => (4.3, 4.5, 4.8),
        "M5" => (5.3, 5.5, 5.8),
        "M6" => (6.4, 6.6, 7.0),
        "M8" => (8.4, 9.0, 10.0),
        "M10" => (10.5, 11.0, 12.0),
        "M12" => (13.0, 13.5, 14.5),
        _ => return None,
    };
    Some(match fit {
        FitClass::Close => close,
        FitClass::Normal => normal,
        FitClass::Loose => loose,
    })
}

/// Standard metric tap drill diameter in mm (approx D - pitch).
pub fn iso_tap_drill_mm(thread: &str) -> Option<f64> {
    match thread.trim().to_ascii_uppercase().as_str() {
        "M2" => Some(1.6),
        "M2.5" => Some(2.05),
        "M3" => Some(2.5),
        "M4" => Some(3.3),
        "M5" => Some(4.2),
        "M6" => Some(5.0),
        "M8" => Some(6.8),
        "M10" => Some(8.5),
        "M12" => Some(10.2),
        _ => None,
    }
}

/// Exact polar bolt-circle positions on the XY plane at `center[2]`.
pub fn bolt_circle_positions(
    center: [f64; 3],
    pcd_mm: f64,
    count: usize,
    start_angle_deg: f64,
) -> Vec<[f64; 3]> {
    if count == 0 || pcd_mm <= 0.0 {
        return Vec::new();
    }
    let r = pcd_mm * 0.5;
    let start_rad = start_angle_deg.to_radians();
    (0..count)
        .map(|i| {
            let theta = start_rad + 2.0 * PI * (i as f64) / (count as f64);
            [
                center[0] + r * theta.cos(),
                center[1] + r * theta.sin(),
                center[2],
            ]
        })
        .collect()
}

/// Spur gear pitch diameter: d = m * z.
pub fn gear_pitch_diameter(module_mm: f64, teeth: usize) -> f64 {
    module_mm * (teeth as f64)
}

/// Spur gear outer (tip) diameter: d_a = m * (z + 2).
pub fn gear_outer_diameter(module_mm: f64, teeth: usize) -> f64 {
    module_mm * ((teeth as f64) + 2.0)
}

/// Spur gear root diameter: d_f = m * (z - 2.5).
pub fn gear_root_diameter(module_mm: f64, teeth: usize) -> f64 {
    (module_mm * ((teeth as f64) - 2.5)).max(module_mm * 0.5)
}

/// Center-to-center distance for two meshing spur gears: a = m * (z1 + z2) / 2.
pub fn gear_center_distance(module_mm: f64, teeth_1: usize, teeth_2: usize) -> f64 {
    0.5 * module_mm * ((teeth_1 + teeth_2) as f64)
}

/// Closed 2D spur gear tooth polygon in XY (z = 0) with involute-approximated flanks.
pub fn spur_gear_polygon(module_mm: f64, teeth: usize, pressure_angle_deg: f64) -> Vec<[f64; 3]> {
    if teeth < 4 || module_mm <= 0.0 {
        return Vec::new();
    }
    let rp = 0.5 * gear_pitch_diameter(module_mm, teeth);
    let ra = 0.5 * gear_outer_diameter(module_mm, teeth);
    let rf = 0.5 * gear_root_diameter(module_mm, teeth);
    let _rb = rp * pressure_angle_deg.to_radians().cos();

    let pitch_angle = 2.0 * PI / (teeth as f64);
    let half_tooth_pitch = 0.25 * pitch_angle;
    let half_tooth_tip = 0.14 * pitch_angle;
    let half_tooth_root = 0.32 * pitch_angle;

    let mut pts = Vec::with_capacity(teeth * 6);
    for i in 0..teeth {
        let c = (i as f64) * pitch_angle;
        let a_root_l = c - half_tooth_root;
        let a_pitch_l = c - half_tooth_pitch;
        let a_tip_l = c - half_tooth_tip;
        let a_tip_r = c + half_tooth_tip;
        let a_pitch_r = c + half_tooth_pitch;
        let a_root_r = c + half_tooth_root;

        pts.push([rf * a_root_l.cos(), rf * a_root_l.sin(), 0.0]);
        pts.push([rp * a_pitch_l.cos(), rp * a_pitch_l.sin(), 0.0]);
        pts.push([ra * a_tip_l.cos(), ra * a_tip_l.sin(), 0.0]);
        pts.push([ra * a_tip_r.cos(), ra * a_tip_r.sin(), 0.0]);
        pts.push([rp * a_pitch_r.cos(), rp * a_pitch_r.sin(), 0.0]);
        pts.push([rf * a_root_r.cos(), rf * a_root_r.sin(), 0.0]);
    }
    pts
}

/// Chord tolerance in mm matching SolidCraft's documented tessellation policy:
/// 2e-4 (standard), 5e-5 (fine), 1e-5 (finest) of body size, never under 1 um (0.001 mm).
pub fn tessellation_chord_mm(body_size_mm: f64, quality: MeshQuality) -> f64 {
    let factor = match quality {
        MeshQuality::Standard => 2e-4,
        MeshQuality::Fine => 5e-5,
        MeshQuality::Finest => 1e-5,
    };
    (body_size_mm.abs() * factor).max(0.001)
}

/// Mass in grams from volume in mm^3 and material density in g/cm^3 (1 cm^3 = 1000 mm^3).
pub fn mass_grams(volume_mm3: f64, density_g_cm3: f64) -> f64 {
    (volume_mm3 / 1000.0) * density_g_cm3
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn iso_clearances_match_standard_tables() {
        assert_eq!(iso_clearance_hole_mm("M3", FitClass::Normal), Some(3.4));
        assert_eq!(iso_clearance_hole_mm("m4", FitClass::Normal), Some(4.5));
        assert_eq!(iso_clearance_hole_mm("M6", FitClass::Normal), Some(6.6));
        assert_eq!(iso_tap_drill_mm("M3"), Some(2.5));
    }

    #[test]
    fn bolt_circle_is_exact_and_symmetric() {
        let pts = bolt_circle_positions([0.0, 0.0, 5.0], 40.0, 4, 0.0);
        assert_eq!(pts.len(), 4);
        assert!((pts[0][0] - 20.0).abs() < 1e-9);
        assert!(pts[0][1].abs() < 1e-9);
        assert!((pts[1][1] - 20.0).abs() < 1e-9);
        assert!((pts[2][0] + 20.0).abs() < 1e-9);
        assert!((pts[3][1] + 20.0).abs() < 1e-9);
    }

    #[test]
    fn spur_gear_equations_and_polygon_work() {
        assert!((gear_pitch_diameter(2.0, 20) - 40.0).abs() < 1e-9);
        assert!((gear_outer_diameter(2.0, 20) - 44.0).abs() < 1e-9);
        assert!((gear_center_distance(2.0, 20, 40) - 60.0).abs() < 1e-9);
        let poly = spur_gear_polygon(2.0, 20, 20.0);
        assert_eq!(poly.len(), 120);
    }

    #[test]
    fn chord_tolerance_has_one_micron_floor() {
        assert!((tessellation_chord_mm(100.0, MeshQuality::Standard) - 0.02).abs() < 1e-9);
        assert!((tessellation_chord_mm(1.0, MeshQuality::Finest) - 0.001).abs() < 1e-9);
    }

    #[test]
    fn mass_calculation_converts_mm3_to_grams() {
        // 1000 mm^3 = 1 cm^3 of Aluminum 6061 (2.70 g/cm^3) = 2.70 g
        assert!((mass_grams(1000.0, 2.70) - 2.70).abs() < 1e-9);
    }
}
