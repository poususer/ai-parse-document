import { defineConfig, type ProxyOptions } from "vite";
import react from "@vitejs/plugin-react";

const api: ProxyOptions = {
  target: "http://127.0.0.1:8000",
  changeOrigin: true,
  configure(proxy) {
    // The SPA needs the double-submit value at its own path. The refresh
    // cookie retains its HttpOnly flag and /api/v1/auth scope.
    proxy.on("proxyRes", response => {
      const cookies = response.headers["set-cookie"];
      if (cookies) {
        response.headers["set-cookie"] = cookies.map(cookie => cookie.startsWith("apd_csrf_token=")
          ? cookie.replace(/;\s*Path=\/api\/v1\/auth\/?(?=;|$)/i, "; Path=/")
          : cookie);
      }
    });
  },
};
const server = { host: "127.0.0.1", port: 5173, strictPort: true, proxy: { "/api": api } };

export default defineConfig({
  plugins: [react()],
  server,
  preview: server,
});
