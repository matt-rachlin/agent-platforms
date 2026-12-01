use serde::{Deserialize, Serialize};

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum FontFace {
    Display,
    Body,
    Mono,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum FontWeight {
    Regular,
    Medium,
    Semibold,
    Bold,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum TextStyleToken {
    Display,
    PanelHeading,
    ControlLabel,
    #[default]
    Body,
    BodyStrong,
    Metadata,
    Code,
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct FontStack {
    pub families: Vec<String>,
}

impl FontStack {
    pub fn new(families: impl IntoIterator<Item = impl Into<String>>) -> Self {
        Self {
            families: families.into_iter().map(Into::into).collect(),
        }
    }
}

#[derive(Clone, Copy, Debug, PartialEq, Serialize, Deserialize)]
pub struct TextStyle {
    pub face: FontFace,
    pub size_px: f32,
    pub line_height_px: f32,
    pub weight: FontWeight,
    pub letter_spacing_em: f32,
    pub uppercase: bool,
}

#[derive(Clone, Debug, PartialEq, Serialize, Deserialize)]
pub struct TypographyTokens {
    pub display: FontStack,
    pub body: FontStack,
    pub mono: FontStack,
    pub display_style: TextStyle,
    pub panel_heading: TextStyle,
    pub control_label: TextStyle,
    pub body_style: TextStyle,
    pub body_strong: TextStyle,
    pub metadata: TextStyle,
    pub code: TextStyle,
}

impl TypographyTokens {
    pub fn red_pencil() -> Self {
        Self {
            display: FontStack::new(["Urbanist", "Noto Sans", "system-ui", "sans-serif"]),
            body: FontStack::new(["Rubik", "Noto Sans", "system-ui", "sans-serif"]),
            mono: FontStack::new(["DM Mono", "Noto Sans Mono", "DejaVu Sans Mono", "monospace"]),
            display_style: TextStyle {
                face: FontFace::Display,
                size_px: 20.0,
                line_height_px: 24.0,
                weight: FontWeight::Bold,
                letter_spacing_em: 0.02,
                uppercase: false,
            },
            panel_heading: TextStyle {
                face: FontFace::Display,
                size_px: 13.0,
                line_height_px: 17.0,
                weight: FontWeight::Bold,
                letter_spacing_em: 0.045,
                uppercase: true,
            },
            control_label: TextStyle {
                face: FontFace::Mono,
                size_px: 9.0,
                line_height_px: 12.0,
                weight: FontWeight::Bold,
                letter_spacing_em: 0.04,
                uppercase: true,
            },
            body_style: TextStyle {
                face: FontFace::Body,
                size_px: 12.5,
                line_height_px: 19.0,
                weight: FontWeight::Regular,
                letter_spacing_em: 0.0,
                uppercase: false,
            },
            body_strong: TextStyle {
                face: FontFace::Body,
                size_px: 12.5,
                line_height_px: 19.0,
                weight: FontWeight::Semibold,
                letter_spacing_em: 0.0,
                uppercase: false,
            },
            metadata: TextStyle {
                face: FontFace::Mono,
                size_px: 9.0,
                line_height_px: 13.0,
                weight: FontWeight::Medium,
                letter_spacing_em: 0.01,
                uppercase: false,
            },
            code: TextStyle {
                face: FontFace::Mono,
                size_px: 10.0,
                line_height_px: 15.0,
                weight: FontWeight::Medium,
                letter_spacing_em: 0.0,
                uppercase: false,
            },
        }
    }

    pub fn instrument_panel() -> Self {
        Self {
            display: FontStack::new(["Barlow Condensed", "Arial Narrow", "sans-serif"]),
            body: FontStack::new(["Inter", "Noto Sans", "sans-serif"]),
            mono: FontStack::new(["Azeret Mono", "Noto Sans Mono", "monospace"]),
            display_style: TextStyle {
                face: FontFace::Display,
                size_px: 21.0,
                line_height_px: 25.0,
                weight: FontWeight::Semibold,
                letter_spacing_em: 0.06,
                uppercase: true,
            },
            panel_heading: TextStyle {
                face: FontFace::Display,
                size_px: 16.0,
                line_height_px: 19.0,
                weight: FontWeight::Bold,
                letter_spacing_em: 0.045,
                uppercase: true,
            },
            control_label: TextStyle {
                face: FontFace::Mono,
                size_px: 10.0,
                line_height_px: 13.0,
                weight: FontWeight::Bold,
                letter_spacing_em: 0.02,
                uppercase: true,
            },
            body_style: TextStyle {
                face: FontFace::Body,
                size_px: 12.0,
                line_height_px: 17.0,
                weight: FontWeight::Regular,
                letter_spacing_em: 0.0,
                uppercase: false,
            },
            body_strong: TextStyle {
                face: FontFace::Body,
                size_px: 12.0,
                line_height_px: 17.0,
                weight: FontWeight::Semibold,
                letter_spacing_em: 0.0,
                uppercase: false,
            },
            metadata: TextStyle {
                face: FontFace::Mono,
                size_px: 9.0,
                line_height_px: 13.0,
                weight: FontWeight::Medium,
                letter_spacing_em: 0.01,
                uppercase: false,
            },
            code: TextStyle {
                face: FontFace::Mono,
                size_px: 11.0,
                line_height_px: 16.0,
                weight: FontWeight::Regular,
                letter_spacing_em: 0.0,
                uppercase: false,
            },
        }
    }

    pub const fn resolve(&self, token: TextStyleToken) -> TextStyle {
        match token {
            TextStyleToken::Display => self.display_style,
            TextStyleToken::PanelHeading => self.panel_heading,
            TextStyleToken::ControlLabel => self.control_label,
            TextStyleToken::Body => self.body_style,
            TextStyleToken::BodyStrong => self.body_strong,
            TextStyleToken::Metadata => self.metadata,
            TextStyleToken::Code => self.code,
        }
    }

    pub fn stack(&self, face: FontFace) -> &FontStack {
        match face {
            FontFace::Display => &self.display,
            FontFace::Body => &self.body,
            FontFace::Mono => &self.mono,
        }
    }
}

impl Default for TypographyTokens {
    fn default() -> Self {
        Self::red_pencil()
    }
}
