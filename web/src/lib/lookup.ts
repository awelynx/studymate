/**
 * Lookups of codes that come from the service. A plain `map[code]` would also find the object prototype's members
 * (「__proto__」 gives an object, 「constructor」 a function), so every code-to-text table is read through these:
 * only the table's own keys count, anything else is unknown and shown as sent.
 */
export function own<V>(map: Readonly<Record<string, V>>, key: string | null | undefined): V | undefined {
  return typeof key === "string" && Object.prototype.hasOwnProperty.call(map, key) ? map[key] : undefined;
}

export function has(map: Readonly<Record<string, unknown>>, key: string | null | undefined): boolean {
  return typeof key === "string" && Object.prototype.hasOwnProperty.call(map, key);
}
