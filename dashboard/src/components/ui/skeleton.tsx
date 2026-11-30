import { cn } from "@/lib/utils";

/** Reserved-size placeholder so content does not shift when data arrives. */
export function Skeleton({ className, ...props }: React.HTMLAttributes<HTMLDivElement>) {
  return <div aria-hidden="true" className={cn("rounded-control bg-accent", className)} {...props} />;
}
