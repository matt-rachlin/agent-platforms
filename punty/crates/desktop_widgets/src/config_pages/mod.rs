mod agents;
mod artifacts;
mod conf;
mod cron;
mod knowledge;
mod models;
mod observability;
mod tools;

use desktop_shell::ConfigPageFactory;

/// Compile-time plugin registration. The notebook itself never matches page IDs.
pub(crate) fn factories() -> Vec<Box<dyn ConfigPageFactory>> {
    vec![
        Box::new(tools::ToolsPageFactory),
        Box::new(knowledge::KnowledgePageFactory),
        Box::new(models::ModelsPageFactory),
        Box::new(agents::AgentsPageFactory),
        Box::new(artifacts::ArtifactsPageFactory),
        Box::new(cron::CronPageFactory),
        Box::new(observability::ObservabilityPageFactory),
        Box::new(conf::ConfPageFactory),
    ]
}

#[cfg(test)]
mod tests {
    use desktop_state::DesktopReadModel;

    use super::*;

    #[test]
    fn every_registered_page_renders_a_valid_empty_state() {
        for factory in factories() {
            let label = factory.label();
            factory
                .create()
                .render(&DesktopReadModel::default())
                .validate()
                .unwrap_or_else(|error| panic!("{label} page is invalid: {error:?}"));
        }
    }
}
