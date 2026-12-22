// Drops the answers to superseded requests: start() numbers each request, isLatest(n) tells whether n is still the
// newest one. A slow answer to an older request then never overwrites what a newer request showed.
export function latestGate() {
  let n = 0;
  return {
    start: (): number => ++n,
    isLatest: (k: number): boolean => k === n,
  };
}
