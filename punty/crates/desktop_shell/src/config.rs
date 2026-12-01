//! Configuration-page plugin contracts live here so the notebook can enumerate
//! pages without a match over concrete implementations.

use std::collections::BTreeMap;
use std::sync::Arc;

use desktop_components::{UiEvent, UiNode};
use desktop_state::{ConfigPageId, DesktopAction, DesktopReadModel};
use thiserror::Error;

pub trait ConfigPage: Send {
    fn id(&self) -> &ConfigPageId;
    fn render(&mut self, state: &DesktopReadModel) -> UiNode;
    fn handle_event(&mut self, event: &UiEvent) -> Option<DesktopAction>;
}

pub trait ConfigPageFactory: Send + Sync {
    fn id(&self) -> ConfigPageId;
    fn label(&self) -> &'static str;
    fn icon(&self) -> &'static str;
    fn order(&self) -> i32;
    fn create(&self) -> Box<dyn ConfigPage>;
}

#[derive(Default)]
pub struct ConfigPageRegistry {
    factories: BTreeMap<ConfigPageId, Arc<dyn ConfigPageFactory>>,
}

impl ConfigPageRegistry {
    pub fn register(
        &mut self,
        factory: Arc<dyn ConfigPageFactory>,
    ) -> Result<(), ConfigRegistryError> {
        let id = factory.id();
        if self.factories.insert(id.clone(), factory).is_some() {
            return Err(ConfigRegistryError::Duplicate(id.0));
        }
        Ok(())
    }

    pub fn factory(&self, id: &ConfigPageId) -> Option<&Arc<dyn ConfigPageFactory>> {
        self.factories.get(id)
    }

    pub fn descriptors(&self) -> Vec<ConfigPageDescriptor> {
        let mut descriptors: Vec<_> = self
            .factories
            .values()
            .map(|factory| ConfigPageDescriptor {
                id: factory.id(),
                label: factory.label(),
                icon: factory.icon(),
                order: factory.order(),
            })
            .collect();
        descriptors.sort_by_key(|descriptor| descriptor.order);
        descriptors
    }
}

#[derive(Clone, Debug, Eq, PartialEq)]
pub struct ConfigPageDescriptor {
    pub id: ConfigPageId,
    pub label: &'static str,
    pub icon: &'static str,
    pub order: i32,
}

#[derive(Debug, Error)]
pub enum ConfigRegistryError {
    #[error("configuration page {0} is already registered")]
    Duplicate(String),
}
