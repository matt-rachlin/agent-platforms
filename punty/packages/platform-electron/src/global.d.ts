import type { ElectronHostBridge } from "./electron-platform.ts";

declare global {
  interface Window {
    readonly puntyHost?: ElectronHostBridge;
  }
}

export {};
