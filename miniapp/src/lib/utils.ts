import { clsx, type ClassValue } from "clsx";
import { extendTailwindMerge } from "tailwind-merge";

/**
 * `cn` merges Tailwind classes, but the stock merge table does not know our custom utilities.
 *
 * `bg-gradient-card` / `bg-gradient-brand` / `bg-gradient-hero` paint a background-IMAGE, yet
 * tailwind-merge classified them as a background-COLOUR (`bg-*`). Every `bg-card bg-gradient-card`
 * pair therefore collapsed to `bg-gradient-card` alone, silently dropping the solid fill: the
 * panel kept only a translucent-looking gradient and the page showed straight through it. That is
 * the bug behind "cái nền của popup vẫn trong suốt". Registering the three utilities in the
 * `bg-image` group makes them coexist with the colour class that has to stay underneath them.
 */
const twMerge = extendTailwindMerge({
  extend: {
    classGroups: {
      "bg-image": ["bg-gradient-card", "bg-gradient-brand", "bg-gradient-hero"],
    },
  },
});

export function cn(...inputs: ClassValue[]) {
  return twMerge(clsx(inputs));
}
