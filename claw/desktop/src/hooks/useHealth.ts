import { useCallback, useEffect, useState } from "react";
import { fetchHealth } from "../api/client";
import type { HealthStatus } from "../types";

export function useHealth(intervalMs = 5000) {
	const [health, setHealth] = useState<HealthStatus | null>(null);
	const [connected, setConnected] = useState(false);

	const check = useCallback(async () => {
		try {
			const h = await fetchHealth();
			setHealth(h);
			setConnected(true);
		} catch {
			setHealth(null);
			setConnected(false);
		}
	}, []);

	useEffect(() => {
		check();
		const id = setInterval(check, intervalMs);
		return () => clearInterval(id);
	}, [check, intervalMs]);

	return { health, connected };
}
