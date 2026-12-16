import { readFileSync } from "node:fs";
import path from "node:path";

import { describe, expect, it } from "vitest";

/**
 * Deploys that "look like nothing changed".
 *
 * The HTML is the only unhashed URL: it is what names the current `index-<hash>.js` /
 * `styles-<hash>.css`. Without an explicit Cache-Control, Telegram's WebView applies heuristic
 * caching and keeps serving the previous document, so a shipped colour/layout change never
 * reaches the device even though the server is correct.
 *
 * Pinned here: the document must revalidate, hashed assets stay immutable.
 */
const nginx = readFileSync(
  path.resolve(__dirname, "../../../ops/teopard-miniapp.nginx"),
  "utf8",
);

describe("miniapp nginx cache policy", () => {
  it("never lets a WebView cache the HTML shell", () => {
    expect(nginx).toContain('add_header Cache-Control "no-cache, must-revalidate" always;');
  });

  it("keeps hashed bundles cacheable without nginx adding a second header", () => {
    // The Bun server already sends `public, max-age=31536000, immutable` for /assets/. nginx
    // must NOT add another Cache-Control there (that produced two conflicting header fields).
    const assetsBlock = nginx.slice(
      nginx.indexOf("location /assets/"),
      nginx.indexOf("location /api/"),
    );
    expect(assetsBlock).not.toContain("add_header Cache-Control");
  });

  it("keeps the HTML and asset policies on different locations", () => {
    const assetsAt = nginx.indexOf("location /assets/");
    const rootAt = nginx.lastIndexOf("location / {");
    expect(assetsAt).toBeGreaterThan(-1);
    expect(rootAt).toBeGreaterThan(assetsAt);
    const rootBlock = nginx.slice(rootAt);
    expect(rootBlock).toContain("no-cache");
    // Compare the actual directive, not the explanatory comment that mentions "immutable".
    expect(rootBlock).not.toContain('add_header Cache-Control "public, max-age=31536000');
  });

  /**
   * nginx stops inheriting server-level `add_header` the moment a location block declares one
   * of its own. Adding Cache-Control to `location /` therefore DELETED the CSP, HSTS,
   * Referrer-Policy and Permissions-Policy from every HTML response (CSP frame-ancestors is
   * what keeps the Mini App frameable only by Telegram). The headers must be repeated.
   */
  it("repeats every server-level security header inside the HTML location", () => {
    const rootBlock = nginx.slice(nginx.lastIndexOf("location / {"));
    for (const header of [
      "Strict-Transport-Security",
      "X-Content-Type-Options",
      "Content-Security-Policy",
      "Referrer-Policy",
      "Permissions-Policy",
    ]) {
      expect(rootBlock, `${header} was dropped from the HTML response`).toContain(header);
    }
  });

  it("still frames only for Telegram", () => {
    const rootBlock = nginx.slice(nginx.lastIndexOf("location / {"));
    expect(rootBlock).toContain("frame-ancestors https://web.telegram.org");
  });

  it("still refuses secret files", () => {
    expect(nginx).toContain("location ~ /\\.(?!well-known)");
    expect(nginx).toContain("deny all;");
  });

  it("still frames only for Telegram", () => {
    expect(nginx).toContain("frame-ancestors https://web.telegram.org");
  });
});
