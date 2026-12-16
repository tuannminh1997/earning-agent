import { readFileSync } from "node:fs";
import path from "node:path";

import { describe, expect, it } from "vitest";

/**
 * Predictions chat must not re-pin itself to the bottom while the user scrolls.
 *
 * The shell resizes to the visual viewport (so the composer rides the keyboard). It used to
 * listen to BOTH `resize` and `scroll` and call scroll-to-bottom on each event — the `scroll`
 * event also fires for the user's own gesture, so swiping past the end of the chat snapped it
 * back (the reported "jitter"). Only `resize` may trigger the re-scroll.
 */
const source = readFileSync(
  path.resolve(__dirname, "../components/futures/PredictionsPage.tsx"),
  "utf8",
);

describe("predictions chat scroll behaviour", () => {
  it("listens to viewport resize but NOT to viewport scroll for re-pinning", () => {
    expect(source).toContain('viewport.addEventListener("resize", sync)');
    expect(source).not.toContain('viewport.addEventListener("scroll", sync)');
    expect(source).not.toContain('viewport.removeEventListener("scroll", sync)');
  });

  it("still keeps the newest message in view when messages arrive", () => {
    expect(source).toContain("scrollToLatest");
    expect(source).toMatch(/\[messages, scrollToLatest\]/);
  });

  it("hands the height back to CSS when the keyboard closes", () => {
    // A stale pixel height made the layout jump on the next focus.
    expect(source).toContain("keyboardOpen");
    expect(source).toContain('shell.style.height = ""');
    expect(source).toContain('shell.style.transform = ""');
  });

  it("pins the newest message when the composer is tapped (mobile included)", () => {
    // A single scrollTop lands at the pre-keyboard maximum; the page re-pins during the slide and
    // uses the end sentinel for webviews where the container scroll is unreliable.
    expect(source).toContain("onFocus={pinToLatest}");
    expect(source).toContain("onTouchStart={pinToLatest}");
    expect(source).toContain("bottomRef");
    expect(source).toContain("pinToLatest");
  });
});
