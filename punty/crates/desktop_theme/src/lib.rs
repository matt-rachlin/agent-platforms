//! Framework-neutral design tokens and icon contracts for the desktop client.
//!
//! Product colors, fonts, density, and vector icon geometry live here. Widget
//! and component crates refer only to stable token IDs.

mod color;
mod geometry;
mod icon;
mod typography;

pub use color::{ColorToken, Palette, Rgba8};
pub use geometry::{BorderToken, ControlSize, DensityTokens, RadiusToken, SpaceToken};
pub use icon::{
    IconDescriptor, IconId, IconPathCommand, IconRegistry, IconRegistryError, IconStrokeCap,
    ids as icon_ids,
};
use serde::{Deserialize, Serialize};
pub use typography::{
    FontFace, FontStack, FontWeight, TextStyle, TextStyleToken, TypographyTokens,
};

/// Complete versioned token set consumed by framework adapters.
#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct ThemeTokens {
    pub schema_version: u16,
    pub id: String,
    pub name: String,
    pub palette: Palette,
    pub typography: TypographyTokens,
    pub density: DensityTokens,
    pub motion: MotionTokens,
}

impl ThemeTokens {
    /// Approved v1 product foundation from `frontend_mockup_v04.html`.
    pub fn red_pencil_light() -> Self {
        Self {
            schema_version: 1,
            id: "red-pencil-light".into(),
            name: "Red Pencil Light".into(),
            palette: Palette::red_pencil_light(),
            typography: TypographyTokens::red_pencil(),
            density: DensityTokens::red_pencil(),
            motion: MotionTokens::default(),
        }
    }

    /// Visual contract derived from the supplied HTML mockup and handoff.
    pub fn plum_charcoal() -> Self {
        Self {
            schema_version: 1,
            id: "plum-charcoal".into(),
            name: "Plum Charcoal Instrument Panel".into(),
            palette: Palette::plum_charcoal(),
            typography: TypographyTokens::instrument_panel(),
            density: DensityTokens::compact_instrument_panel(),
            motion: MotionTokens::default(),
        }
    }

    pub fn validate(&self) -> Result<(), ThemeValidationError> {
        if self.schema_version != 1 {
            return Err(ThemeValidationError::UnsupportedSchema(self.schema_version));
        }
        if self.id.trim().is_empty() {
            return Err(ThemeValidationError::MissingId);
        }
        for stack in [
            &self.typography.display,
            &self.typography.body,
            &self.typography.mono,
        ] {
            if stack.families.is_empty() || stack.families.iter().any(|name| name.trim().is_empty())
            {
                return Err(ThemeValidationError::InvalidFontStack);
            }
        }
        Ok(())
    }
}

impl Default for ThemeTokens {
    fn default() -> Self {
        Self::red_pencil_light()
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct MotionTokens {
    pub reduced_motion: bool,
    pub activity_pulse_ms: u16,
    pub transition_fast_ms: u16,
}

impl Default for MotionTokens {
    fn default() -> Self {
        Self {
            reduced_motion: false,
            activity_pulse_ms: 1_250,
            transition_fast_ms: 100,
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Eq)]
pub enum ThemeValidationError {
    UnsupportedSchema(u16),
    MissingId,
    InvalidFontStack,
}

impl std::fmt::Display for ThemeValidationError {
    fn fmt(&self, formatter: &mut std::fmt::Formatter<'_>) -> std::fmt::Result {
        match self {
            Self::UnsupportedSchema(version) => {
                write!(formatter, "unsupported theme schema version {version}")
            }
            Self::MissingId => formatter.write_str("theme ID cannot be empty"),
            Self::InvalidFontStack => {
                formatter.write_str("font stacks need at least one non-empty family")
            }
        }
    }
}

impl std::error::Error for ThemeValidationError {}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn reference_theme_is_valid_and_serializable() {
        let theme = ThemeTokens::red_pencil_light();
        assert_eq!(theme.validate(), Ok(()));
        assert_eq!(
            theme.palette.resolve(ColorToken::AccentRed),
            Rgba8::rgb(0xc73e28)
        );
        assert_eq!(theme.typography.display.families[0], "Urbanist");
        assert_eq!(theme.typography.body.families[0], "Rubik");
        assert_eq!(theme.typography.mono.families[0], "DM Mono");
    }

    #[test]
    fn primary_text_pairs_have_readable_contrast() {
        let theme = ThemeTokens::red_pencil_light();
        assert!(
            Rgba8::contrast_ratio(
                theme.palette.resolve(ColorToken::TextPrimaryLight),
                theme.palette.resolve(ColorToken::Panel),
            ) > 7.0
        );
        assert!(
            Rgba8::contrast_ratio(
                theme.palette.resolve(ColorToken::TextPrimaryDark),
                theme.palette.resolve(ColorToken::Paper),
            ) > 7.0
        );
    }

    #[test]
    fn red_pencil_palette_matches_the_approved_product_values() {
        let palette = Palette::red_pencil_light();
        assert_eq!(palette.app_background, Rgba8::rgb(0xfaf2e7));
        assert_eq!(palette.panel, Rgba8::rgb(0xfffaf4));
        assert_eq!(palette.surface, Rgba8::rgb(0xf6eee5));
        assert_eq!(palette.text_primary_dark, Rgba8::rgb(0x36343a));
        assert_eq!(palette.text_muted, Rgba8::rgb(0x77747c));
        assert_eq!(palette.border, Rgba8::rgb(0xcfc3b7));
        assert_eq!(palette.border_soft, Rgba8::rgb(0xe0d6cc));
        assert_eq!(palette.accent_red, Rgba8::rgb(0xc73e28));
        assert_eq!(palette.accent_violet, Rgba8::rgb(0x7f261a));
        assert_eq!(palette.accent_blue, Rgba8::rgb(0x657782));
        assert_eq!(palette.accent_green, Rgba8::rgb(0x526d63));
        assert_eq!(palette.accent_yellow, Rgba8::rgb(0x9b6e2b));
    }

    #[test]
    fn legacy_plum_theme_remains_available_for_migration() {
        let theme = ThemeTokens::plum_charcoal();
        assert_eq!(theme.validate(), Ok(()));
        assert_eq!(theme.palette.accent_yellow, Rgba8::rgb(0xf5bf39));
        assert_eq!(theme.typography.display.families[0], "Barlow Condensed");
    }
}
