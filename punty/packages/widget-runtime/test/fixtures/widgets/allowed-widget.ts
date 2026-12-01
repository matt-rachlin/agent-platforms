import type { WidgetContext, WidgetRegistration } from "../../../src/index.ts";

export const allowedWidgetFixture: WidgetRegistration<string> = {
  id: "test.allowed-widget",
  version: "1.0.0",
  descriptor: {
    id: "test.allowed-widget",
    version: "1.0.0",
    title: "Allowed widget fixture",
    icon: "test.icon",
    category: "test",
    minSize: { width: 0, height: 0 },
    requiredProjections: ["tasks"],
    commands: ["task.select"],
  },
  factory: {
    create(context: WidgetContext) {
      return context.projections.select<readonly unknown[], string>("tasks", (tasks) => `${tasks?.length ?? 0}`);
    },
  },
};
