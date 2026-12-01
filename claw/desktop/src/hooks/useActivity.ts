import { useEffect, useRef, useState } from "react";
import { subscribeToActivity } from "../api/client";
import type { ActivityEvent } from "../types";

export function useActivity(enabled: boolean) {
	const [events, setEvents] = useState<ActivityEvent[]>([]);
	const esRef = useRef<EventSource | null>(null);

	useEffect(() => {
		if (!enabled) {
			esRef.current?.close();
			return;
		}

		esRef.current = subscribeToActivity((event) => {
			setEvents((prev) => [...prev.slice(-200), event as unknown as ActivityEvent]);
		});

		return () => esRef.current?.close();
	}, [enabled]);

	return events;
}
