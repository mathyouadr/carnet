// Pure decisions of the AI menu (no React, no DOM: also run by `node --test`).

export const AI_HISTORY_MESSAGES = 6;      // messages sent back to the server (it keeps 8)
const HISTORY_CHARS = 4000;
export const SELECTION_LIMIT = 20000;      // same limit as the server (carnet/ai.py)

/** The conversation sent with a follow-up: the newest messages, clipped, so the request stays small. */
export function historyFor(history: { role: "user" | "assistant"; content: string }[]) {
  return history.slice(-AI_HISTORY_MESSAGES).map((m) => ({ role: m.role, content: m.content.slice(0, HISTORY_CHARS) }));
}

/** What the conversation shows for a request: the user's own words (a custom request is just its prompt). */
export function askedText(command: string, prompt: string, label: string): string {
  if (command === "custom") return prompt;
  return prompt ? `${label}: ${prompt}` : label;
}

/** A rewrite is applied only when the answer is complete and the text is still the one it was asked about. */
export function canReplace(s: { rewrite: boolean; partial: boolean; stale: boolean }): boolean {
  return s.rewrite && !s.partial && !s.stale;
}

/** Stop clicked during a request: the answer is partial only when the stream itself was cut. Once the stream has
 *  ended (the rewrite is still being worked out), the answer is complete. */
export function stopOutcome(streamEnded: boolean, answer: string): { partial: boolean; phase: "done" | "choose" } {
  return { partial: !streamEnded && !!answer, phase: answer ? "done" : "choose" };
}

/** Runs one call at a time: a call made while another one runs is dropped (resolves false). For double sends,
 *  where a state flag would still read "idle" in the same tick. */
export function singleFlight() {
  let busy = false;
  return {
    async run(fn: () => Promise<unknown>): Promise<boolean> {
      if (busy) return false;
      busy = true;
      try {
        await fn();
        return true;
      } finally {
        busy = false;
      }
    },
  };
}

/** Identity of the blocks an answer is about: ids and content (a count would miss edits). */
export function fingerprint(blocks: any[]): string {
  return JSON.stringify(blocks);
}

/** Space typed on a virtual keyboard (Android: keydown reports "Unidentified", the input carries the space). */
export function isSpaceInput(data: string | null | undefined, inputType: string): boolean {
  return data === " " && inputType === "insertText";
}

/** Rewrites over the limit are refused by the server: the selection must never be clipped. */
export function selectionTooLong(markdown: string): boolean {
  return markdown.length > SELECTION_LIMIT;
}
