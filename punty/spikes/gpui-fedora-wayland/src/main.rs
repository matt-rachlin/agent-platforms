mod gpui_adapter;

fn main() {
    gpui_adapter::run(gpui_adapter::WindowSpec {
        title: "Punty · GPUI Fedora/Wayland spike",
        subtitle: "Pinned GPUI window rendered through a one-module adapter",
    });
}
