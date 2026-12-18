/** Identical requests in flight at the same time share one answer. Pure (no DOM): see api.ts. */
export type InflightTable = Map<string, { p: Promise<any>; n: number }>;

export function sharedGet<T>(key: string, run: () => Promise<T>, table: InflightTable): Promise<T> {
  let e = table.get(key);
  if (e) e.n++;
  else {
    const entry = { p: run(), n: 1 };
    e = entry;
    table.set(key, entry);
    const done = () => { if (table.get(key) === entry) table.delete(key); };
    entry.p.then(done, done);
  }
  const entry = e;
  // shared: every caller gets its own copy (one of them may change its object before another reads it)
  return entry.p.then((v) => (entry.n > 1 && v !== undefined && v !== null ? structuredClone(v) : v));
}
