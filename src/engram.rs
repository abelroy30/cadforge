//! CAD Engram Lookup & Deduplication Engine (Phase 3).
//!
//! Reads the selective CAD database (`index.json` + `engram_seed.json`)
//! built by `scripts/cad_scanner.py`, deduplicates feature-equivalent entries
//! into canonical Engram templates (`engram_db.json`), and answers fast
//! multi-pass lookups independent of AI model weight training.

use serde::{Deserialize, Serialize};
use std::collections::{BTreeMap, HashMap, HashSet};
use std::path::Path;

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct EngramEntry {
    pub id: String,
    pub name: String,
    pub kind: String,
    pub format: String,
    pub features: Vec<String>,
    pub source_path: String,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct CanonicalTemplate {
    pub template_id: String,
    pub kind: String,
    pub signature: String,
    pub features: Vec<String>,
    pub representative_name: String,
    pub representative_id: String,
    pub member_count: usize,
    pub sample_names: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct EngramHit {
    pub id: String,
    pub name: String,
    pub kind: String,
    pub format: String,
    pub features: Vec<String>,
    pub source_path: String,
    pub score: f64,
    pub matched_terms: Vec<String>,
}

#[derive(Debug, Clone, Serialize, Deserialize)]
pub struct OptimizeReport {
    pub db_root: String,
    pub raw_parts: usize,
    pub raw_assemblies: usize,
    pub canonical_templates: usize,
    pub duplicates_collapsed: usize,
    pub engram_db_path: String,
}

#[derive(Debug, Clone, Deserialize)]
struct DbIndex {
    #[serde(default)]
    parts: Vec<EngramEntry>,
    #[serde(default)]
    assemblies: Vec<EngramEntry>,
}

pub struct EngramDb {
    pub db_root: String,
    pub entries: Vec<EngramEntry>,
    pub ngrams: HashMap<String, Vec<String>>,
}

impl EngramDb {
    pub fn load(db_root: &Path) -> Result<Self, String> {
        let index_path = db_root.join("index.json");
        if !index_path.is_file() {
            return Err(format!("CAD database index not found at {}", index_path.display()));
        }
        let raw = std::fs::read_to_string(&index_path)
            .map_err(|e| format!("failed to read {}: {e}", index_path.display()))?;
        let idx: DbIndex = serde_json::from_str(&raw)
            .map_err(|e| format!("invalid index.json: {e}"))?;

        let mut entries = idx.parts;
        entries.extend(idx.assemblies);

        let mut ngrams = HashMap::new();
        let seed_ngram = db_root.join("ngram").join("engram_seed.json");
        let seed_root = db_root.join("engram_seed.json");
        let seed_path = if seed_ngram.is_file() { seed_ngram } else { seed_root };
        if seed_path.is_file() {
            if let Ok(sraw) = std::fs::read_to_string(&seed_path) {
                if let Ok(val) = serde_json::from_str::<serde_json::Value>(&sraw) {
                    if let Some(obj) = val.get("ngrams").and_then(|v| v.as_object()) {
                        for (k, arr) in obj {
                            let ids = arr
                                .as_array()
                                .map(|a| {
                                    a.iter()
                                        .filter_map(|x| x.as_str().map(str::to_string))
                                        .collect()
                                })
                                .unwrap_or_default();
                            ngrams.insert(k.clone(), ids);
                        }
                    }
                }
            }
        }

        Ok(Self {
            db_root: db_root.to_string_lossy().to_string(),
            entries,
            ngrams,
        })
    }

    /// Search Engram entries by query keywords, feature names, and N-gram keys.
    pub fn lookup(&self, query: &str, kind_filter: Option<&str>, limit: usize) -> Vec<EngramHit> {
        let terms: Vec<String> = query
            .to_ascii_lowercase()
            .split(|c: char| !c.is_ascii_alphanumeric() && c != '_' && c != '-')
            .filter(|t| !t.is_empty())
            .map(str::to_string)
            .collect();

        let mut ngram_boost: HashMap<String, usize> = HashMap::new();
        for (k, ids) in &self.ngrams {
            let kl = k.to_ascii_lowercase();
            let hits = terms.iter().filter(|t| kl.contains(t.as_str())).count();
            if hits > 0 {
                for id in ids {
                    *ngram_boost.entry(id.clone()).or_insert(0) += hits;
                }
            }
        }

        let mut scored = Vec::new();
        for e in &self.entries {
            if let Some(kf) = kind_filter {
                if !kf.is_empty() && !e.kind.eq_ignore_ascii_case(kf) {
                    continue;
                }
            }
            let name_l = e.name.to_ascii_lowercase();
            let path_l = e.source_path.to_ascii_lowercase();
            let feats_l: Vec<String> = e.features.iter().map(|f| f.to_ascii_lowercase()).collect();

            let mut score = 0.0;
            let mut matched = Vec::new();
            for t in &terms {
                let mut hit = false;
                if name_l.contains(t.as_str()) {
                    score += 3.0;
                    hit = true;
                }
                if feats_l.iter().any(|f| f.contains(t.as_str())) {
                    score += 2.0;
                    hit = true;
                }
                if path_l.contains(t.as_str()) {
                    score += 1.0;
                    hit = true;
                }
                if hit {
                    matched.push(t.clone());
                }
            }
            if let Some(nb) = ngram_boost.get(&e.id) {
                score += (*nb as f64) * 0.5;
            }
            if terms.is_empty() || score > 0.0 {
                scored.push(EngramHit {
                    id: e.id.clone(),
                    name: e.name.clone(),
                    kind: e.kind.clone(),
                    format: e.format.clone(),
                    features: e.features.clone(),
                    source_path: e.source_path.clone(),
                    score,
                    matched_terms: matched,
                });
            }
        }

        scored.sort_by(|a, b| {
            b.score
                .partial_cmp(&a.score)
                .unwrap_or(std::cmp::Ordering::Equal)
                .then_with(|| a.name.cmp(&b.name))
        });
        scored.truncate(limit.max(1));
        scored
    }

    /// Deduplicate feature-equivalent entries into canonical templates (`engram_db.json`).
    pub fn optimize_and_save(&self) -> Result<OptimizeReport, String> {
        let mut raw_parts = 0usize;
        let mut raw_assemblies = 0usize;
        let mut groups: BTreeMap<(String, String), Vec<&EngramEntry>> = BTreeMap::new();

        for e in &self.entries {
            if e.kind == "assembly" {
                raw_assemblies += 1;
            } else {
                raw_parts += 1;
            }
            let mut uniq: Vec<String> = e
                .features
                .iter()
                .map(|f| f.to_ascii_lowercase())
                .collect::<HashSet<_>>()
                .into_iter()
                .collect();
            uniq.sort();
            let sig = if uniq.is_empty() {
                format!("{}:empty", e.format)
            } else {
                format!("{}:{}", e.format, uniq.join("|"))
            };
            groups.entry((e.kind.clone(), sig)).or_default().push(e);
        }

        let mut templates = Vec::with_capacity(groups.len());
        for (idx, ((kind, sig), members)) in groups.into_iter().enumerate() {
            let rep = members[0];
            let sample_names: Vec<String> = members
                .iter()
                .take(5)
                .map(|m| m.name.clone())
                .collect();
            templates.push(CanonicalTemplate {
                template_id: format!("tpl_{:04}", idx + 1),
                kind,
                signature: sig,
                features: rep.features.clone(),
                representative_name: rep.name.clone(),
                representative_id: rep.id.clone(),
                member_count: members.len(),
                sample_names,
            });
        }

        let total_raw = raw_parts + raw_assemblies;
        let canonical = templates.len();
        let ngram_dir = Path::new(&self.db_root).join("ngram");
        let _ = std::fs::create_dir_all(&ngram_dir);
        let out_path = ngram_dir.join("engram_db.json");
        let compat_path = Path::new(&self.db_root).join("engram_db.json");
        let doc = serde_json::json!({
            "schema_version": 1,
            "raw_entries": total_raw,
            "canonical_templates": canonical,
            "templates": templates,
        });
        let pretty = serde_json::to_string_pretty(&doc)
            .map_err(|e| format!("failed to serialize engram_db.json: {e}"))?;
        std::fs::write(&out_path, &pretty)
            .map_err(|e| format!("failed to write {}: {e}", out_path.display()))?;
        let _ = std::fs::write(&compat_path, &pretty);

        Ok(OptimizeReport {
            db_root: self.db_root.clone(),
            raw_parts,
            raw_assemblies,
            canonical_templates: canonical,
            duplicates_collapsed: total_raw.saturating_sub(canonical),
            engram_db_path: out_path.to_string_lossy().to_string(),
        })
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn lookup_and_optimize_collapse_duplicates() {
        let dir = std::env::temp_dir().join(format!("cadforge-engram-{}", uuid::Uuid::new_v4()));
        std::fs::create_dir_all(&dir).unwrap();
        let idx = serde_json::json!({
            "parts": [
                {"id":"p1","name":"bracket_a","kind":"part","format":"step","features":["extrude","planar_faces","cylindrical_faces_or_holes"],"source_path":"a.step"},
                {"id":"p2","name":"bracket_b","kind":"part","format":"step","features":["extrude","planar_faces","cylindrical_faces_or_holes"],"source_path":"b.step"}
            ],
            "assemblies": [
                {"id":"a1","name":"robot_chassis","kind":"assembly","format":"step","features":["extrude","assembly_mates"],"source_path":"r.step"}
            ]
        });
        std::fs::write(dir.join("index.json"), idx.to_string()).unwrap();

        let db = EngramDb::load(&dir).unwrap();
        let hits = db.lookup("bracket extrude", Some("part"), 5);
        assert_eq!(hits.len(), 2);
        let rep = db.optimize_and_save().unwrap();
        assert_eq!(rep.canonical_templates, 2);
        assert_eq!(rep.duplicates_collapsed, 1);
        let _ = std::fs::remove_dir_all(&dir);
    }
}
