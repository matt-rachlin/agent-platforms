use std::collections::BTreeMap;
use std::sync::Arc;

use desktop_components::{ButtonVariant, ScrollAxis, UiActionId, UiEvent, UiNode, UiNodeKind};
use desktop_shell::{
    CommandDescriptor, ConfigPage, ConfigPageDescriptor, DockRegion, LogicalSize, WidgetCapability,
    WidgetDescriptor, WidgetFactory, WidgetId, WidgetInstanceId, WorkbenchWidget,
};
use desktop_state::{ConfigPageId, DesktopAction, DesktopReadModel};
use serde_json::Value;

use crate::config_pages;

pub(crate) fn factory() -> Arc<dyn WidgetFactory> {
    Arc::new(ConfigNotebookFactory {
        descriptor: WidgetDescriptor {
            id: WidgetId::from("config-notebook"),
            title: "Workbench configuration",
            icon: desktop_theme::icon_ids::SETTINGS,
            default_region: DockRegion::Right,
            min_size: LogicalSize {
                width: 320.0,
                height: 280.0,
            },
            preferred_size: LogicalSize {
                width: 430.0,
                height: 560.0,
            },
            singleton: true,
            capabilities: &[
                WidgetCapability::Selection,
                WidgetCapability::Commands,
                WidgetCapability::Resize,
            ],
        },
    })
}

struct ConfigNotebookFactory {
    descriptor: WidgetDescriptor,
}

impl WidgetFactory for ConfigNotebookFactory {
    fn descriptor(&self) -> &WidgetDescriptor {
        &self.descriptor
    }

    fn create(
        &self,
        instance: WidgetInstanceId,
        _persisted: Option<Value>,
    ) -> Box<dyn WorkbenchWidget> {
        let mut descriptors = Vec::new();
        let mut pages = BTreeMap::new();
        for factory in config_pages::factories() {
            let descriptor = ConfigPageDescriptor {
                id: factory.id(),
                label: factory.label(),
                icon: factory.icon(),
                order: factory.order(),
            };
            pages.insert(descriptor.id.clone(), factory.create());
            descriptors.push(descriptor);
        }
        descriptors.sort_by_key(|descriptor| descriptor.order);
        Box::new(ConfigNotebook {
            instance,
            descriptors,
            pages,
            active: ConfigPageId::from("tools"),
        })
    }
}

struct ConfigNotebook {
    instance: WidgetInstanceId,
    descriptors: Vec<ConfigPageDescriptor>,
    pages: BTreeMap<ConfigPageId, Box<dyn ConfigPage>>,
    active: ConfigPageId,
}

impl WorkbenchWidget for ConfigNotebook {
    fn instance_id(&self) -> &WidgetInstanceId {
        &self.instance
    }

    fn render(&mut self, state: &DesktopReadModel) -> UiNode {
        if self.pages.contains_key(&state.active_config_page) {
            self.active = state.active_config_page.clone();
        }
        let tabs = self
            .descriptors
            .iter()
            .map(|descriptor| {
                let active = descriptor.id == self.active;
                let mut button = UiNode::button(
                    format!("config.tab.{}", descriptor.id),
                    descriptor.label,
                    format!("config.page:{}", descriptor.id),
                );
                if let UiNodeKind::Button { variant, icon, .. } = &mut button.kind {
                    *variant = if active {
                        ButtonVariant::Primary
                    } else {
                        ButtonVariant::Secondary
                    };
                    *icon = Some(descriptor.icon.to_owned());
                }
                button.semantics.selected = Some(active);
                button
            })
            .collect();
        let body = self
            .pages
            .get_mut(&self.active)
            .map(|page| page.render(state))
            .unwrap_or_else(|| UiNode::text("Configuration page unavailable"));
        UiNode::panel(
            "widget.config",
            "Workbench configuration",
            Some("Compile-time page plugins · backend-authoritative effects".to_owned()),
            vec![
                UiNode::row(tabs),
                UiNode::scroll(ScrollAxis::Vertical, body),
            ],
        )
    }

    fn handle_event(&mut self, event: &UiEvent) -> Option<DesktopAction> {
        let local = local_event(&self.instance, event)?;
        let action = action(&local)?;
        if let Some(page_id) = action.strip_prefix("config.page:") {
            let page_id = ConfigPageId::new(page_id);
            if self.pages.contains_key(&page_id) {
                self.active = page_id.clone();
                return Some(DesktopAction::SwitchConfigPage { page_id });
            }
            return None;
        }
        self.pages
            .get_mut(&self.active)
            .and_then(|page| page.handle_event(&local))
    }

    fn save_state(&self) -> Value {
        serde_json::json!({ "active_page": self.active.as_str() })
    }

    fn commands(&self) -> Vec<CommandDescriptor> {
        self.descriptors
            .iter()
            .map(|descriptor| CommandDescriptor {
                id: format!("config.open.{}", descriptor.id),
                label: format!("Open {} configuration", descriptor.label),
                shortcut: None,
            })
            .collect()
    }
}

fn local_event(instance: &WidgetInstanceId, event: &UiEvent) -> Option<UiEvent> {
    let suffix = format!("::{}", instance.0);
    match event {
        UiEvent::Activated { source, action } => Some(UiEvent::Activated {
            source: source.clone(),
            action: strip_action(action, &suffix)?,
        }),
        UiEvent::ValueChanged {
            source,
            action,
            value,
        } => Some(UiEvent::ValueChanged {
            source: source.clone(),
            action: strip_action(action, &suffix)?,
            value: value.clone(),
        }),
        UiEvent::Submitted {
            source,
            action,
            value,
        } => Some(UiEvent::Submitted {
            source: source.clone(),
            action: strip_action(action, &suffix)?,
            value: value.clone(),
        }),
        UiEvent::SelectionChanged {
            source,
            action,
            value,
        } => Some(UiEvent::SelectionChanged {
            source: source.clone(),
            action: strip_action(action, &suffix)?,
            value: value.clone(),
        }),
        UiEvent::FocusChanged { source, focused } => Some(UiEvent::FocusChanged {
            source: source.clone(),
            focused: *focused,
        }),
    }
}

fn strip_action(action: &UiActionId, suffix: &str) -> Option<UiActionId> {
    action.as_str().strip_suffix(suffix).map(UiActionId::new)
}

fn action(event: &UiEvent) -> Option<&str> {
    match event {
        UiEvent::Activated { action, .. }
        | UiEvent::ValueChanged { action, .. }
        | UiEvent::Submitted { action, .. }
        | UiEvent::SelectionChanged { action, .. } => Some(action.as_str()),
        UiEvent::FocusChanged { .. } => None,
    }
}

#[cfg(test)]
mod tests {
    use desktop_components::{UiId, UiNodeKind};

    use super::*;

    #[test]
    fn notebook_discovers_pages_without_matching_ids() {
        let factory = factory();
        let mut notebook = factory.create(WidgetInstanceId::from("config-test"), None);
        let tree = notebook.render(&DesktopReadModel::default());
        let UiNodeKind::Panel { children, .. } = tree.kind else {
            panic!("notebook must render a panel");
        };
        assert_eq!(children.len(), 2);
        assert_eq!(notebook.commands().len(), config_pages::factories().len());
    }

    #[test]
    fn page_switch_emits_typed_action() {
        let factory = factory();
        let mut notebook = factory.create(WidgetInstanceId::from("config-test"), None);
        let action = notebook.handle_event(&UiEvent::Activated {
            source: UiId::from("tab"),
            action: UiActionId::from("config.page:cron::config-test"),
        });
        assert_eq!(
            action,
            Some(DesktopAction::SwitchConfigPage {
                page_id: ConfigPageId::from("cron"),
            })
        );
    }
}
