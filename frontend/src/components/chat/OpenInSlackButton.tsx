import { Button } from "canopy-ui/ui";
import { openSlackThread, slackLabel } from "@/lib/slackLinks";
import type { SlackThread } from "./SlackThreadMenuItems";

/** On a session that lives in a Slack thread (its composer, its Supervisor card):
 *  go to that thread in Slack. Absent when canopy holds no link to it. */
export function OpenInSlackButton({ thread }: { thread: SlackThread }) {
  if (!thread.app_url && !thread.url) return null;
  return (
    <Button
      type="button"
      variant="outline"
      size="sm"
      data-testid="open-in-slack"
      aria-label="Open in Slack"
      title={`Open this session's Slack thread (${slackLabel(thread)})`}
      onClick={() => openSlackThread(thread)}
    >
      {/* Just "Slack" on a phone, where it shares its row with several others. */}
      <span><span className="hidden sm:inline">Open in </span>Slack</span>
    </Button>
  );
}
