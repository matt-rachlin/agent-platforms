import type { ElectronHostBridge } from "@punty/platform-electron";

declare global {
  interface Window {
    readonly puntyHost?: ElectronHostBridge;
  }
}

export {};
