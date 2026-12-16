// Browser side of the live-edit relay: a Yjs provider for BlockNote's collaboration extension.
//
// The server is a blind relay (see carnet/collab.py): it stores opaque Yjs updates in a log, assigns seq numbers and
// fans them out over SSE. This provider keeps a local Y.Doc in sync with that log:
//   - incoming: `hello` (new client id, epoch, saver, empty), then the backlog and live `update`s, `awareness`,
//     `saver`, `reset`, `closed`. Reconnects open a new stream with since = last accepted seq.
//   - outgoing: local doc updates are batched for 50 ms into one Y.mergeUpdates POST; they are sent only on a live
//     stream, and a failed POST is re-queued and sent after reconnect.
// The provider never fills the document itself: when `needsInit` is set the editor calls claimInit() and, if granted,
// fills `fragment` (Task 7). End of backlog (for connect()'s "ready"): 300 ms with no event after hello. Each backlog
// event re-arms the timer, so a long backlog still counts as one burst. SSE heartbeat comments are invisible to
// EventSource, so they cannot be used.
import * as Y from "yjs";
import { Awareness, applyAwarenessUpdate, encodeAwarenessUpdate, removeAwarenessStates } from "y-protocols/awareness";
import { BASE, api, postRaw } from "../api";
import { CollabEvent, SeqTracker, decodeB64, encodeB64, parseEvent } from "./protocol";

export type CollabStatus = "connecting" | "online" | "offline";

export type ProviderEvents = {
  saver: (isSaver: boolean) => void;
  reset: (info: { epoch: number; reason: string }) => void;
  closed: (reason: string) => void;
  status: (status: CollabStatus) => void;
};

/** The Y.XmlFragment name BlockNote's collaboration examples use by default. */
export const FRAGMENT_NAME = "document-store";
const BATCH_MS = 50;
const AWARENESS_MS = 100;
const COMPACT_EVERY = 200;
const BACKLOG_QUIET_MS = 300;
const CONNECT_TIMEOUT_MS = 4000;
const BACKOFF_MIN_MS = 1000;
const BACKOFF_MAX_MS = 15000;
const EVENT_NAMES = ["hello", "update", "awareness", "saver", "reset", "closed"] as const;

type Timer = ReturnType<typeof setTimeout>;
const clear = (t: Timer | null): null => {
  if (t !== null) clearTimeout(t);
  return null;
};

export class SseProvider {
  readonly doc = new Y.Doc();
  readonly awareness: Awareness;
  readonly fragment: Y.XmlFragment;
  /** Epoch of the page's log; a change means the page was reset and the editor must reload. */
  epoch = 0;
  /** This stream's subscriber id (new on every reconnect). */
  clientId = "";
  isSaver = false;
  /** False for read links: local edits are not sent, claimInit() is refused. */
  canWrite: boolean;
  /** The hello said the log is empty: the editor may claimInit() and fill the fragment. */
  needsInit = false;

  private readonly path: string;
  private readonly name: string;
  private es: EventSource | null = null;
  private readonly tracker = new SeqTracker();
  private lastCompact = 0;
  private compacting = false;
  private helloSeen = false;
  private online = false;
  private dead = false;
  private backlogDone = false;
  private backoff = BACKOFF_MIN_MS;
  private connectPromise: Promise<"ready" | "unavailable"> | null = null;
  private resolveReady: ((r: "ready" | "unavailable") => void) | null = null;
  private status: CollabStatus | null = null;
  private pending: Uint8Array[] = [];
  private flushing = false;
  private awLast = 0;
  private unavailableTimer: Timer | null = null;
  private quietTimer: Timer | null = null;
  private reconnectTimer: Timer | null = null;
  private flushTimer: Timer | null = null;
  private awTimer: Timer | null = null;
  private readonly listeners: Record<keyof ProviderEvents, Set<(...args: any[]) => void>> = {
    saver: new Set(), reset: new Set(), closed: new Set(), status: new Set(),
  };

  constructor(pageId: string, opts: { name: string; color: string; canWrite: boolean }) {
    this.path = `/api/collab/${pageId}`;
    this.name = opts.name;
    this.canWrite = opts.canWrite;
    this.fragment = this.doc.getXmlFragment(FRAGMENT_NAME);
    this.awareness = new Awareness(this.doc);
    this.awareness.setLocalStateField("user", { name: opts.name, color: opts.color });
    this.doc.on("update", this.onDocUpdate);
    this.awareness.on("update", this.onAwareness);
  }

  /** Opens the stream. Resolves "ready" once the hello and the backlog have been applied, "unavailable" when the
   *  stream answers an error (404, Markdown page, old server, offline) or no hello comes within 4 s. */
  connect(): Promise<"ready" | "unavailable"> {
    if (this.connectPromise) return this.connectPromise;
    if (this.dead) return Promise.resolve("unavailable");
    this.connectPromise = new Promise((resolve) => { this.resolveReady = resolve; });
    this.unavailableTimer = setTimeout(() => this.stop(), CONNECT_TIMEOUT_MS);
    this.open();
    return this.connectPromise;
  }

  /** Asks to fill the empty page. Only one client is granted; read links and non-empty logs get false. */
  async claimInit(): Promise<boolean> {
    if (!this.canWrite || !this.needsInit || !this.online || !this.clientId) return false;
    try {
      const r = await api.post<{ granted: boolean }>(`${this.path}/init`, {}, { "X-Collab-Client": this.clientId });
      return r?.granted === true;
    } catch {
      return false;
    }
  }

  on<K extends keyof ProviderEvents>(ev: K, fn: ProviderEvents[K]): () => void {
    this.listeners[ev].add(fn);
    return () => { this.listeners[ev].delete(fn); };
  }

  destroy(): void {
    if (!this.dead && this.online && this.clientId) {
      // Tell the other participants this cursor is gone now instead of after the awareness timeout.
      removeAwarenessStates(this.awareness, [this.awareness.clientID], "destroy");
      const bytes = encodeAwarenessUpdate(this.awareness, [this.awareness.clientID]);
      postRaw(`${this.path}/awareness`, bytes, { "X-Collab-Client": this.clientId }).catch(() => undefined);
    }
    this.stop();
    this.doc.off("update", this.onDocUpdate);
    this.awareness.off("update", this.onAwareness);
    this.awareness.destroy();
    this.pending = [];
    for (const set of Object.values(this.listeners)) set.clear();
  }

  // ------------------------------------------------------------------ stream
  private open(): void {
    if (this.dead) return;
    const url = `${BASE}${this.path}?since=${this.tracker.last}&name=${encodeURIComponent(this.name)}`;
    const es = new EventSource(url);
    this.es = es;
    this.setStatus("connecting");
    for (const type of EVENT_NAMES) {
      es.addEventListener(type, (e) => this.onMessage(es, type, (e as MessageEvent).data));
    }
    es.onerror = () => this.onError(es);
  }

  private closeStream(): void {
    if (this.es) {
      this.es.close();
      this.es = null;
    }
  }

  private onError(es: EventSource): void {
    if (es !== this.es || this.dead) return;
    if (!this.helloSeen) {
      this.stop();           // never connected: the page has no live edit here
      return;
    }
    this.scheduleReconnect();
  }

  /** Reopens with since = the last accepted seq. `delay` undefined = the growing backoff. */
  private scheduleReconnect(delay?: number): void {
    if (this.dead || this.reconnectTimer !== null) return;
    this.closeStream();
    this.online = false;
    this.setStatus("offline");
    const wait = delay ?? this.backoff;
    if (delay === undefined) this.backoff = Math.min(this.backoff * 2, BACKOFF_MAX_MS);
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      this.open();
    }, wait);
  }

  /** No more reconnects: the stream ended for good (closed, unavailable or destroyed). */
  private stop(): void {
    this.dead = true;
    this.online = false;
    this.unavailableTimer = clear(this.unavailableTimer);
    this.quietTimer = clear(this.quietTimer);
    this.reconnectTimer = clear(this.reconnectTimer);
    this.flushTimer = clear(this.flushTimer);
    this.awTimer = clear(this.awTimer);
    this.closeStream();
    this.setStatus("offline");
    const r = this.resolveReady;
    this.resolveReady = null;
    r?.("unavailable");
  }

  private onMessage(es: EventSource, type: string, raw: string): void {
    if (es !== this.es || this.dead) return;
    const ev: CollabEvent | null = parseEvent(type, raw);
    if (!ev) return;
    const d = ev.data;
    switch (ev.type) {
      case "hello":
        this.onHello(d);
        return;
      case "update":
        this.armQuiet();
        if (this.tracker.accept(d.seq)) {
          try {
            Y.applyUpdate(this.doc, decodeB64(d.data), this);
          } catch {
            // undecodable bytes: skipped, the seq is still consumed
          }
          this.maybeCompact();
        }
        return;
      case "awareness":
        this.armQuiet();
        try {
          applyAwarenessUpdate(this.awareness, decodeB64(d.data), this);
        } catch {
          // skipped
        }
        return;
      case "saver":
        this.armQuiet();
        this.setSaver(!!d.client && d.client === this.clientId);
        return;
      case "reset":
        this.armQuiet();
        this.onReset(d.epoch, d.reason);
        return;
      case "closed":
        this.closeWith(d.reason);
        return;
    }
  }

  private onHello(d: { client: string; epoch: number; saver: string | null; empty: boolean }): void {
    if (this.helloSeen && d.epoch !== this.epoch) {
      // The page was reset while we were away: the backlog this stream would replay is from the old log.
      this.epoch = d.epoch;
      this.tracker.last = 0;
      this.lastCompact = 0;
      this.pending = [];
      this.emit("reset", { epoch: d.epoch, reason: "reconnect" });
      this.clientId = d.client;
      this.scheduleReconnect(0);
      return;
    }
    this.helloSeen = true;
    this.unavailableTimer = clear(this.unavailableTimer);
    this.backoff = BACKOFF_MIN_MS;
    this.epoch = d.epoch;
    this.clientId = d.client;
    this.needsInit = d.empty;
    this.online = true;
    this.backlogDone = false;
    this.setSaver(!!d.saver && d.saver === d.client);
    this.setStatus("online");
    this.armQuiet();
    void this.sendAwareness();
    void this.flush();
  }

  private onReset(epoch: number, reason: string): void {
    this.epoch = epoch;
    this.tracker.last = 0;
    this.lastCompact = 0;
    this.pending = [];       // edits made against the old log are not sent into the new one
    this.emit("reset", { epoch, reason });
  }

  private closeWith(reason: string): void {
    this.emit("closed", reason);
    this.stop();
  }

  private armQuiet(): void {
    if (this.backlogDone) return;
    this.quietTimer = clear(this.quietTimer);
    this.quietTimer = setTimeout(() => {
      this.quietTimer = null;
      this.backlogDone = true;
      const r = this.resolveReady;
      this.resolveReady = null;
      r?.("ready");
    }, BACKLOG_QUIET_MS);
  }

  private setSaver(isSaver: boolean): void {
    if (this.isSaver === isSaver) return;
    this.isSaver = isSaver;
    this.emit("saver", isSaver);
  }

  private setStatus(status: CollabStatus): void {
    if (this.status === status) return;
    this.status = status;
    this.emit("status", status);
  }

  private emit<K extends keyof ProviderEvents>(ev: K, ...args: Parameters<ProviderEvents[K]>): void {
    for (const fn of [...this.listeners[ev]]) fn(...args);
  }

  // ------------------------------------------------------------------ outgoing edits
  private readonly onDocUpdate = (update: Uint8Array, origin: unknown): void => {
    if (origin === this || this.dead || !this.canWrite) return;
    this.pending.push(update);
    if (this.flushTimer === null) {
      this.flushTimer = setTimeout(() => {
        this.flushTimer = null;
        void this.flush();
      }, BATCH_MS);
    }
  };

  /** Sends the queued edits, one POST at a time, in order. Nothing is sent while the stream is down. */
  private async flush(): Promise<void> {
    if (this.flushing) return;
    this.flushing = true;
    try {
      while (this.online && !this.dead && this.pending.length > 0) {
        const batch = this.pending;
        this.pending = [];
        const update = batch.length === 1 ? batch[0] : Y.mergeUpdates(batch);
        if (!(await this.postUpdate(update))) {
          this.pending.unshift(update);   // kept for the next stream
          break;
        }
      }
    } finally {
      this.flushing = false;
    }
  }

  /** true = sent, or dropped on purpose; false = not delivered, keep it for after the reconnect. */
  private async postUpdate(update: Uint8Array): Promise<boolean> {
    let res: Response;
    try {
      res = await postRaw(`${this.path}/update`, update,
        { "X-Collab-Client": this.clientId, "X-Carnet-Collab": String(this.epoch) });
    } catch {
      this.scheduleReconnect(0);
      return false;
    }
    if (res.ok) return true;
    if (res.status === 409) {
      const body = await res.json().catch(() => ({}));
      this.pending = [];
      this.emit("reset", { epoch: typeof body?.epoch === "number" ? body.epoch : this.epoch, reason: "stale" });
      return true;
    }
    if (res.status === 403) {
      this.canWrite = false;
      this.pending = [];
      return true;
    }
    if (res.status === 413) {
      this.pending = [];
      this.closeWith("too_large");
      return true;
    }
    this.scheduleReconnect(0);   // 404 (subscriber gone) or a server error: resend on the new stream
    return false;
  }

  /** Awareness (cursors, names) is throttled to one message per 100 ms and never stored by the server. */
  private readonly onAwareness = (_changes: unknown, origin: unknown): void => {
    if (origin === this || this.dead || this.awTimer !== null) return;
    const wait = Math.max(0, this.awLast + AWARENESS_MS - Date.now());
    this.awTimer = setTimeout(() => {
      this.awTimer = null;
      this.awLast = Date.now();
      void this.sendAwareness();
    }, wait);
  };

  private async sendAwareness(): Promise<void> {
    if (!this.online || this.dead || !this.clientId) return;
    const bytes = encodeAwarenessUpdate(this.awareness, [this.awareness.clientID]);
    try {
      const res = await postRaw(`${this.path}/awareness`, bytes, { "X-Collab-Client": this.clientId });
      if (res.status === 404) this.scheduleReconnect(0);
    } catch {
      // no answer: the next change or the next stream sends it again
    }
  }

  /** The saver folds the log into one state when it has grown by COMPACT_EVERY entries. */
  private maybeCompact(): void {
    const upto = this.tracker.last;
    if (!this.isSaver || this.compacting || this.dead || upto - this.lastCompact <= COMPACT_EVERY) return;
    this.compacting = true;
    const state = Y.encodeStateAsUpdate(this.doc);
    postRaw(`${this.path}/compact?upto=${upto}`, state,
      { "X-Collab-Client": this.clientId, "X-Carnet-Collab": String(this.epoch) })
      .then((res) => {
        if (res.status === 204) this.lastCompact = upto;
        else if (res.status === 404) this.scheduleReconnect(0);
      })
      .catch(() => undefined)
      .finally(() => { this.compacting = false; });
  }
}
