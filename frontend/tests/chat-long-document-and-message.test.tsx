import { fireEvent, render, screen } from "@testing-library/react";
import { ChatInput, MAX_MESSAGE_LENGTH } from "@/components/chat/chat-input";
import { chatRejectionMessage, uploadChatDocument } from "@/lib/chat-api";

jest.mock("next-auth/react", () => ({ getSession: jest.fn(), signOut: jest.fn() }));
jest.mock("@/lib/incidents", () => ({
  reportIncident: jest.fn(),
  incidentReason: jest.fn(),
}));

describe("message length", () => {
  it("blocks sending above the server limit and says why", () => {
    const send = jest.fn();
    render(<ChatInput onSend={send} />);
    const input = screen.getByRole("textbox");
    fireEvent.change(input, { target: { value: "a".repeat(MAX_MESSAGE_LENGTH + 1) } });
    expect(screen.getByRole("alert")).toHaveTextContent("Message trop long");
    expect(screen.getByLabelText("Envoyer le message")).toBeDisabled();
    fireEvent.keyDown(input, { key: "Enter", code: "Enter" });
    expect(send).not.toHaveBeenCalled();
  });

  it("shows a counter near the limit and still sends at exactly the limit", () => {
    const send = jest.fn();
    render(<ChatInput onSend={send} />);
    const input = screen.getByRole("textbox");
    fireEvent.change(input, { target: { value: "a".repeat(MAX_MESSAGE_LENGTH) } });
    expect(screen.queryByRole("alert")).not.toBeInTheDocument();
    expect(screen.getByText(/5\s000 \/ 5\s000 caractères/)).toBeInTheDocument();
    fireEvent.keyDown(input, { key: "Enter", code: "Enter" });
    expect(send).toHaveBeenCalledTimes(1);
  });

  it("shows no counter for a normal question", () => {
    render(<ChatInput onSend={jest.fn()} />);
    fireEvent.change(screen.getByRole("textbox"), { target: { value: "Durée du préavis ?" } });
    expect(screen.queryByText(/caractères/)).not.toBeInTheDocument();
  });

  it("explains a server refusal instead of a generic error", () => {
    const tooLong = { detail: [{ loc: ["body", "message"], type: "string_too_long" }] };
    expect(chatRejectionMessage(422, tooLong)).toMatch(/5 000 caractères/);
    expect(chatRejectionMessage(422, { detail: [{ loc: ["body", "x"], type: "uuid_parsing" }] })).toMatch(/Rechargez la page/);
    expect(chatRejectionMessage(403, { detail: "Quota atteint" })).toBe("Quota atteint");
  });
});

describe("document reading wait", () => {
  it("shows what is happening while a document is being read", () => {
    render(<ChatInput onSend={jest.fn()} disabled busyLabel="Lecture du document…" />);
    expect(screen.getByRole("status")).toHaveTextContent("Lecture du document…");
  });

  it("waits for a document that takes longer than 30 s to read", async () => {
    jest.useFakeTimers();
    try {
      const reference = { document_id: "d", extraction_id: "e", name: "accord.pdf" };
      global.fetch = jest.fn(
        (_url, init: RequestInit) =>
          new Promise<Response>((resolve, reject) => {
            init.signal?.addEventListener("abort", () =>
              reject(Object.assign(new Error("aborted"), { name: "AbortError" }))
            );
            setTimeout(
              () =>
                resolve({ ok: true, status: 201, json: async () => reference } as Response),
              60_000
            );
          })
      ) as jest.Mock;
      const upload = uploadChatDocument("c", new File(["x"], "accord.pdf"), "token");
      await jest.advanceTimersByTimeAsync(60_000);
      await expect(upload).resolves.toEqual(reference);
    } finally {
      jest.useRealTimers();
    }
  });
});
