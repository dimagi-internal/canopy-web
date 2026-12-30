import type { ReactNode } from "react";
import { ChevronRight } from "lucide-react";

/** A reply the agent wrote again after a check (`replacedReplies`), as ONE line that opens
 *  to the whole of it. `only` is what the corrected reply, drawn in full further down, does
 *  not say: in plain sight, never behind the line. */
export function SentBackFold({ only, children }: { only: ReactNode[]; children: ReactNode }) {
  return (
    <div className="mr-auto w-full text-sm">
      <details data-testid="sent-back-fold" className="group/sent">
        <summary className="flex w-fit cursor-pointer items-center gap-1.5 rounded px-1.5 py-0.5 text-xs text-muted-foreground hover:bg-muted/60 hover:text-foreground select-none [&::-webkit-details-marker]:hidden">
          <ChevronRight className="h-3 w-3 shrink-0 transition-transform group-open/sent:rotate-90" />
          <span data-testid="sent-back-line">Earlier version of this reply, corrected below</span>
        </summary>
        <div className="mt-1 border-l-2 border-border pl-3">{children}</div>
      </details>
      {only.length > 0 && (
        <div data-testid="sent-back-only" className="mt-1 px-1.5 text-foreground-secondary">
          <span className="text-xs text-muted-foreground">Only in the earlier version:</span>
          {only.map((sentence, i) => <div key={i}>{sentence}</div>)}
        </div>
      )}
    </div>
  );
}
