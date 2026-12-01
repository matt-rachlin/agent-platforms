use serde::{Deserialize, Serialize};

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum SpaceToken {
    None,
    Xs,
    Sm,
    #[default]
    Md,
    Lg,
    Xl,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum BorderToken {
    None,
    Hairline,
    Control,
    #[default]
    Panel,
    Frame,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum RadiusToken {
    #[default]
    Square,
    Subtle,
    Control,
    Pill,
}

#[derive(Clone, Copy, Debug, Default, PartialEq, Eq, Serialize, Deserialize)]
#[serde(rename_all = "snake_case")]
pub enum ControlSize {
    Compact,
    #[default]
    Regular,
    Large,
}

#[derive(Clone, Copy, Debug, PartialEq, Eq, Serialize, Deserialize)]
pub struct DensityTokens {
    pub compact: bool,
    pub space_xs: u16,
    pub space_sm: u16,
    pub space_md: u16,
    pub space_lg: u16,
    pub space_xl: u16,
    pub border_hairline: u16,
    pub border_control: u16,
    pub border_panel: u16,
    pub border_frame: u16,
    pub radius_subtle: u16,
    pub radius_control: u16,
    pub radius_pill: u16,
    pub control_compact: u16,
    pub control_regular: u16,
    pub control_large: u16,
    pub panel_header_height: u16,
}

impl DensityTokens {
    pub const fn red_pencil() -> Self {
        Self {
            compact: true,
            space_xs: 3,
            space_sm: 6,
            space_md: 10,
            space_lg: 14,
            space_xl: 20,
            border_hairline: 1,
            border_control: 1,
            border_panel: 1,
            border_frame: 1,
            radius_subtle: 2,
            radius_control: 3,
            radius_pill: 999,
            control_compact: 24,
            control_regular: 30,
            control_large: 38,
            panel_header_height: 38,
        }
    }

    pub const fn compact_instrument_panel() -> Self {
        Self {
            compact: true,
            space_xs: 3,
            space_sm: 5,
            space_md: 9,
            space_lg: 12,
            space_xl: 18,
            border_hairline: 1,
            border_control: 2,
            border_panel: 3,
            border_frame: 3,
            radius_subtle: 2,
            radius_control: 4,
            radius_pill: 999,
            control_compact: 23,
            control_regular: 28,
            control_large: 36,
            panel_header_height: 34,
        }
    }

    pub const fn space(self, token: SpaceToken) -> u16 {
        match token {
            SpaceToken::None => 0,
            SpaceToken::Xs => self.space_xs,
            SpaceToken::Sm => self.space_sm,
            SpaceToken::Md => self.space_md,
            SpaceToken::Lg => self.space_lg,
            SpaceToken::Xl => self.space_xl,
        }
    }

    pub const fn border(self, token: BorderToken) -> u16 {
        match token {
            BorderToken::None => 0,
            BorderToken::Hairline => self.border_hairline,
            BorderToken::Control => self.border_control,
            BorderToken::Panel => self.border_panel,
            BorderToken::Frame => self.border_frame,
        }
    }

    pub const fn radius(self, token: RadiusToken) -> u16 {
        match token {
            RadiusToken::Square => 0,
            RadiusToken::Subtle => self.radius_subtle,
            RadiusToken::Control => self.radius_control,
            RadiusToken::Pill => self.radius_pill,
        }
    }

    pub const fn control_height(self, size: ControlSize) -> u16 {
        match size {
            ControlSize::Compact => self.control_compact,
            ControlSize::Regular => self.control_regular,
            ControlSize::Large => self.control_large,
        }
    }
}

impl Default for DensityTokens {
    fn default() -> Self {
        Self::red_pencil()
    }
}
