use std::collections::BTreeMap;
use std::sync::Arc;

use desktop_components::{UiEvent, UiNode};
use desktop_state::{DesktopAction, DesktopReadModel};
use serde_json::Value;
use thiserror::Error;

#[derive(Clone, Debug, Eq, Hash, Ord, PartialEq, PartialOrd)]
pub struct WidgetId(pub String);

impl From<&str> for WidgetId {
    fn from(value: &str) -> Self {
        Self(value.to_owned())
    }
}

#[derive(Clone, Debug, Eq, Hash, Ord, PartialEq, PartialOrd)]
pub struct WidgetInstanceId(pub String);

impl From<&str> for WidgetInstanceId {
    fn from(value: &str) -> Self {
        Self(value.to_owned())
    }
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum DockRegion {
    Left,
    Center,
    Right,
    Bottom,
    Floating,
}

#[derive(Clone, Copy, Debug, PartialEq)]
pub struct LogicalSize {
    pub width: f32,
    pub height: f32,
}

#[derive(Clone, Copy, Debug, Eq, PartialEq)]
pub enum WidgetCapability {
    Selection,
    Commands,
    Search,
    Resize,
    Collapse,
}

#[derive(Clone, Debug)]
pub struct WidgetDescriptor {
    pub id: WidgetId,
    pub title: &'static str,
    pub icon: &'static str,
    pub default_region: DockRegion,
    pub min_size: LogicalSize,
    pub preferred_size: LogicalSize,
    pub singleton: bool,
    pub capabilities: &'static [WidgetCapability],
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub struct CommandDescriptor {
    pub id: String,
    pub label: String,
    pub shortcut: Option<String>,
}

pub trait WorkbenchWidget: Send {
    fn instance_id(&self) -> &WidgetInstanceId;
    fn render(&mut self, state: &DesktopReadModel) -> UiNode;
    fn handle_event(&mut self, event: &UiEvent) -> Option<DesktopAction>;
    fn save_state(&self) -> Value;
    fn commands(&self) -> Vec<CommandDescriptor>;
}

pub trait WidgetFactory: Send + Sync {
    fn descriptor(&self) -> &WidgetDescriptor;
    fn create(
        &self,
        instance: WidgetInstanceId,
        persisted: Option<Value>,
    ) -> Box<dyn WorkbenchWidget>;
}

#[derive(Default)]
pub struct WidgetRegistry {
    factories: BTreeMap<WidgetId, Arc<dyn WidgetFactory>>,
}

impl WidgetRegistry {
    pub fn register(&mut self, factory: Arc<dyn WidgetFactory>) -> Result<(), WidgetRegistryError> {
        let id = factory.descriptor().id.clone();
        if self.factories.insert(id.clone(), factory).is_some() {
            return Err(WidgetRegistryError::Duplicate(id.0));
        }
        Ok(())
    }

    pub fn get(&self, id: &WidgetId) -> Option<&Arc<dyn WidgetFactory>> {
        self.factories.get(id)
    }

    pub fn descriptors(&self) -> Vec<&WidgetDescriptor> {
        self.factories
            .values()
            .map(|factory| factory.descriptor())
            .collect()
    }
}

#[derive(Debug, Error)]
pub enum WidgetRegistryError {
    #[error("widget {0} is already registered")]
    Duplicate(String),
}
