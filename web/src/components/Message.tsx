import type { AgentResponse } from "../types";
import { Evidence } from "./Evidence";

export type ChatMessage =
  | { role: "user"; text: string }
  | { role: "assistant"; response: AgentResponse };

/** An answer as plain text. Line breaks are kept; nothing is rendered as HTML. */
function AnswerText({ text }: { text: string }) {
  return (
    <div className="answer">
      {text.split("\n").map((line, index) => (
        <p key={index}>{line || "\u00a0"}</p>
      ))}
    </div>
  );
}

export function Message({ message }: { message: ChatMessage }) {
  if (message.role === "user")
    return (
      <div className="message user">
        <p>{message.text}</p>
      </div>
    );
  const { response } = message;
  const tickets = (response.review?.results ?? []).filter((result) => result.ticket_key);
  return (
    <div className="message assistant">
      {response.answer && <AnswerText text={response.answer} />}
      {response.status === "waiting_for_input" && response.clarification && (
        <p className="question">{response.clarification.question}</p>
      )}
      {response.status === "denied" && !response.answer && (
        <p className="warning">Access was denied for this request.</p>
      )}
      {["failed", "rejected"].includes(response.status) && !response.answer && (
        <p className="error">The request could not be completed.</p>
      )}
      {tickets.map((result) => (
        <p key={result.proposal_id} className="success">
          Ticket <strong>{result.ticket_key}</strong> raised for {result.proposal_id}, assigned
          to {result.assignee ?? "the approver"}.
        </p>
      ))}
      <Evidence response={response} />
    </div>
  );
}
