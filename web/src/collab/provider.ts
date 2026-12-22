// Browser side of the live-edit relay: a Yjs provider for BlockNote's collaboration extension.
//
// The server is a blind relay (see carnet/collab.py): it stores opaque Yjs updates in a log, assigns seq numbers and
// fans them out over SSE. This provider keeps a local Y.Doc in sync with that log:
//   - incoming: `hello` (new client id, epoch, saver, empty), then the backlog and live `update`s, `awareness`,
//     `saver`, `reset`, `closed`. Reconnects open a new stream with since = last accepted seq.
//   - outgoing: local doc updates are batched for 50 ms into one Y.mergeUpdates POST; they are sent only on a live
//     stream. A 5xx retries that POST with backoff; a network error or 404 reconnects (backoff, see ReconnectPolicy).
// The provider never fills the document itself: when `needsInit` is set the editor calls claimInit() and, if granted,
// fills `fragment` (Task 7). End of backlog (for connect()'s "ready"): 300 ms with no event after hello. Each backlog
// event re-arms the timer, so a long backlog still counts as one burst. SSE heartbeat comments are invisible to
// EventSource, so they cannot be used.
import * as Y from "yjs";
import { Awareness, applyAwarenessUpdate, encodeAwarenessUpdate, removeAwarenessStates } from "y-protocols/awareness";
import { BASE, api, postRaw } from "../api";
import { keepaliveFits } from "../keepalive";
import { limitName } from "./identity";
import {
  type CollabEvent, ReconnectPolicy, ResetGate, SeqTracker, applySequenced, decodeB64, parseEvent,
} from "./protocol";

export type CollabStatus = "connecting" | "online" | "offline";

export type ProviderEvents = {
  saver: (isSaver: boolean) => void;
  reset: (info: { epoch: number; reason: string }) => void;
  closed: (reason: string) => void;
  status: (status: CollabStatus) => void;
  /** The server refused a write (read link, or the link was downgraded): this client is read-only from now on. */
  readonly: () => void;
};

/** The Y.XmlFragment name BlockNote's collaboration examples use by default. */
export const FRAGMENT_NAME = "document-store";
const BATCH_MS = 50;
const AWARENESS_MS = 100;
const COMPACT_EVERY = 200;
const BACKLOG_QUIET_MS = 300;
const CONNECT_TIMEOUT_MS = 4000;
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
  private initClaim: Promise<boolean> | null = null;
  private readonly policy = new ReconnectPolicy();
  private readonly gate = new ResetGate();
  private lastCompact = 0;
  private compacting = false;
  private helloSeen = false;
  private online = false;
  private dead = false;
  private backlogDone = false;
  private connectPromise: Promise<"ready" | "unavailable"> | null = null;
  private resolveReady: ((r: "ready" | "unavailable") => void) | null = null;
  private status: CollabStatus | null = null;
  private pending: Uint8Array[] = [];
  private flushing = false;
  private awLast = 0;
  private unavailableTimer: Timer | null = null;
  private quietTimer: Timer | null = null;
  private reconnectTimer: Timer | null = null;
  private retryTimer: Timer | null = null;
  private flushTimer: Timer | null = null;
  private awTimer: Timer | null = null;
  private readonly listeners: Record<keyof ProviderEvents, Set<(...args: any[]) => void>> = {
    saver: new Set(), reset: new Set(), closed: new Set(), status: new Set(), readonly: new Set(),
  };

  constructor(pageId: string, opts: { name: string; color: string; canWrite: boolean }) {
    this.path = `/api/collab/${pageId}`;
    this.name = limitName(opts.name);
    this.canWrite = opts.canWrite;
    this.fragment = this.doc.getXmlFragment(FRAGMENT_NAME);
    this.awareness = new Awareness(this.doc);
    this.awareness.setLocalStateField("user", { name: opts.name, color: opts.color });
    this.awareness.setLocalStateField("canWrite", opts.canWrite);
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

  /** Asks to fill the empty page. Only one client is granted; read links and non-empty logs get false.
   *  Memoised: the request is sent once per provider, and every call gets its answer (React StrictMode runs the
   *  editor's effect twice; the second run must not be told "not granted" for the grant of the first). */
  claimInit(): Promise<boolean> {
    if (this.initClaim) return this.initClaim;
    if (!this.canWrite || !this.needsInit || !this.online || !this.clientId) return Promise.resolve(false);
    const claim = this.sendInit().then((granted) => {
      // no answer (network error, stale subscriber): not cached, the next call asks again
      if (granted === null) {
        if (this.initClaim === claim) this.initClaim = null;
        return false;
      }
      return granted;
    });
    this.initClaim = claim;
    return claim;
  }

  /** The server's answer (true = granted, false = refused) or null when there was none. */
  private async sendInit(): Promise<boolean | null> {
    try {
      // an empty body: the server's /init route does not read one, and an unread JSON body would corrupt the next request
      const res = await postRaw(`${this.path}/init`, new Uint8Array(0), { "X-Collab-Client": this.clientId });
      if (res.status === 403) return false;          // read link: a real answer, never a grant
      if (!res.ok) return null;                       // 404 (subscriber gone) or 5xx: ask again later
      const r = await res.json().catch(() => null);
      return typeof r?.granted === "boolean" ? r.granted : null;
    } catch {
      return null;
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
    // A blip before the first hello is retried with the same backoff. The connect timeout still ends the attempt
    // when no hello comes in time (the page then has no live edit), so a retry never outlives that wait.
    this.scheduleReconnect(this.policy.failure("network"));
    this.scheduleReconnect(this.policy.failure("network"));
  }

  /** Reopens with since = the last accepted seq, after `delay` ms. */
  private scheduleReconnect(delay: number): void {
    if (this.dead || this.reconnectTimer !== null) return;
    this.closeStream();
    this.online = false;
    this.setStatus("offline");
    this.reconnectTimer = setTimeout(() => {
      this.reconnectTimer = null;
      this.open();
    }, delay);
  }

  /** No more reconnects: the stream ended for good (closed, unavailable, corrupt or destroyed). */
  private stop(): void {
    this.dead = true;
    this.online = false;
    this.unavailableTimer = clear(this.unavailableTimer);
    this.quietTimer = clear(this.quietTimer);
    this.reconnectTimer = clear(this.reconnectTimer);
    this.retryTimer = clear(this.retryTimer);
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
      case "update": {
        this.armQuiet();
        const r = applySequenced(this.tracker, d.seq,
          () => Y.applyUpdate(this.doc, decodeB64(d.data), this));
        if (r === "corrupt") {
          this.onCorrupt(d.seq);
          return;
        }
        if (r === "applied") this.maybeCompact();
        return;
      }
      case "awareness":
        this.armQuiet();
        try {
          applyAwarenessUpdate(this.awareness, decodeB64(d.data), this);
        } catch {
          // an undecodable cursor message is dropped; cursors are not document content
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
      if (this.gate.onReset(d.epoch)) this.emit("reset", { epoch: d.epoch, reason: "reconnect" });
      this.clientId = d.client;
      this.scheduleReconnect(0);
      return;
    }
    this.helloSeen = true;
    this.unavailableTimer = clear(this.unavailableTimer);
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
    if (this.gate.onReset(epoch)) this.emit("reset", { epoch, reason });
  }

  /** An update that cannot be applied means this doc has diverged from the log: stop here, the editor reloads. */
  private onCorrupt(seq: number): void {
    console.warn(`collab: update ${seq} of ${this.path} cannot be applied; the page must be reloaded`);
    this.emit("reset", { epoch: this.epoch, reason: "corrupt" });
    this.stop();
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
      this.policy.settled();
      const r = this.resolveReady;
      this.resolveReady = null;
      r?.("ready");
    }, BACKLOG_QUIET_MS);
  }

  /** A downgrade (403 on a write): no more edits from here, and the presence row says "reading" for this client. */
  private setWritable(canWrite: boolean): void {
    if (this.canWrite === canWrite) return;
    this.canWrite = canWrite;
    this.awareness.setLocalStateField("canWrite", canWrite);
    if (!canWrite) this.emit("readonly");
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
    if (origin === this || this.dead || !this.canWrite || this.gate.blocked) return;
    this.pending.push(update);
    if (this.flushTimer === null) {
      this.flushTimer = setTimeout(() => {
        this.flushTimer = null;
        void this.flush();
      }, BATCH_MS);
    }
  };

  /** Sends the queued edits at once, with keepalive so the browser finishes them while the page unloads.
   *  Best effort: a body over the keepalive limit (64 KB) would be refused, so it goes as a normal request instead
   *  (it is kept queued until that request is sent). */
  flushNow(): void {
    if (!this.online || this.dead || !this.canWrite || this.gate.blocked || this.pending.length === 0) return;
    const update = this.pending.length === 1 ? this.pending[0] : Y.mergeUpdates(this.pending);
    this.pending = [];
    if (!keepaliveFits(update)) {
      this.pending = [update];
      void this.flush();
      return;
    }
    fetch(BASE + `${this.path}/update`, {
      method: "POST", body: update as BodyInit, keepalive: true, credentials: "same-origin",
      headers: { "Content-Type": "application/octet-stream", "X-Collab-Client": this.clientId, "X-Carnet-Collab": String(this.epoch) },
    }).catch(() => undefined);
  }

  /** Sends the queued edits, one POST at a time, in order. Nothing is sent while the stream is down or blocked. */
  private async flush(): Promise<void> {
    if (this.flushing) return;
    this.flushing = true;
    try {
      while (this.online && !this.dead && !this.gate.blocked && this.pending.length > 0) {
        const batch = this.pending;
        this.pending = [];
        const update = batch.length === 1 ? batch[0] : Y.mergeUpdates(batch);
        if (!(await this.postUpdate(update))) {
          this.pending.unshift(update);   // kept: sent again on the retry or the next stream
          break;
        }
      }
    } finally {
      this.flushing = false;
    }
  }

  /** true = sent, or dropped on purpose; false = not delivered, keep it (a retry or a reconnect is scheduled). */
  private async postUpdate(update: Uint8Array): Promise<boolean> {
    let res: Response;
    try {
      res = await postRaw(`${this.path}/update`, update,
        { "X-Collab-Client": this.clientId, "X-Carnet-Collab": String(this.epoch) });
    } catch {
      this.scheduleReconnect(this.policy.failure("network"));
      return false;
    }
    if (res.ok) {
      this.policy.success();
      return true;
    }
    if (res.status === 409) {
      // The page was reset elsewhere. Stop sending until the reset arrives; announce it once.
      const body = await res.json().catch(() => ({}));
      this.pending = [];
      const epoch = typeof body?.epoch === "number" ? body.epoch : this.epoch;
      if (this.gate.onStale(epoch)) this.emit("reset", { epoch, reason: "stale" });
      return true;
    }
    if (res.status === 403) {
      this.setWritable(false);
      this.pending = [];
      return true;
    }
    if (res.status === 413) {
      this.pending = [];
      this.closeWith("too_large");
      return true;
    }
    if (res.status === 404) {
      // the subscriber is gone: reconnect and send the update on the new stream
      this.scheduleReconnect(this.policy.failure("notfound"));
      return false;
    }
    // server error: retry this POST on the same stream, after a backoff
    if (this.retryTimer === null) {
      this.retryTimer = setTimeout(() => {
        this.retryTimer = null;
        void this.flush();
      }, this.policy.failure("server"));
    }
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
      if (res.status === 404) this.scheduleReconnect(this.policy.failure("notfound"));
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
        else if (res.status === 404) this.scheduleReconnect(this.policy.failure("notfound"));
      })
      .catch(() => undefined)
      .finally(() => { this.compacting = false; });
  }
}
