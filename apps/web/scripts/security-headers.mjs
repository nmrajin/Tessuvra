import { createHash } from "node:crypto";
import { readFileSync, writeFileSync } from "node:fs";

const html = readFileSync("build/client/index.html", "utf8");
const hashes = [...html.matchAll(/<script\b([^>]*)>([\s\S]*?)<\/script>/gi)]
  .filter((match) => !/\bsrc\s*=/i.test(match[1]) && match[2])
  .map(
    (match) =>
      `'sha256-${createHash("sha256").update(match[2]).digest("base64")}'`,
  );
const policy = [
  "default-src 'self'",
  `script-src 'self' ${[...new Set(hashes)].join(" ")}`,
  "style-src 'self' 'unsafe-inline'",
  "img-src 'self' data:",
  "font-src 'self'",
  "connect-src 'self'",
  "object-src 'none'",
  "base-uri 'self'",
  "form-action 'self'",
  "frame-ancestors 'none'",
].join("; ");
const headers = {
  "Content-Security-Policy": policy,
  "X-Content-Type-Options": "nosniff",
  "X-Frame-Options": "DENY",
  "Referrer-Policy": "same-origin",
  "Permissions-Policy": "camera=(), microphone=(), geolocation=()",
  "Cross-Origin-Opener-Policy": "same-origin",
  "Cross-Origin-Resource-Policy": "same-origin",
  "X-Robots-Tag": "noindex, nofollow",
  "Cache-Control": "no-store",
};
writeFileSync(
  "build/security-headers.json",
  JSON.stringify(headers, null, 2) + "\n",
);
writeFileSync(
  "build/csp.conf",
  `add_header Content-Security-Policy "${policy}" always;\n`,
);
console.log(
  `Generated CSP for ${hashes.length} static inline bootstrap scripts.`,
);
