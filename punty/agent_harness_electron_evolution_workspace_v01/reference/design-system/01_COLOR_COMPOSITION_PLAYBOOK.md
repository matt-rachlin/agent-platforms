# Agent Harness Visual Design Playbook

**Version:** 1.0  
**Prototype system:** Lumen Slate  
**Purpose:** A practical, research-backed method for using color, value, composition, material, typography, depth, texture, and motion in a dense agent-operations interface.

---

## 1. Design problem

Agent Harness is a long-duration operational workbench. The operator must be able to read, scan, compare, diagnose, and intervene without fighting visual noise.

The interface is intentionally feature rich. Minimalism therefore means:

- removing redundant decoration;
- organizing information into a predictable hierarchy;
- using visual variables deliberately;
- preserving useful information and controls;
- allowing detail to appear progressively rather than hiding it permanently.

Minimalism does **not** mean deleting state, collapsing everything into icons, or forcing every surface to look the same.

---

## 2. Order of visual decisions

Design each element in this order:

1. **Purpose** — what decision or action does it support?
2. **Placement** — where does the eye expect it?
3. **Size** — how much attention and interaction area does it deserve?
4. **Value** — should it be lighter, darker, or equal to its surroundings?
5. **Edge** — does it need a divider, border, contour, or open spacing?
6. **Elevation/material** — is it environmental, inset, raised, or floating?
7. **Typography** — is this structural, reading, or machine information?
8. **Hue** — does color add category, meaning, focus, or content identity?
9. **Chroma** — how urgently should it attract attention?
10. **Motion** — does change need explanation?

Hue is deliberately late. A weak composition cannot be repaired by assigning more colors.

---

## 3. Five independent color functions

Never ask one color system to communicate every kind of meaning.

### 3.1 Structural color

Defines environmental depth and hierarchy:

- application background;
- persistent sidebars;
- raised rows;
- borders;
- text hierarchy;
- reading surface.

Structural color is mostly neutral and low chroma.

### 3.2 Interaction color

Communicates:

- primary action;
- keyboard focus;
- hover;
- press;
- selection;
- active navigation.

Interaction color must remain stable across domains. A primary button should not become green in one panel and orange in another.

### 3.3 Semantic color

Communicates system condition:

- information;
- success/running;
- warning/waiting/approval;
- danger/failure/blocked;
- neutral/inactive.

Semantic color must always appear with a word, icon, symbol, or shape. Color alone is not enough.

### 3.4 Categorical color

Identifies a persistent object or work stream:

- worker agent;
- task ownership;
- graph node;
- managed shell;
- worker-scoped transcript item.

Categorical color does **not** communicate health. The same violet worker can be running, waiting, blocked, or complete.

### 3.5 Content color

Belongs to user or system content:

- charts;
- images;
- video;
- syntax highlighting;
- diffs;
- rendered HTML artifacts.

Content color may be broader and more expressive, but it stays visually contained inside a content frame.

---

## 4. Value before hue

The eye reads light/dark relationships before it analyzes a complex palette.

### Rules

- The center transcript is the highest-value surface because reading is the primary activity.
- Operational sidebars are lower-value and cooler so they recede.
- Selected rows increase value or boundary contrast before receiving more chroma.
- Disabled content loses contrast but remains legible.
- Temporary overlays darken the environment rather than recoloring every object.

### Local contrast

An element is judged against its immediate surroundings, not the page average.

For every component, check:

- text against its own surface;
- border against both adjacent surfaces;
- icon against its button;
- selected state against nearby unselected rows;
- focus ring against both light and dark surfaces.

---

## 5. Chroma budget

Highly saturated color captures attention. Treat it as a limited resource.

A typical workbench view should approximate:

- **80–88% structural neutrals**;
- **8–15% low-chroma tinted material**;
- **2–5% high-chroma signal**.

This is a compositional target, not a literal pixel quota.

### Chroma ladder

1. **Neutral** — background and body text.
2. **Whisper** — selected/hover tint at roughly 6–14% color mixing.
3. **Signal** — marker, border, icon, node, small badge.
4. **Beacon** — keyboard focus, urgent warning, active relationship, direct primary action.

Never use beacon chroma for a large passive panel.

---

## 6. Temperature and spatial hierarchy

Lumen Slate uses temperature to separate work modes:

- **Warm light center:** reading, composing, reviewing artifacts.
- **Cool dark sides:** monitoring, configuration, navigation, machine state.

This creates separation without broad colored sidebars.

Warm/cool contrast should remain subtle. The center should feel calm and physical, not yellow. The sidebars should feel deep and quiet, not blue.

---

## 7. Categorical palette construction

Worker colors must be distinguishable under normal viewing and at small marker sizes.

### Production method

1. Choose hues distributed around the color wheel.
2. Normalize perceived lightness so one worker does not dominate.
3. Avoid placing similar hues next to each other in default ordering.
4. Test each hue on both dark and light backgrounds.
5. Use the hue on markers, rings, nodes, and edges rather than body text.
6. Preserve the mapping for the lifetime of a run.
7. Add initials/name labels so color is never the only identifier.

The initial eight-worker set is:

- indigo;
- aqua;
- amber;
- coral;
- violet;
- sky;
- leaf;
- rose.

For more than eight workers, repeat hue families with a secondary pattern or glyph rather than inventing increasingly similar colors.

---

## 8. Materials and depth

Modern visual depth should explain containment and place.

### 8.1 Smoked glass

Use for persistent operational sidebars.

- dark, low-chroma tint;
- high opacity;
- approximately 26 px blur;
- faint top inset highlight;
- one-pixel contour;
- diffuse environmental shadow.

Text-heavy areas must remain opaque enough for stable contrast.

### 8.2 Matte mist

Use for the transcript and composer.

- warm near-neutral;
- no blur behind text;
- minimal texture;
- dark ink;
- long-form line-height;
- quiet dividers instead of cards around every message.

### 8.3 Raised neutral

Use for artifacts, tool results, selected objects, popovers, and rich media.

- explicit contour;
- short key shadow;
- broad ambient shadow;
- stronger radius than ordinary rows;
- no glow unless the object is focused.

### 8.4 Smoke overlay

Use only for modal blocking.

- dark translucent layer;
- small blur;
- clear modal elevation;
- no decorative background animation.

---

## 9. Lighting and shadows

All shadows imply one light source above and slightly left.

Use two-part shadows:

- **key shadow:** shorter, sharper, lower opacity;
- **ambient shadow:** larger, softer, lower contrast.

### Avoid

- different shadow directions;
- neon glow on every control;
- large shadows on flat rows;
- deep shadows around every nested container;
- blur as a substitute for hierarchy.

---

## 10. Texture

Texture should make large surfaces feel material, not dirty.

Allowed:

- extremely low-opacity grain on environmental backgrounds;
- subtle radial light falloff;
- faint grid in the topology canvas;
- soft inner highlight on glass surfaces;
- restrained noise inside a modal backdrop.

Avoid visible paper fibers behind small text, repeating high-contrast patterns, or animated noise.

---

## 11. Composition

### 11.1 Visual center

The transcript is the visual center. It receives:

- the lightest surface;
- the largest text;
- the broadest uninterrupted area;
- the fewest competing saturated colors.

### 11.2 Sidebars

Sidebars are persistent instruments.

- sections are separated by rules and value, not nested card shells;
- titles share one grammar;
- rows share one height/radius system;
- dense information uses typography and alignment before color;
- local scrolling is allowed when the viewport is compact.

### 11.3 Rhythm

Use a 4 px base spacing unit.

- 4 px: micro separation;
- 8 px: related controls;
- 12 px: row internals;
- 16 px: normal module padding;
- 24 px: section separation;
- 32 px+: major composition separation.

Dense does not mean arbitrary 3–6 px gaps everywhere.

---

## 12. Typography as information architecture

Use three voices.

### Structural voice

For panel titles, controls, tabs, headings, and hierarchy.

- compact;
- medium/semibold weight;
- sentence case;
- limited tracking;
- never ultra-light.

### Reading voice

For transcript prose, task descriptions, explanations, and forms.

- open shapes;
- 14–16 px base;
- generous line-height;
- moderate line length;
- normal weight.

### Machine voice

For paths, IDs, timestamps, metrics, model names, process details, and terminal output.

- monospaced;
- smaller than body but not miniature;
- used only for machine information;
- tabular numerals where available.

Typography should let the user identify the nature of text before reading it.

---

## 13. Motion

Motion explains change, spatial relationship, or causality.

### Approved

- 140 ms hover/elevation transition;
- 180–220 ms selection transition;
- subtle transcript insertion fade/translate;
- one active graph-edge pulse;
- restrained breathing indicator for active thinking/process state;
- direct panel resizing.

### Avoid

- ambient looping gradients;
- animated blur;
- bouncing controls;
- unrelated simultaneous motion;
- large lateral page transitions;
- fast flashing status colors.

Under reduced motion:

- remove translation, scale, and blur animation;
- stop looping indicators;
- preserve immediate opacity and state changes.

---

## 14. Accessibility guardrails

- Color is never the sole indicator.
- Normal text targets at least 4.5:1 contrast.
- Required graphical boundaries and focus states target at least 3:1.
- Keyboard focus uses a two-pixel outline, offset, plus halo.
- Icons have labels or tooltips.
- Status uses symbol + text + optional color.
- UI scale is user-adjustable.
- Text remains usable at 200% zoom.
- Reduced motion is respected.
- Worker selection and message filters expose `aria-pressed` state.

---

## 15. Anti-patterns

Do not:

- tint a whole sidebar green, purple, or blue;
- give every row a different bright background;
- use category color as status color;
- place low-contrast gray text on tinted glass;
- use mono type for normal prose;
- shrink text to preserve a rigid panel height;
- wrap every element in another bordered container;
- rely on shadows instead of spacing;
- hide operational detail solely to make the page look minimal;
- add animation that does not explain an event.

---

## 16. Component review checklist

Before approving a component, ask:

1. Can its purpose be understood from placement and type hierarchy before color?
2. Is its local contrast sufficient?
3. Is the selected state distinct from hover and focus?
4. Is category separate from semantic state?
5. Does it still work in grayscale?
6. Is its density consistent with neighboring components?
7. Does it use the correct material/elevation level?
8. Is motion necessary and reduced-motion safe?
9. Does it expose useful detail without becoming noisy?
10. Does it feel like the same application as the elements around it?
