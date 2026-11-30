import * as React from "react";
import { cva, type VariantProps } from "class-variance-authority";

import { cn } from "@/lib/utils";

const badgeVariants = cva(
  "inline-flex items-center gap-1.5 rounded-full border px-2.5 py-0.5 text-[11px] font-medium uppercase tracking-[0.08em] whitespace-nowrap",
  {
    variants: {
      tone: {
        ok: "border-tone-ok/40 text-tone-ok",
        caution: "border-tone-caution/40 text-tone-caution",
        alert: "border-tone-alert/50 text-tone-alert",
        neutral: "border-border text-tone-neutral",
        plain: "border-border text-foreground",
      },
    },
    defaultVariants: { tone: "neutral" },
  },
);

export interface BadgeProps extends React.HTMLAttributes<HTMLSpanElement>, VariantProps<typeof badgeVariants> {}

export function Badge({ className, tone, ...props }: BadgeProps) {
  return <span className={cn(badgeVariants({ tone }), className)} {...props} />;
}
