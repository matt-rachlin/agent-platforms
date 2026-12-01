//! Deliberately tiny GPUI-facing boundary for the technical spike.
//!
//! No application/domain types should depend on GPUI. A production adapter
//! will live in its own internal crate and expose framework-neutral contracts.

use gpui::{
    App, Bounds, Context, IntoElement, Render, Window, WindowBounds, WindowOptions, div,
    prelude::*, px, rgb, size,
};
use gpui_platform::application;

pub(crate) struct WindowSpec {
    pub(crate) title: &'static str,
    pub(crate) subtitle: &'static str,
}

struct SpikeView {
    title: &'static str,
    subtitle: &'static str,
}

impl Render for SpikeView {
    fn render(&mut self, _window: &mut Window, _cx: &mut Context<Self>) -> impl IntoElement {
        div()
            .flex()
            .flex_col()
            .size_full()
            .justify_center()
            .items_center()
            .gap_3()
            .bg(rgb(0x171515))
            .text_color(rgb(0xf4ece8))
            .child(div().text_2xl().child(self.title))
            .child(
                div()
                    .text_sm()
                    .text_color(rgb(0xc89582))
                    .child(self.subtitle),
            )
            .child(
                div()
                    .mt_4()
                    .px_4()
                    .py_2()
                    .rounded_lg()
                    .border_1()
                    .border_color(rgb(0xb84a3a))
                    .bg(rgb(0x2a1c1a))
                    .child("Native Wayland window · Fedora 44 · GPUI spike passed"),
            )
    }
}

pub(crate) fn run(spec: WindowSpec) {
    application().run(move |cx: &mut App| {
        let bounds = Bounds::centered(None, size(px(780.0), px(460.0)), cx);
        cx.open_window(
            WindowOptions {
                window_bounds: Some(WindowBounds::Windowed(bounds)),
                app_id: Some("dev.punty.DesktopSpike".to_owned()),
                ..Default::default()
            },
            |window, cx| {
                window.set_window_title(spec.title);
                cx.new(|_| SpikeView {
                    title: spec.title,
                    subtitle: spec.subtitle,
                })
            },
        )
        .expect("GPUI failed to open the Fedora/Wayland spike window");
        cx.activate(true);
    });
}
