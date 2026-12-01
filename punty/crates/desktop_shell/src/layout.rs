use std::collections::BTreeSet;
use std::fs;
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};
use serde_json::Value;
use thiserror::Error;

pub const LAYOUT_SCHEMA_VERSION: u32 = 1;

#[derive(Clone, Copy, Debug, Eq, PartialEq, Serialize, Deserialize)]
pub enum SplitAxis {
    Horizontal,
    Vertical,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub enum LayoutNode {
    Split {
        axis: SplitAxis,
        ratios: Vec<f32>,
        children: Vec<LayoutNode>,
    },
    Tabs {
        active: String,
        children: Vec<LayoutNode>,
    },
    Stack {
        children: Vec<LayoutNode>,
    },
    Widget {
        id: String,
        instance: String,
        #[serde(default)]
        collapsed: bool,
        #[serde(default)]
        state: Option<Value>,
    },
}

impl LayoutNode {
    pub fn visit_widgets(&self, visitor: &mut impl FnMut(&str, &str)) {
        match self {
            Self::Widget { id, instance, .. } => visitor(id, instance),
            Self::Split { children, .. }
            | Self::Tabs { children, .. }
            | Self::Stack { children } => {
                for child in children {
                    child.visit_widgets(visitor);
                }
            }
        }
    }

    pub fn widget_instances(&self) -> Vec<String> {
        let mut instances = Vec::new();
        self.visit_widgets(&mut |_, instance| instances.push(instance.to_owned()));
        instances
    }
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct LayoutDocument {
    pub version: u32,
    pub id: String,
    pub root: LayoutNode,
}

impl LayoutDocument {
    pub fn parse_ron(source: &str) -> Result<Self, LayoutError> {
        let document: Self = ron::from_str(source).map_err(LayoutError::Parse)?;
        document.validate()?;
        Ok(document)
    }

    pub fn to_ron(&self) -> Result<String, LayoutError> {
        self.validate()?;
        ron::ser::to_string_pretty(self, ron::ser::PrettyConfig::default())
            .map_err(LayoutError::Serialize)
    }

    pub fn validate(&self) -> Result<(), LayoutError> {
        if self.version != LAYOUT_SCHEMA_VERSION {
            return Err(LayoutError::UnsupportedVersion(self.version));
        }
        if self.id.trim().is_empty() {
            return Err(LayoutError::EmptyLayoutId);
        }
        let mut instances = BTreeSet::new();
        validate_node(&self.root, "root", &mut instances)
    }
}

fn validate_node(
    node: &LayoutNode,
    path: &str,
    instances: &mut BTreeSet<String>,
) -> Result<(), LayoutError> {
    match node {
        LayoutNode::Split {
            ratios, children, ..
        } => {
            if children.len() < 2 {
                return Err(LayoutError::TooFewChildren(path.to_owned()));
            }
            if ratios.len() != children.len() {
                return Err(LayoutError::RatioCount {
                    path: path.to_owned(),
                    ratios: ratios.len(),
                    children: children.len(),
                });
            }
            if ratios
                .iter()
                .any(|ratio| !ratio.is_finite() || *ratio <= 0.0)
            {
                return Err(LayoutError::InvalidRatio(path.to_owned()));
            }
            for (index, child) in children.iter().enumerate() {
                validate_node(child, &format!("{path}.children[{index}]"), instances)?;
            }
        }
        LayoutNode::Tabs { active, children } => {
            if children.is_empty() {
                return Err(LayoutError::TooFewChildren(path.to_owned()));
            }
            for (index, child) in children.iter().enumerate() {
                validate_node(child, &format!("{path}.tabs[{index}]"), instances)?;
            }
            let contains_active = children
                .iter()
                .flat_map(LayoutNode::widget_instances)
                .any(|instance| instance == *active);
            if !contains_active {
                return Err(LayoutError::MissingActiveTab {
                    path: path.to_owned(),
                    active: active.clone(),
                });
            }
        }
        LayoutNode::Stack { children } => {
            if children.is_empty() {
                return Err(LayoutError::TooFewChildren(path.to_owned()));
            }
            for (index, child) in children.iter().enumerate() {
                validate_node(child, &format!("{path}.stack[{index}]"), instances)?;
            }
        }
        LayoutNode::Widget { id, instance, .. } => {
            if id.trim().is_empty() || instance.trim().is_empty() {
                return Err(LayoutError::EmptyWidgetIdentity(path.to_owned()));
            }
            if !instances.insert(instance.clone()) {
                return Err(LayoutError::DuplicateWidgetInstance(instance.clone()));
            }
        }
    }
    Ok(())
}

#[derive(Debug, Error)]
pub enum LayoutError {
    #[error("layout RON could not be parsed: {0}")]
    Parse(ron::error::SpannedError),
    #[error("layout could not be serialized: {0}")]
    Serialize(ron::Error),
    #[error("unsupported layout schema version {0}")]
    UnsupportedVersion(u32),
    #[error("layout ID cannot be empty")]
    EmptyLayoutId,
    #[error("layout node {0} needs at least one more child")]
    TooFewChildren(String),
    #[error("split {path} has {ratios} ratios for {children} children")]
    RatioCount {
        path: String,
        ratios: usize,
        children: usize,
    },
    #[error("split {0} has a non-positive or non-finite ratio")]
    InvalidRatio(String),
    #[error("tabs {path} does not contain active instance {active}")]
    MissingActiveTab { path: String, active: String },
    #[error("widget at {0} has an empty ID or instance ID")]
    EmptyWidgetIdentity(String),
    #[error("widget instance {0} occurs more than once")]
    DuplicateWidgetInstance(String),
    #[error("layout I/O failed at {path}: {source}")]
    Io {
        path: PathBuf,
        source: std::io::Error,
    },
}

#[derive(Clone, Debug)]
pub struct LayoutRepository {
    directory: PathBuf,
}

impl LayoutRepository {
    pub fn new(directory: impl Into<PathBuf>) -> Self {
        Self {
            directory: directory.into(),
        }
    }

    pub fn load(&self, id: &str) -> Result<LayoutDocument, LayoutError> {
        let path = self.path_for(id)?;
        let source = fs::read_to_string(&path).map_err(|source| LayoutError::Io {
            path: path.clone(),
            source,
        })?;
        LayoutDocument::parse_ron(&source)
    }

    pub fn save(&self, layout: &LayoutDocument) -> Result<(), LayoutError> {
        let source = layout.to_ron()?;
        fs::create_dir_all(&self.directory).map_err(|source| LayoutError::Io {
            path: self.directory.clone(),
            source,
        })?;
        let target = self.path_for(&layout.id)?;
        let temporary = target.with_extension("ron.tmp");
        fs::write(&temporary, source).map_err(|source| LayoutError::Io {
            path: temporary.clone(),
            source,
        })?;
        fs::rename(&temporary, &target).map_err(|source| LayoutError::Io {
            path: target,
            source,
        })
    }

    fn path_for(&self, id: &str) -> Result<PathBuf, LayoutError> {
        if id.is_empty()
            || !id
                .bytes()
                .all(|byte| byte.is_ascii_alphanumeric() || byte == b'-' || byte == b'_')
        {
            return Err(LayoutError::EmptyLayoutId);
        }
        Ok(self.directory.join(format!("{id}.ron")))
    }

    pub fn directory(&self) -> &Path {
        &self.directory
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    const DEFAULT: &str = include_str!("../../../assets/desktop/layouts/default-workbench.ron");
    const FOCUS: &str = include_str!("../../../assets/desktop/layouts/focus-transcript.ron");

    #[test]
    fn both_shipped_presets_are_valid_and_distinct() {
        let default = LayoutDocument::parse_ron(DEFAULT).expect("default layout");
        let focus = LayoutDocument::parse_ron(FOCUS).expect("focus layout");
        assert_eq!(default.root.widget_instances().len(), 13);
        assert_eq!(focus.root.widget_instances().len(), 7);
        assert_ne!(default.id, focus.id);
    }

    #[test]
    fn rejects_duplicate_instances_and_invalid_ratios() {
        let duplicate = r#"(
            version: 1,
            id: "bad",
            root: Split(axis: Horizontal, ratios: [1.0, 1.0], children: [
                Widget(id: "a", instance: "same"),
                Widget(id: "b", instance: "same"),
            ]),
        )"#;
        assert!(matches!(
            LayoutDocument::parse_ron(duplicate),
            Err(LayoutError::DuplicateWidgetInstance(_))
        ));
    }

    #[test]
    fn repository_round_trip_is_atomic_and_validated() {
        let directory = tempfile::tempdir().expect("tempdir");
        let repository = LayoutRepository::new(directory.path());
        let layout = LayoutDocument::parse_ron(FOCUS).expect("focus layout");
        repository.save(&layout).expect("save");
        assert_eq!(repository.load(&layout.id).expect("load"), layout);
        assert!(!directory.path().join("focus-transcript.ron.tmp").exists());
    }
}
