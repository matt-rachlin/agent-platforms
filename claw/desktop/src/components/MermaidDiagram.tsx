import mermaid from "mermaid";
import { useEffect, useId, useState } from "react";

mermaid.initialize({
	startOnLoad: false,
	theme: "dark",
	themeVariables: {
		darkMode: true,
		background: "#161b22",
		primaryColor: "#21262d",
		primaryTextColor: "#e6edf3",
		primaryBorderColor: "#30363d",
		lineColor: "#8b949e",
		secondaryColor: "#21262d",
		tertiaryColor: "#21262d",
	},
});

interface Props {
	chart: string;
}

export function MermaidDiagram({ chart }: Props) {
	const id = useId().replace(/:/g, "m");
	const [svg, setSvg] = useState<string>("");
	const [error, setError] = useState<string>("");

	useEffect(() => {
		let cancelled = false;

		async function render() {
			try {
				const { svg: rendered } = await mermaid.render(
					`mermaid-${id}`,
					chart,
				);
				if (!cancelled) {
					setSvg(rendered);
					setError("");
				}
			} catch (e) {
				if (!cancelled) {
					setError(String(e));
					setSvg("");
				}
			}
		}

		render();
		return () => {
			cancelled = true;
		};
	}, [chart, id]);

	if (error) {
		return (
			<pre
				style={{
					background: "var(--bg-tertiary)",
					padding: 12,
					borderRadius: 6,
					fontSize: 13,
					color: "#f85149",
				}}
			>
				{chart}
			</pre>
		);
	}

	return (
		<div
			className="my-2 flex justify-center"
			// biome-ignore lint/security/noDangerouslySetInnerHtml: mermaid renders to SVG
			dangerouslySetInnerHTML={{ __html: svg }}
		/>
	);
}
