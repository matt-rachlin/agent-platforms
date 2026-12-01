use std::sync::Arc;

use desktop_shell::{ConfigPageRegistry, WidgetRegistry, WidgetRegistryError};

use crate::{
    agents, composer, config_notebook, config_pages, inference, resource, tasks, terminal,
    transcript, usage, workspace,
};

pub fn register_workbench_widgets(
    registry: &mut WidgetRegistry,
) -> Result<(), WidgetRegistryError> {
    for factory in [
        tasks::factory(),
        agents::roster_factory(),
        agents::topology_factory(),
        usage::meters_factory(),
        usage::activity_factory(),
        transcript::factory(),
        inference::factory(),
        composer::factory(),
        terminal::factory(),
        workspace::browser_factory(),
        workspace::conversations_factory(),
        resource::factory(),
        config_notebook::factory(),
    ] {
        registry.register(factory)?;
    }
    Ok(())
}

pub fn register_config_pages(
    registry: &mut ConfigPageRegistry,
) -> Result<(), desktop_shell::ConfigRegistryError> {
    for factory in config_pages::factories() {
        registry.register(Arc::from(factory))?;
    }
    Ok(())
}
