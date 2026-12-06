import type { NextConfig } from "next";

const dev = process.env.NODE_ENV !== "production";

/** Origin of the SI API; like the client bundle, headers are fixed at build time. */
function apiOrigin() {
  try { return new URL(process.env.NEXT_PUBLIC_API_URL || "http://localhost:8000").origin; }
  catch { return ""; }
}

// Next.js streams inline bootstrap scripts, so scripts need 'unsafe-inline' without per-request nonces.
// Development also needs eval and the hot-reload WebSocket.
const csp = [
  "default-src 'self'",
  `script-src 'self' 'unsafe-inline'${dev ? " 'unsafe-eval'" : ""}`,
  "style-src 'self' 'unsafe-inline'",
  "img-src 'self' data: blob:",
  "font-src 'self' data:",
  ["connect-src 'self'", apiOrigin(), dev ? "ws: wss:" : ""].filter(Boolean).join(" "),
  "frame-ancestors 'none'",
  "object-src 'none'",
  "base-uri 'self'",
  "form-action 'self'",
].join("; ");

const securityHeaders = [
  { key: "Content-Security-Policy", value: csp },
  { key: "X-Content-Type-Options", value: "nosniff" },
  { key: "X-Frame-Options", value: "DENY" },
  { key: "Referrer-Policy", value: "no-referrer" },
  { key: "Permissions-Policy", value: "camera=(), microphone=(), geolocation=(), payment=(), usb=()" },
  { key: "Cross-Origin-Opener-Policy", value: "same-origin" },
  { key: "Cross-Origin-Resource-Policy", value: "same-origin" },
  { key: "X-Robots-Tag", value: "noindex, nofollow" },
  // Browsers ignore HSTS on plain HTTP, so this only takes effect behind TLS.
  ...(dev ? [] : [{ key: "Strict-Transport-Security", value: "max-age=31536000" }]),
];

const nextConfig: NextConfig = {
  output: "standalone",
  poweredByHeader: false,
  cacheComponents: true,
  partialPrefetching: true,
  async headers() {
    return [{ source: "/:path*", headers: securityHeaders }];
  },
  turbopack: {
    rules: {
      "*.css": {
        loaders: ["@tailwindcss/turbopack"],
        as: "*.css",
      },
    },
  },
};

// Static hosts such as GitHub Pages serve a plain export, often under a sub-path, and cannot
// send the headers above; export mode also rules out Cache Components and partial prefetching.
const staticConfig: NextConfig = {
  output: "export",
  basePath: process.env.SI_BASE_PATH || undefined,
  poweredByHeader: false,
  turbopack: nextConfig.turbopack,
};

export default process.env.SI_STATIC_EXPORT === "true" ? staticConfig : nextConfig;
