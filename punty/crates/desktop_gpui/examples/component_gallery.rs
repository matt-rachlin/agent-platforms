use std::sync::Arc;

use desktop_components::{NoopUiEventSink, component_gallery_fixture};
use desktop_gpui::{DesktopWindowAdapter, WindowSpec};

fn main() {
    DesktopWindowAdapter::default()
        .run(
            WindowSpec::new("Punty · Component Gallery", "dev.punty.ComponentGallery"),
            component_gallery_fixture(),
            Arc::new(NoopUiEventSink),
        )
        .expect("component gallery failed");
}
