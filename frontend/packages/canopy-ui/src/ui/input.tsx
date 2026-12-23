import * as React from "react"
import { Input as InputPrimitive } from "@base-ui/react/input"

import { cn } from "../lib/cn"

function Input({ className, type, ...props }: React.ComponentProps<"input">) {
  return (
    <InputPrimitive
      type={type}
      data-slot="input"
      className={cn(
        // The same box `tokens/controls.css` gives a plain <input>, spelled out for an app that
        // does not import it. 44px and 16px text on a phone (a smaller size makes it zoom).
        "h-11 w-full min-w-0 px-2.5 py-1 file:inline-flex file:h-6 file:border-0 file:bg-transparent file:text-sm file:font-medium file:text-foreground sm:h-8",
        "rounded-md border border-input bg-background text-base text-foreground outline-none placeholder:text-muted-foreground focus-visible:border-primary focus-visible:ring-2 focus-visible:ring-ring disabled:pointer-events-none disabled:cursor-not-allowed disabled:opacity-50 aria-invalid:border-destructive sm:text-[0.8125rem]",
        className
      )}
      {...props}
    />
  )
}

export { Input }
