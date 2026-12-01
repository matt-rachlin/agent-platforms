use std::collections::BTreeMap;

use serde::{Deserialize, Serialize};

#[derive(Clone, Debug, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(transparent)]
pub struct IconId(pub String);

impl IconId {
    pub fn new(value: impl Into<String>) -> Self {
        Self(value.into())
    }

    pub fn as_str(&self) -> &str {
        &self.0
    }
}

impl From<&str> for IconId {
    fn from(value: &str) -> Self {
        Self::new(value)
    }
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum IconStrokeCap {
    Square,
    #[default]
    Round,
}

#[derive(Clone, Copy, Debug, PartialEq, Serialize, Deserialize)]
#[serde(tag = "command", rename_all = "snake_case")]
pub enum IconPathCommand {
    MoveTo {
        x: f32,
        y: f32,
    },
    LineTo {
        x: f32,
        y: f32,
    },
    CubicTo {
        control_a_x: f32,
        control_a_y: f32,
        control_b_x: f32,
        control_b_y: f32,
        x: f32,
        y: f32,
    },
    Close,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct IconDescriptor {
    pub id: IconId,
    pub accessible_name: String,
    pub view_box: [f32; 4],
    pub stroke_width: f32,
    pub stroke_cap: IconStrokeCap,
    pub commands: Vec<IconPathCommand>,
}

impl IconDescriptor {
    fn line(
        id: &'static str,
        accessible_name: &'static str,
        commands: Vec<IconPathCommand>,
    ) -> Self {
        Self {
            id: IconId::from(id),
            accessible_name: accessible_name.into(),
            view_box: [0.0, 0.0, 24.0, 24.0],
            stroke_width: 2.0,
            stroke_cap: IconStrokeCap::Round,
            commands,
        }
    }
}

#[derive(Clone, Debug, Default)]
pub struct IconRegistry {
    entries: BTreeMap<IconId, IconDescriptor>,
}

impl IconRegistry {
    pub fn new() -> Self {
        Self::default()
    }

    pub fn register(&mut self, descriptor: IconDescriptor) -> Result<(), IconRegistryError> {
        if descriptor.accessible_name.trim().is_empty() {
            return Err(IconRegistryError::MissingAccessibleName(descriptor.id));
        }
        if self.entries.contains_key(&descriptor.id) {
            return Err(IconRegistryError::Duplicate(descriptor.id));
        }
        self.entries.insert(descriptor.id.clone(), descriptor);
        Ok(())
    }

    pub fn get(&self, id: &str) -> Option<&IconDescriptor> {
        self.entries.get(&IconId::from(id))
    }

    pub fn iter(&self) -> impl Iterator<Item = &IconDescriptor> {
        self.entries.values()
    }

    pub fn instrument_panel() -> Self {
        use IconPathCommand::{Close, LineTo, MoveTo};

        let mut registry = Self::new();
        let icons = [
            IconDescriptor::line(
                ids::ADD,
                "Add",
                vec![
                    MoveTo { x: 12.0, y: 5.0 },
                    LineTo { x: 12.0, y: 19.0 },
                    MoveTo { x: 5.0, y: 12.0 },
                    LineTo { x: 19.0, y: 12.0 },
                ],
            ),
            IconDescriptor::line(
                ids::SEND,
                "Send",
                vec![
                    MoveTo { x: 3.0, y: 11.0 },
                    LineTo { x: 21.0, y: 3.0 },
                    LineTo { x: 13.0, y: 21.0 },
                    LineTo { x: 10.0, y: 14.0 },
                    LineTo { x: 3.0, y: 11.0 },
                    Close,
                    MoveTo { x: 10.0, y: 14.0 },
                    LineTo { x: 21.0, y: 3.0 },
                ],
            ),
            IconDescriptor::line(
                ids::ATTACH,
                "Attach",
                vec![
                    MoveTo { x: 8.0, y: 12.0 },
                    LineTo { x: 14.5, y: 5.5 },
                    LineTo { x: 18.5, y: 9.5 },
                    LineTo { x: 9.0, y: 19.0 },
                    LineTo { x: 4.5, y: 14.5 },
                    LineTo { x: 14.0, y: 5.0 },
                ],
            ),
            IconDescriptor::line(
                ids::AGENT,
                "Agent",
                vec![
                    MoveTo { x: 12.0, y: 4.0 },
                    LineTo { x: 12.0, y: 8.0 },
                    MoveTo { x: 7.0, y: 10.0 },
                    LineTo { x: 17.0, y: 10.0 },
                    LineTo { x: 19.0, y: 13.0 },
                    LineTo { x: 17.0, y: 19.0 },
                    LineTo { x: 7.0, y: 19.0 },
                    LineTo { x: 5.0, y: 13.0 },
                    LineTo { x: 7.0, y: 10.0 },
                    Close,
                    MoveTo { x: 9.0, y: 14.0 },
                    LineTo { x: 9.5, y: 14.0 },
                    MoveTo { x: 14.5, y: 14.0 },
                    LineTo { x: 15.0, y: 14.0 },
                ],
            ),
            IconDescriptor::line(
                ids::COMMAND,
                "Command",
                vec![
                    MoveTo { x: 5.0, y: 7.0 },
                    LineTo { x: 10.0, y: 12.0 },
                    LineTo { x: 5.0, y: 17.0 },
                    MoveTo { x: 12.0, y: 17.0 },
                    LineTo { x: 19.0, y: 17.0 },
                ],
            ),
            IconDescriptor::line(
                ids::CHEVRON_DOWN,
                "Expand",
                vec![
                    MoveTo { x: 6.0, y: 9.0 },
                    LineTo { x: 12.0, y: 15.0 },
                    LineTo { x: 18.0, y: 9.0 },
                ],
            ),
            IconDescriptor::line(
                ids::CHECK,
                "Completed",
                vec![
                    MoveTo { x: 5.0, y: 12.0 },
                    LineTo { x: 10.0, y: 17.0 },
                    LineTo { x: 19.0, y: 7.0 },
                ],
            ),
            IconDescriptor::line(
                ids::CLOSE,
                "Close",
                vec![
                    MoveTo { x: 6.0, y: 6.0 },
                    LineTo { x: 18.0, y: 18.0 },
                    MoveTo { x: 18.0, y: 6.0 },
                    LineTo { x: 6.0, y: 18.0 },
                ],
            ),
            IconDescriptor::line(
                ids::FOLDER,
                "Folder",
                vec![
                    MoveTo { x: 3.0, y: 7.0 },
                    LineTo { x: 10.0, y: 7.0 },
                    LineTo { x: 12.0, y: 9.0 },
                    LineTo { x: 21.0, y: 9.0 },
                    LineTo { x: 21.0, y: 19.0 },
                    LineTo { x: 3.0, y: 19.0 },
                    LineTo { x: 3.0, y: 7.0 },
                    Close,
                ],
            ),
            IconDescriptor::line(
                ids::FILE,
                "File",
                vec![
                    MoveTo { x: 6.0, y: 3.0 },
                    LineTo { x: 15.0, y: 3.0 },
                    LineTo { x: 19.0, y: 7.0 },
                    LineTo { x: 19.0, y: 21.0 },
                    LineTo { x: 6.0, y: 21.0 },
                    LineTo { x: 6.0, y: 3.0 },
                    Close,
                    MoveTo { x: 15.0, y: 3.0 },
                    LineTo { x: 15.0, y: 8.0 },
                    LineTo { x: 19.0, y: 8.0 },
                ],
            ),
            IconDescriptor::line(
                ids::TOOLS,
                "Tools",
                vec![
                    MoveTo { x: 4.0, y: 20.0 },
                    LineTo { x: 10.0, y: 14.0 },
                    MoveTo { x: 14.0, y: 10.0 },
                    LineTo { x: 20.0, y: 4.0 },
                    MoveTo { x: 8.0, y: 5.0 },
                    LineTo { x: 19.0, y: 16.0 },
                    LineTo { x: 16.0, y: 19.0 },
                    LineTo { x: 5.0, y: 8.0 },
                    LineTo { x: 8.0, y: 5.0 },
                    Close,
                ],
            ),
            IconDescriptor::line(
                ids::KNOWLEDGE,
                "Knowledge base",
                vec![
                    MoveTo { x: 4.0, y: 5.0 },
                    LineTo { x: 11.0, y: 7.0 },
                    LineTo { x: 11.0, y: 20.0 },
                    LineTo { x: 4.0, y: 18.0 },
                    LineTo { x: 4.0, y: 5.0 },
                    Close,
                    MoveTo { x: 20.0, y: 5.0 },
                    LineTo { x: 13.0, y: 7.0 },
                    LineTo { x: 13.0, y: 20.0 },
                    LineTo { x: 20.0, y: 18.0 },
                    LineTo { x: 20.0, y: 5.0 },
                    Close,
                ],
            ),
            IconDescriptor::line(
                ids::SCHEDULE,
                "Schedule",
                vec![
                    MoveTo { x: 4.0, y: 7.0 },
                    LineTo { x: 20.0, y: 7.0 },
                    LineTo { x: 20.0, y: 20.0 },
                    LineTo { x: 4.0, y: 20.0 },
                    LineTo { x: 4.0, y: 7.0 },
                    Close,
                    MoveTo { x: 8.0, y: 3.0 },
                    LineTo { x: 8.0, y: 10.0 },
                    MoveTo { x: 16.0, y: 3.0 },
                    LineTo { x: 16.0, y: 10.0 },
                ],
            ),
            IconDescriptor::line(
                ids::SETTINGS,
                "Settings",
                vec![
                    MoveTo { x: 12.0, y: 4.0 },
                    LineTo { x: 15.0, y: 5.0 },
                    LineTo { x: 17.0, y: 8.0 },
                    LineTo { x: 20.0, y: 10.0 },
                    LineTo { x: 20.0, y: 14.0 },
                    LineTo { x: 17.0, y: 16.0 },
                    LineTo { x: 15.0, y: 19.0 },
                    LineTo { x: 12.0, y: 20.0 },
                    LineTo { x: 9.0, y: 19.0 },
                    LineTo { x: 7.0, y: 16.0 },
                    LineTo { x: 4.0, y: 14.0 },
                    LineTo { x: 4.0, y: 10.0 },
                    LineTo { x: 7.0, y: 8.0 },
                    LineTo { x: 9.0, y: 5.0 },
                    LineTo { x: 12.0, y: 4.0 },
                    Close,
                    MoveTo { x: 10.0, y: 12.0 },
                    LineTo { x: 14.0, y: 12.0 },
                ],
            ),
        ];
        for descriptor in icons {
            registry
                .register(descriptor)
                .expect("built-in icon IDs are unique and labeled");
        }
        registry
    }
}

#[derive(Clone, Debug, PartialEq, Eq)]
pub enum IconRegistryError {
    Duplicate(IconId),
    MissingAccessibleName(IconId),
}

pub mod ids {
    pub const ADD: &str = "add";
    pub const SEND: &str = "send";
    pub const ATTACH: &str = "attach";
    pub const AGENT: &str = "agent";
    pub const COMMAND: &str = "command";
    pub const CHEVRON_DOWN: &str = "chevron_down";
    pub const CHECK: &str = "check";
    pub const CLOSE: &str = "close";
    pub const FOLDER: &str = "folder";
    pub const FILE: &str = "file";
    pub const TOOLS: &str = "tools";
    pub const KNOWLEDGE: &str = "knowledge";
    pub const SCHEDULE: &str = "schedule";
    pub const SETTINGS: &str = "settings";
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn built_in_registry_is_labeled_and_unique() {
        let registry = IconRegistry::instrument_panel();
        assert!(registry.iter().count() >= 12);
        assert!(registry.iter().all(|icon| !icon.accessible_name.is_empty()));
        assert_eq!(registry.get(ids::SEND).unwrap().accessible_name, "Send");
    }

    #[test]
    fn duplicate_registration_fails_closed() {
        let descriptor = IconDescriptor::line(ids::ADD, "Add", Vec::new());
        let mut registry = IconRegistry::new();
        registry.register(descriptor.clone()).unwrap();
        assert_eq!(
            registry.register(descriptor),
            Err(IconRegistryError::Duplicate(IconId::from(ids::ADD)))
        );
    }
}
