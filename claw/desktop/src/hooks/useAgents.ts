import { useEffect, useState } from "react";
import { fetchAgents } from "../api/client";
import type { Agent } from "../types";

export function useAgents() {
	const [agents, setAgents] = useState<Agent[]>([]);

	useEffect(() => {
		fetchAgents().then(setAgents).catch(() => setAgents([]));
	}, []);

	return agents;
}
