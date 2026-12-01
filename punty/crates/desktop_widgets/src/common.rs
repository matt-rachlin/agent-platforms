use std::marker::PhantomData;

use desktop_components::{UiEvent, UiNode};
use desktop_shell::{
    CommandDescriptor, WidgetDescriptor, WidgetFactory, WidgetInstanceId, WorkbenchWidget,
};
use desktop_state::{DesktopAction, DesktopReadModel};
use serde_json::Value;

pub(crate) trait WidgetBehavior: Default + Send + 'static {
    fn restore(_persisted: Option<Value>) -> Self {
        Self::default()
    }

    fn render(&mut self, instance: &WidgetInstanceId, state: &DesktopReadModel) -> UiNode;

    fn handle_event(
        &mut self,
        instance: &WidgetInstanceId,
        event: &UiEvent,
    ) -> Option<DesktopAction>;

    fn save_state(&self) -> Value {
        Value::Null
    }

    fn commands(&self) -> Vec<CommandDescriptor> {
        Vec::new()
    }
}

pub(crate) struct TypedWidgetFactory<B> {
    descriptor: WidgetDescriptor,
    marker: PhantomData<fn() -> B>,
}

impl<B> TypedWidgetFactory<B> {
    pub(crate) fn new(descriptor: WidgetDescriptor) -> Self {
        Self {
            descriptor,
            marker: PhantomData,
        }
    }
}

impl<B: WidgetBehavior> WidgetFactory for TypedWidgetFactory<B> {
    fn descriptor(&self) -> &WidgetDescriptor {
        &self.descriptor
    }

    fn create(
        &self,
        instance: WidgetInstanceId,
        persisted: Option<Value>,
    ) -> Box<dyn WorkbenchWidget> {
        Box::new(TypedWidget::<B> {
            instance,
            behavior: B::restore(persisted),
        })
    }
}

struct TypedWidget<B> {
    instance: WidgetInstanceId,
    behavior: B,
}

impl<B: WidgetBehavior> WorkbenchWidget for TypedWidget<B> {
    fn instance_id(&self) -> &WidgetInstanceId {
        &self.instance
    }

    fn render(&mut self, state: &DesktopReadModel) -> UiNode {
        self.behavior.render(&self.instance, state)
    }

    fn handle_event(&mut self, event: &UiEvent) -> Option<DesktopAction> {
        self.behavior.handle_event(&self.instance, event)
    }

    fn save_state(&self) -> Value {
        self.behavior.save_state()
    }

    fn commands(&self) -> Vec<CommandDescriptor> {
        self.behavior.commands()
    }
}

pub(crate) fn event_parts<'a>(
    instance: &WidgetInstanceId,
    event: &'a UiEvent,
) -> Option<(&'a str, Option<&'a str>)> {
    let (action, value) = match event {
        UiEvent::Activated { action, .. } => (action, None),
        UiEvent::ValueChanged { action, value, .. }
        | UiEvent::Submitted { action, value, .. }
        | UiEvent::SelectionChanged { action, value, .. } => (action, Some(value.as_str())),
        UiEvent::FocusChanged { .. } => return None,
    };
    let suffix = format!("::{}", instance.0);
    let local = action.as_str().strip_suffix(&suffix)?;
    Some((local, value))
}

pub(crate) fn state_tone(state: &str) -> desktop_components::BadgeTone {
    use desktop_components::BadgeTone;
    match state {
        "completed" | "approved" | "healthy" | "connected" => BadgeTone::Success,
        "running" | "streaming" | "thinking" | "thinking / working" | "planning" => BadgeTone::Info,
        "queued" | "waiting" | "pending" | "interrupted" => BadgeTone::Warning,
        "blocked" | "failed" | "denied" | "expired" | "cancelled" => BadgeTone::Danger,
        "root" => BadgeTone::Root,
        _ => BadgeTone::Neutral,
    }
}

pub(crate) fn empty_or_list(id: &str, label: &str, empty: &str, items: Vec<UiNode>) -> UiNode {
    if items.is_empty() {
        UiNode::text(empty).with_id(format!("{id}.empty"))
    } else {
        UiNode::list(id, label, items)
    }
}
