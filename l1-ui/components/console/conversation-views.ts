import { Bot, CheckCircle2, Inbox, MessagesSquare, ThumbsDown, Ticket as TicketIcon, UserRound } from "lucide-react";
import type { Session } from "@/lib/api";

export type ViewId = "mine" | "all" | "open" | "ticket" | "answered" | "negative" | "solved";
export const VIEWS: { id: ViewId; label: string; icon: typeof Inbox; match: (s: Session, me: string | null) => boolean }[] = [
  { id: "mine", label: "My chats", icon: UserRound, match: (s, me) => !!me && s.UserID?.toUpperCase() === me },
  { id: "all", label: "All conversations", icon: Inbox, match: () => true },
  { id: "open", label: "Open", icon: MessagesSquare, match: (s) => s.Status !== "resolved" },
  { id: "ticket", label: "Raised a ticket", icon: TicketIcon, match: (s) => !!s.TicketNo },
  { id: "answered", label: "Answered by assistant", icon: Bot, match: (s) => !s.TicketNo },
  { id: "negative", label: "Marked not helpful", icon: ThumbsDown, match: (s) => (s.Negative ?? 0) > 0 },
  { id: "solved", label: "Solved", icon: CheckCircle2, match: (s) => s.Status === "resolved" },
];
