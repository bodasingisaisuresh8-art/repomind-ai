import { useEffect, useId, useState } from "react";
import mermaid from "mermaid";
import { AlertCircle, Check, Code2, Copy, Eye } from "lucide-react";

mermaid.initialize({
  startOnLoad: false,
  securityLevel: "strict",
  theme: "dark",
  themeVariables: {
    primaryColor: "#1e293b",
    primaryTextColor: "#f1f5f9",
    primaryBorderColor: "#6366f1",
    lineColor: "#64748b",
    secondaryColor: "#0f172a",
    tertiaryColor: "#1e1b4b",
    fontFamily: "Inter, ui-sans-serif, system-ui, sans-serif",
  },
  flowchart: {
    htmlLabels: false,
    curve: "basis",
  },
});

export default function MermaidDiagram({ chart }) {
  const reactId = useId().replace(/[^a-zA-Z0-9_-]/g, "");
  const [svg, setSvg] = useState("");
  const [error, setError] = useState("");
  const [showRaw, setShowRaw] = useState(false);
  const [copied, setCopied] = useState(false);

  useEffect(() => {
    let cancelled = false;
    const renderId = `repomind-mermaid-${reactId}-${Date.now()}`;

    async function render() {
      const code = (chart || "").trim();
      if (!code) {
        setSvg("");
        setError("No Mermaid diagram was provided for this analysis.");
        return;
      }

      setError("");
      try {
        const result = await mermaid.render(renderId, code);
        if (!cancelled) {
          setSvg(result.svg);
        }
      } catch (err) {
        // Mermaid sometimes appends an error element directly to document.body
        const orphan = document.getElementById(`d${renderId}`);
        if (orphan) orphan.remove();
        if (!cancelled) {
          setSvg("");
          setError(
            err?.message || "Could not render the Mermaid diagram syntax."
          );
        }
      }
    }

    render();
    return () => {
      cancelled = true;
    };
  }, [chart, reactId]);

  async function handleCopy() {
    try {
      await navigator.clipboard.writeText(chart || "");
      setCopied(true);
      setTimeout(() => setCopied(false), 1800);
    } catch {
      // Clipboard API may be unavailable on non-HTTPS origins
    }
  }

  return (
    <div className="mermaid-card">
      <div className="mermaid-toolbar">
        <span className="mermaid-title">Architecture Diagram</span>
        <div className="mermaid-actions">
          <button
            type="button"
            className="btn-ghost btn-sm"
            onClick={() => setShowRaw((prev) => !prev)}
          >
            {showRaw ? <Eye size={14} /> : <Code2 size={14} />}
            <span>{showRaw ? "View diagram" : "View source"}</span>
          </button>
          <button
            type="button"
            className="btn-ghost btn-sm"
            onClick={handleCopy}
          >
            {copied ? <Check size={14} /> : <Copy size={14} />}
            <span>{copied ? "Copied" : "Copy"}</span>
          </button>
        </div>
      </div>

      {showRaw ? (
        <pre className="code-block">{chart}</pre>
      ) : error ? (
        <div className="mermaid-fallback">
          <div className="inline-error">
            <AlertCircle size={16} />
            <span>
              Diagram could not be rendered visually ({error}). Showing raw
              Mermaid source below:
            </span>
          </div>
          <pre className="code-block">{chart}</pre>
        </div>
      ) : svg ? (
        <div
          className="mermaid-viewport"
          // Mermaid runs with securityLevel: "strict" and returns sanitized SVG
          dangerouslySetInnerHTML={{ __html: svg }}
        />
      ) : (
        <div className="mermaid-loading">Rendering diagram…</div>
      )}
    </div>
  );
}
