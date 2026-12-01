use desktop_theme::{ColorToken, SpaceToken, TextStyleToken, icon_ids};

use crate::{
    BadgeTone, ButtonVariant, SelectOption, UiBorder, UiInsets, UiLength, UiNode, UiNodeKind,
    UiStyle,
};

/// Deterministic fixture used by the native gallery and screenshot harness.
pub fn component_gallery_fixture() -> UiNode {
    let mut add_button = UiNode::button("gallery.add", "Add task", "gallery.add_task");
    if let UiNodeKind::Button { icon, .. } = &mut add_button.kind {
        *icon = Some(icon_ids::ADD.into());
    }

    let mut danger_button = UiNode::button("gallery.cancel", "Cancel", "gallery.cancel");
    if let UiNodeKind::Button { variant, .. } = &mut danger_button.kind {
        *variant = ButtonVariant::Danger;
    }

    let controls = UiNode::column(vec![
        UiNode::row(vec![
            add_button,
            danger_button,
            UiNode::badge("Running", BadgeTone::Success),
            UiNode::badge("Waiting", BadgeTone::Warning),
            UiNode::badge("Blocked", BadgeTone::Danger),
            UiNode::badge("Root", BadgeTone::Root),
        ])
        .with_style(UiStyle {
            gap: SpaceToken::Sm,
            ..UiStyle::default()
        }),
        UiNode::select(
            "gallery.model",
            "Model",
            "qwen3.5:cloud",
            vec![
                SelectOption::new("qwen3.5:cloud", "qwen3.5:cloud"),
                SelectOption::new("gpt-5.6", "GPT-5.6"),
                SelectOption::new("claude-opus", "Claude Opus"),
            ],
            "gallery.select_model",
        ),
        UiNode::composer(
            "gallery.composer",
            "Message composer",
            "",
            "Ask the active agent…",
            "gallery.composer_changed",
            "gallery.send",
        ),
    ])
    .with_style(UiStyle {
        gap: SpaceToken::Md,
        padding: UiInsets::all(SpaceToken::Md),
        ..UiStyle::default()
    });

    let list = UiNode::list(
        "gallery.task_list",
        "Task list",
        vec![
            gallery_list_item("gallery.task.1", "Map workspace architecture", "Done"),
            gallery_list_item("gallery.task.2", "Implement widget registry", "Running"),
            gallery_list_item("gallery.task.3", "Review sandbox permissions", "Queued"),
        ],
    );

    UiNode::column(vec![
        UiNode::text("Desktop component gallery").with_style(UiStyle {
            foreground: Some(ColorToken::TextPrimaryLight),
            text_style: Some(TextStyleToken::Display),
            ..UiStyle::default()
        }),
        UiNode::row(vec![
            UiNode::panel(
                "gallery.controls",
                "Controls",
                Some("Buttons, badges, select, and composer".into()),
                vec![controls],
            ),
            UiNode::panel(
                "gallery.list",
                "Task list",
                Some("Deterministic populated state".into()),
                vec![list],
            ),
        ])
        .with_style(UiStyle {
            gap: SpaceToken::Md,
            width: UiLength::Fill,
            height: UiLength::Fill,
            ..UiStyle::default()
        }),
    ])
    .with_id("component_gallery")
    .with_style(UiStyle {
        background: Some(ColorToken::Frame),
        foreground: Some(ColorToken::TextPrimaryLight),
        padding: UiInsets::all(SpaceToken::Md),
        gap: SpaceToken::Md,
        width: UiLength::Fill,
        height: UiLength::Fill,
        ..UiStyle::default()
    })
}

fn gallery_list_item(id: &str, title: &str, status: &str) -> UiNode {
    UiNode::row(vec![
        UiNode::icon(icon_ids::CHECK, "Task state", 16),
        UiNode::text(title).with_style(UiStyle {
            grow: 1,
            text_style: Some(TextStyleToken::BodyStrong),
            ..UiStyle::default()
        }),
        UiNode::badge(status, BadgeTone::Neutral),
    ])
    .with_id(id)
    .with_style(UiStyle {
        background: Some(ColorToken::PanelRaised),
        border: Some(UiBorder {
            width: desktop_theme::BorderToken::Hairline,
            color: ColorToken::BorderSoft,
        }),
        padding: UiInsets::symmetric(SpaceToken::Sm, SpaceToken::Md),
        gap: SpaceToken::Sm,
        width: UiLength::Fill,
        ..UiStyle::default()
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn gallery_is_deterministic_and_contract_valid() {
        let first = component_gallery_fixture();
        let second = component_gallery_fixture();
        assert_eq!(first, second);
        assert_eq!(first.validate(), Ok(()));
    }
}
