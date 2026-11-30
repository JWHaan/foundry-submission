"use client";

import * as CollapsiblePrimitive from "@radix-ui/react-collapsible";

// Thin shadcn-style wrapper over Radix Collapsible. Used for the accessible table alternative to
// each chart; keyboard operable via the trigger button.
export const Collapsible = CollapsiblePrimitive.Root;
export const CollapsibleTrigger = CollapsiblePrimitive.Trigger;
export const CollapsibleContent = CollapsiblePrimitive.Content;
