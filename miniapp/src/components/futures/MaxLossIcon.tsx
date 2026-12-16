import type { SVGProps } from "react";

/** Maximum-loss metric: three bars whose middle one reaches the floor line. */
export function MaxLossIcon({ strokeWidth = 2, ...props }: SVGProps<SVGSVGElement>) {
  return (
    <svg
      viewBox="0 0 24 24"
      fill="none"
      stroke="currentColor"
      strokeWidth={strokeWidth}
      strokeLinecap="round"
      strokeLinejoin="round"
      aria-hidden="true"
      {...props}
    >
      <path d="M4 15h16" strokeDasharray="2 3" opacity="0.7" />
      <path d="M7 6v7" />
      <path d="M12 6v12" />
      <path d="M17 6v9" />
      <path d="M4 20h16" />
    </svg>
  );
}
