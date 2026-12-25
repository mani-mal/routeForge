// B59: the per-app limit inputs (max tpm, max in flight). Blank means "no
// limit" (null, sent in `reset` when a stored value is cleared); any other
// value goes to the server as a number, whose 422 explains a 0 or a fraction.
export function wholeOrNull(raw: string): number | null {
  return raw.trim() === "" ? null : Number(raw);
}
