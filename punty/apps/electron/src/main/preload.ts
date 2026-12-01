import { contextBridge, ipcRenderer } from "electron";

import type {
  ElectronHostBridge,
  ElectronLifecycleEvent,
  ElectronNotificationRequest,
} from "@punty/platform-electron";
import { HOST_CHANNELS } from "../channels.ts";

const bridge: ElectronHostBridge = Object.freeze({
  app: Object.freeze({
    getMetadata: () => ipcRenderer.invoke(HOST_CHANNELS.appMetadata),
  }),
  window: Object.freeze({
    minimize: () => ipcRenderer.invoke(HOST_CHANNELS.windowMinimize),
    toggleMaximize: () => ipcRenderer.invoke(HOST_CHANNELS.windowToggleMaximize),
    close: () => ipcRenderer.invoke(HOST_CHANNELS.windowClose),
  }),
  notifications: Object.freeze({
    show: (request: ElectronNotificationRequest) =>
      ipcRenderer.invoke(HOST_CHANNELS.notificationShow, Object.freeze({ ...request })),
  }),
  lifecycle: Object.freeze({
    subscribe(listener: (event: ElectronLifecycleEvent) => void) {
      const handler = (_event: unknown, candidate: unknown): void => {
        if (isLifecycleEvent(candidate)) listener(candidate);
      };
      ipcRenderer.on(HOST_CHANNELS.lifecycle, handler);
      return () => ipcRenderer.removeListener(HOST_CHANNELS.lifecycle, handler);
    },
  }),
});

contextBridge.exposeInMainWorld("puntyHost", bridge);

function isLifecycleEvent(candidate: unknown): candidate is ElectronLifecycleEvent {
  if (candidate === null || typeof candidate !== "object") return false;
  const type = (candidate as { readonly type?: unknown }).type;
  return (
    type === "window.focused" ||
    type === "window.blurred" ||
    type === "system.resumed" ||
    type === "system.suspended"
  );
}
