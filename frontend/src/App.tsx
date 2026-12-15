import { useEffect, useState } from "react";
import DirectorShell from "./design-lab/DirectorShell";

const DESIGN_LAB_PATH = "/__design-lab";

function normalizePathname(raw: string): string {
  const trimmed = raw.replace(/\/+$/, "");
  return trimmed === "" ? "/" : trimmed;
}

export default function App() {
  const [pathname, setPathname] = useState<string>(() =>
    normalizePathname(window.location.pathname),
  );

  useEffect(() => {
    const onPopState = () => {
      setPathname(normalizePathname(window.location.pathname));
    };
    window.addEventListener("popstate", onPopState);
    return () => window.removeEventListener("popstate", onPopState);
  }, []);

  useEffect(() => {
    if (pathname === "/") {
      const search = window.location.search;
      window.history.replaceState(null, "", `${DESIGN_LAB_PATH}${search}`);
      setPathname(DESIGN_LAB_PATH);
    }
  }, [pathname]);

  const navigate = (targetPath: string) => {
    const next = normalizePathname(targetPath);
    if (next !== pathname) {
      window.history.pushState(null, "", next);
      setPathname(next);
    }
  };

  if (pathname === "/" || pathname === DESIGN_LAB_PATH) {
    return <DirectorShell />;
  }

  return (
    <main
      style={{
        minHeight: "100vh",
        display: "grid",
        placeItems: "center",
        fontFamily: "system-ui, -apple-system, sans-serif",
        padding: 24,
      }}
    >
      <div style={{ textAlign: "center" }}>
        <p style={{ margin: "0 0 12px", fontSize: 14, opacity: 0.75 }}>
          未匹配路由: {pathname}
        </p>
        <button
          type="button"
          onClick={() => navigate(DESIGN_LAB_PATH)}
          style={{
            padding: "8px 16px",
            borderRadius: 8,
            border: "1px solid #0f172a",
            background: "#0f172a",
            color: "#ffffff",
            cursor: "pointer",
          }}
        >
          进入 /__design-lab 导演台
        </button>
      </div>
    </main>
  );
}
