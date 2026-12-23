import { Button } from 'canopy-ui/ui';
import { openSlackThread, slackLabel } from "@/lib/slackLinks";
import type { SlackThread } from "./SlackThreadMenuItems";

/** Header chip beside "Connected": this session lives in a Slack thread; click to open it in Slack. */
export function SlackThreadChip({ thread }: { thread: SlackThread }) {
  return (
    <Button variant="outline" size="xs" className="rounded-full" data-testid="slack-thread-chip"
      title="Open this session's Slack thread"
      onClick={() => openSlackThread(thread)}
    >
      Slack · {slackLabel(thread)}
    </Button>
  );
}
