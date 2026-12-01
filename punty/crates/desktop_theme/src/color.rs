use serde::{Deserialize, Serialize};

/// Stable semantic color references used outside this crate.
#[derive(Clone, Copy, Debug, PartialEq, Eq, PartialOrd, Ord, Hash, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ColorToken {
    AppBackground,
    Frame,
    FrameHighlight,
    FrameShadow,
    Panel,
    PanelRaised,
    PanelControl,
    Surface,
    SurfaceRaised,
    Paper,
    TextPrimaryLight,
    TextPrimaryDark,
    TextMuted,
    Border,
    BorderSoft,
    AccentYellow,
    AccentBlue,
    AccentRed,
    AccentGreen,
    AccentOrange,
    AccentViolet,
    AccentCyan,
    FocusRing,
    Selection,
    DisabledSurface,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Rgba8 {
    pub red: u8,
    pub green: u8,
    pub blue: u8,
    pub alpha: u8,
}

impl Rgba8 {
    pub const fn rgb(hex: u32) -> Self {
        Self {
            red: ((hex >> 16) & 0xff) as u8,
            green: ((hex >> 8) & 0xff) as u8,
            blue: (hex & 0xff) as u8,
            alpha: 0xff,
        }
    }

    pub const fn rgba(hex: u32) -> Self {
        Self {
            red: ((hex >> 24) & 0xff) as u8,
            green: ((hex >> 16) & 0xff) as u8,
            blue: ((hex >> 8) & 0xff) as u8,
            alpha: (hex & 0xff) as u8,
        }
    }

    pub const fn as_rgba_hex(self) -> u32 {
        ((self.red as u32) << 24)
            | ((self.green as u32) << 16)
            | ((self.blue as u32) << 8)
            | self.alpha as u32
    }

    pub fn contrast_ratio(left: Self, right: Self) -> f32 {
        fn luminance(color: Rgba8) -> f32 {
            fn channel(value: u8) -> f32 {
                let value = f32::from(value) / 255.0;
                if value <= 0.04045 {
                    value / 12.92
                } else {
                    ((value + 0.055) / 1.055).powf(2.4)
                }
            }
            0.2126 * channel(color.red)
                + 0.7152 * channel(color.green)
                + 0.0722 * channel(color.blue)
        }

        let left = luminance(left);
        let right = luminance(right);
        (left.max(right) + 0.05) / (left.min(right) + 0.05)
    }
}

#[derive(Clone, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct Palette {
    pub app_background: Rgba8,
    pub frame: Rgba8,
    pub frame_highlight: Rgba8,
    pub frame_shadow: Rgba8,
    pub panel: Rgba8,
    pub panel_raised: Rgba8,
    pub panel_control: Rgba8,
    pub surface: Rgba8,
    pub surface_raised: Rgba8,
    pub paper: Rgba8,
    pub text_primary_light: Rgba8,
    pub text_primary_dark: Rgba8,
    pub text_muted: Rgba8,
    pub border: Rgba8,
    pub border_soft: Rgba8,
    pub accent_yellow: Rgba8,
    pub accent_blue: Rgba8,
    pub accent_red: Rgba8,
    pub accent_green: Rgba8,
    pub accent_orange: Rgba8,
    pub accent_violet: Rgba8,
    pub accent_cyan: Rgba8,
    pub focus_ring: Rgba8,
    pub selection: Rgba8,
    pub disabled_surface: Rgba8,
}

impl Palette {
    /// Approved Red Pencil light palette from the product master
    /// specification. The existing token names are semantic compatibility
    /// aliases for the original native slice; both primary text tokens resolve
    /// to graphite on light surfaces until inverse/drawer primitives opt into a
    /// dedicated dark-surface treatment.
    pub fn red_pencil_light() -> Self {
        Self {
            app_background: Rgba8::rgb(0xfaf2e7),
            frame: Rgba8::rgb(0xfffaf4),
            frame_highlight: Rgba8::rgb(0xfffaf4),
            frame_shadow: Rgba8::rgb(0xd8c8bb),
            panel: Rgba8::rgb(0xfffaf4),
            panel_raised: Rgba8::rgb(0xf6eee5),
            panel_control: Rgba8::rgb(0xeadfd6),
            surface: Rgba8::rgb(0xf6eee5),
            surface_raised: Rgba8::rgb(0xfffaf4),
            paper: Rgba8::rgb(0xfffaf4),
            text_primary_light: Rgba8::rgb(0x36343a),
            text_primary_dark: Rgba8::rgb(0x36343a),
            text_muted: Rgba8::rgb(0x77747c),
            border: Rgba8::rgb(0xcfc3b7),
            border_soft: Rgba8::rgb(0xe0d6cc),
            accent_yellow: Rgba8::rgb(0x9b6e2b),
            accent_blue: Rgba8::rgb(0x657782),
            accent_red: Rgba8::rgb(0xc73e28),
            accent_green: Rgba8::rgb(0x526d63),
            accent_orange: Rgba8::rgb(0x9b6e2b),
            accent_violet: Rgba8::rgb(0x7f261a),
            accent_cyan: Rgba8::rgb(0x657782),
            focus_ring: Rgba8::rgb(0xc73e28),
            selection: Rgba8::rgba(0xc73e2833),
            disabled_surface: Rgba8::rgb(0xd8c8bb),
        }
    }

    pub fn plum_charcoal() -> Self {
        Self {
            app_background: Rgba8::rgb(0x0d0e10),
            frame: Rgba8::rgb(0x5b4068),
            frame_highlight: Rgba8::rgb(0x745781),
            frame_shadow: Rgba8::rgb(0x2a2030),
            panel: Rgba8::rgb(0x1c1d20),
            panel_raised: Rgba8::rgb(0x24262a),
            panel_control: Rgba8::rgb(0x2d3035),
            surface: Rgba8::rgb(0xada5b4),
            surface_raised: Rgba8::rgb(0xc5becb),
            paper: Rgba8::rgb(0xf4f2ef),
            text_primary_light: Rgba8::rgb(0xf3f1ec),
            text_primary_dark: Rgba8::rgb(0x121316),
            text_muted: Rgba8::rgb(0xa6a2aa),
            border: Rgba8::rgb(0x0b0c0f),
            border_soft: Rgba8::rgb(0x474950),
            accent_yellow: Rgba8::rgb(0xf5bf39),
            accent_blue: Rgba8::rgb(0x29a4df),
            accent_red: Rgba8::rgb(0xd43828),
            accent_green: Rgba8::rgb(0x52d47c),
            accent_orange: Rgba8::rgb(0xff9d3d),
            accent_violet: Rgba8::rgb(0x9a69bc),
            accent_cyan: Rgba8::rgb(0x45c5c8),
            focus_ring: Rgba8::rgb(0xf5bf39),
            selection: Rgba8::rgba(0x9a69bc66),
            disabled_surface: Rgba8::rgb(0x55575c),
        }
    }

    pub const fn resolve(&self, token: ColorToken) -> Rgba8 {
        match token {
            ColorToken::AppBackground => self.app_background,
            ColorToken::Frame => self.frame,
            ColorToken::FrameHighlight => self.frame_highlight,
            ColorToken::FrameShadow => self.frame_shadow,
            ColorToken::Panel => self.panel,
            ColorToken::PanelRaised => self.panel_raised,
            ColorToken::PanelControl => self.panel_control,
            ColorToken::Surface => self.surface,
            ColorToken::SurfaceRaised => self.surface_raised,
            ColorToken::Paper => self.paper,
            ColorToken::TextPrimaryLight => self.text_primary_light,
            ColorToken::TextPrimaryDark => self.text_primary_dark,
            ColorToken::TextMuted => self.text_muted,
            ColorToken::Border => self.border,
            ColorToken::BorderSoft => self.border_soft,
            ColorToken::AccentYellow => self.accent_yellow,
            ColorToken::AccentBlue => self.accent_blue,
            ColorToken::AccentRed => self.accent_red,
            ColorToken::AccentGreen => self.accent_green,
            ColorToken::AccentOrange => self.accent_orange,
            ColorToken::AccentViolet => self.accent_violet,
            ColorToken::AccentCyan => self.accent_cyan,
            ColorToken::FocusRing => self.focus_ring,
            ColorToken::Selection => self.selection,
            ColorToken::DisabledSurface => self.disabled_surface,
        }
    }
}

impl Default for Palette {
    fn default() -> Self {
        Self::red_pencil_light()
    }
}
