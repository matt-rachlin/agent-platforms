# 05 — Visual Design System

## 1. Visual target

The original sketch defines the spatial concept. The HTML mockup refines it into a buildable visual target.

Primary reference:
- `reference/html_mockup_v01.png`

Region guide:
- `reference/ui_region_map.png`

The style is a dense, intentionally framed technical instrument panel. It is not a generic rounded SaaS dashboard.

## 2. Color tokens

```text
app background       #0D0E10
outer frame          #5B4068
frame highlight      #745781
frame shadow         #2A2030

panel                 #1C1D20
panel raised          #24262A
panel control         #2D3035
light working surface #ADA5B4
light surface raised  #C5BECB
paper/message         #F4F2EF

primary text light    #F3F1EC
primary text dark     #121316
muted text            #A6A2AA
border                #0B0C0F
soft dark border      #474950

yellow                #F5BF39
blue                  #29A4DF
red                   #D43828
green                 #52D47C
orange                #FF9D3D
violet                #9A69BC
cyan                  #45C5C8
```

All colors must live in theme tokens.

Status color meaning:

- green — completed/allowed/healthy;
- yellow — active/warning/selected control;
- orange — queued/waiting;
- red — blocked/error/agent response header/attention;
- blue — user/input/provider/tool information;
- cyan — root/orchestration;
- violet — nested/auxiliary.

Do not rely on color alone.

## 3. Typography

The HTML reference uses:

- Barlow Condensed — headings/panel labels;
- Inter — normal interface copy;
- Azeret Mono — IDs, timestamps, terminal, controls, metadata.

For the Rust app:

- resolve fonts through theme configuration;
- allow system-font override;
- provide safe fallbacks;
- do not couple layout measurements to one font;
- do not ship unlicensed font assets.

## 4. Geometry

- outer frame: 10 px internal spacing, heavy black border;
- panel border: 3 px;
- small gaps: 5–10 px;
- panel header: approximately 34 px;
- control height: approximately 28 px;
- compact density;
- mostly square corners;
- strong nested frames;
- minimal shadow;
- no broad glassmorphism;
- no gradients except optional small identity accents.

## 5. Icons

One icon registry.

Icon language:

- geometric line icons;
- consistent stroke weight;
- 16, 20, and 24 px sizes;
- square caps or rounded caps chosen once;
- status overlays separate from base icon;
- file-type icons generated through one mapping;
- no mixed emoji/icon-font/Unicode-symbol language in production.

Every icon needs:
- stable `IconId`;
- accessible name;
- vector or GPUI-native path;
- theme-aware color.

## 6. Components

Primitive component library must include:

- panel frame and panel header;
- segmented tabs;
- compact button;
- icon button;
- select;
- text input;
- multiline composer;
- checkbox;
- toggle;
- status badge;
- task row;
- agent chip;
- meter;
- tree row;
- message card;
- tool result card;
- approval card;
- artifact preview;
- terminal tab;
- config list row;
- empty/error/loading state;
- modal and popover;
- resizable splitter.

Widgets should use primitives instead of recreating styles.

## 7. Visual regression scenarios

Capture at least:

- empty disconnected state;
- populated idle state;
- active multi-agent run;
- waiting approval;
- failed run;
- large task list;
- large agent graph;
- long transcript with image and HTML artifact;
- deep file tree;
- all configuration pages;
- 1660×930;
- 1920×1080;
- 2048×1152;
- 125% and 150% Wayland scaling.

Compare against approved screenshots and inspect manually.
