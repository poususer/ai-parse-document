import type { VariantProps } from "../shared/types";

export default function VariantCPlaceholder(props: VariantProps) {
  return (
    <main
      data-variant="variant-c"
      style={{
        minHeight: "100vh",
        padding: "76px 24px 32px",
        fontFamily: "system-ui, -apple-system, sans-serif",
      }}
    >
      <section style={{ maxWidth: 880, margin: "0 auto" }}>
        <p style={{ fontSize: 12, opacity: 0.65, margin: 0 }}>
          STAGE 0 PLACEHOLDER · VARIANT C
        </p>
        <h1 style={{ fontSize: 22, margin: "8px 0 12px" }}>
          方案 C 占位槽位 — {props.workbench.company.display_name}
        </h1>
        <p style={{ fontSize: 14, opacity: 0.8, margin: "0 0 16px" }}>
          视图: <strong>{props.activeView}</strong> · 场景:{" "}
          <strong>{props.preset}</strong> · 数据源:{" "}
          <strong>{props.dataSource}</strong> · 门禁状态:{" "}
          <strong>
            {props.qualityState.llm_runs[0]?.gate_mode}/
            {props.qualityState.llm_runs[0]?.gate_status}
          </strong>
        </p>
        <div style={{ display: "flex", gap: 8 }}>
          {(["workbench", "templates", "quality"] as const).map((view) => (
            <button
              key={view}
              type="button"
              onClick={() => props.onViewChange(view)}
              style={{
                padding: "6px 12px",
                borderRadius: 6,
                border: "1px solid #cbd5e1",
                background: props.activeView === view ? "#0f172a" : "#ffffff",
                color: props.activeView === view ? "#ffffff" : "#0f172a",
                cursor: "pointer",
              }}
            >
              {view}
            </button>
          ))}
        </div>
      </section>
    </main>
  );
}
