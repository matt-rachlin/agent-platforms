export type SurfaceTone = "environment" | "reading" | "raised" | "overlay";
export type StackDirection = "row" | "column";
export type StackGap = 1 | 2 | 3 | 4 | 5 | 6 | 8 | 10;

export interface PrimitiveClassOptions {
  readonly base: "surface" | "stack" | "row" | "control" | "visually-hidden";
  readonly tone?: SurfaceTone;
  readonly direction?: StackDirection;
  readonly gap?: StackGap;
  readonly selected?: boolean;
  readonly disabled?: boolean;
}

export function primitiveClassName(options: PrimitiveClassOptions): string {
  const names = [`ah-${options.base}`];
  if (options.tone !== undefined) names.push(`ah-tone-${options.tone}`);
  if (options.direction !== undefined) names.push(`ah-stack-${options.direction}`);
  if (options.gap !== undefined) names.push(`ah-gap-${options.gap}`);
  if (options.selected) names.push("is-selected");
  if (options.disabled) names.push("is-disabled");
  return names.join(" ");
}
