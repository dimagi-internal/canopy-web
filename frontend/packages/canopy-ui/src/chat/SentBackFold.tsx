import type { ReactNode } from "react";
import { ChevronRight } from "lucide-react";

/** A reply the agent wrote again after a check (`replacedReplies`), as ONE line that opens
 *  to the whole of it. The corrected reply is drawn by the caller, in full, further down. */
export function SentBackFold({ children }: { children: ReactNode }) {
  return (
    <details data-testid="sent-back-fold" className="group/sent mr-auto w-full text-sm">
      <summary className="flex w-fit cursor-pointer items-center gap-1.5 rounded px-1.5 py-0.5 text-xs text-muted-foreground hover:bg-muted/60 hover:text-foreground select-none [&::-webkit-details-marker]:hidden">
        <ChevronRight className="h-3 w-3 shrink-0 transition-transform group-open/sent:rotate-90" />
        <span data-testid="sent-back-line">Earlier version of this reply, corrected below</span>
      </summary>
      <div className="mt-1 border-l-2 border-border pl-3">{children}</div>
    </details>
  );
}
