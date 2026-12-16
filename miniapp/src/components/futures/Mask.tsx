/**
 * Five asterisks shown instead of a hidden number, softened to sit inside the
 * design: sans instead of the mono numerals, wide tracking and a muted white.
 * Font size and weight are inherited from the number it replaces, so one
 * component fits the headline, the stat cards and the list rows alike.
 */
export function Mask() {
  return (
    <span aria-hidden className="select-none font-sans tracking-[0.22em] text-subtle-foreground">
      *****
    </span>
  );
}
