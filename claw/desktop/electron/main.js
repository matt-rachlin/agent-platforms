import { Menu, app, BrowserWindow } from "electron";
import path from "node:path";

const isDev = !app.isPackaged;

Menu.setApplicationMenu(null);

function createWindow() {
	const win = new BrowserWindow({
		width: 1200,
		height: 800,
		minWidth: 800,
		minHeight: 600,
		title: "Claw Chat",
		backgroundColor: "#0d1117",
		webPreferences: {
			nodeIntegration: false,
			contextIsolation: true,
		},
	});

	if (isDev) {
		win.loadURL("http://localhost:1420");
	} else {
		win.loadFile(path.join(import.meta.dirname, "..", "dist", "index.html"));
	}
}

app.whenReady().then(createWindow);

app.on("window-all-closed", () => {
	app.quit();
});

app.on("activate", () => {
	if (BrowserWindow.getAllWindows().length === 0) {
		createWindow();
	}
});
