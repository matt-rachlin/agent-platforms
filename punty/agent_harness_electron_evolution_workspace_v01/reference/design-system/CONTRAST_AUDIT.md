# Lumen Slate Contrast Audit

Contrast ratios are calculated using the WCAG relative-luminance formula.

| Pair | Foreground | Background | Use | Ratio | Result |
|---|---:|---:|---|---:|---|
| Primary text / dark glass | `#edf1f6` | `#131a24` | body text | 15.42:1 | PASS |
| Muted text / dark glass | `#9ba6b4` | `#131a24` | secondary text | 7.08:1 | PASS |
| Reading ink / mist | `#171a20` | `#fbfaf7` | transcript | 16.70:1 | PASS |
| Secondary ink / mist | `#59616d` | `#fbfaf7` | secondary transcript text | 6.00:1 | PASS |
| White / solid primary | `#ffffff` | `#4f5cd0` | primary button | 5.56:1 | PASS |
| Dark ink / amber | `#171a20` | `#e8b84b` | warning chip | 9.45:1 | PASS |
| Dark ink / aqua | `#171a20` | `#35c6b0` | success chip | 8.18:1 | PASS |
| Focus indigo / dark glass | `#6f7cff` | `#131a24` | focus boundary on dark | 5.00:1 | PASS |
| Focus indigo / mist | `#6f7cff` | `#fbfaf7` | focus boundary on light | 3.35:1 | LARGE/GRAPHIC |
| Icon muted / dark glass | `#a9b4c1` | `#131a24` | required icons | 8.31:1 | PASS |

## Interpretation

- Normal body text uses pairs at or above 4.5:1.
- Required graphical boundaries and focus indicators use pairs at or above 3:1.
- The light-surface focus indigo is used as a 2 px outline plus offset/halo, not as normal text.
- Worker identity colors are not used as body text. They appear on narrow markers, avatar rings, graph nodes, and edges with accompanying labels.
- Color is never the only state indicator.
