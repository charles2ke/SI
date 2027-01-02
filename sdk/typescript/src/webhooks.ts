/**
 * True when `signature` (the `X-SI-Signature` header) is SI's HMAC of the raw body and
 * `timestamp` (`X-SI-Timestamp`) is recent.
 *
 * Pass the body exactly as received, before parsing. SI may deliver an event more than once,
 * so also ignore `X-SI-Event-Id` values you have already handled.
 */
export async function verifyWebhook(
  secret: string, timestamp: string | null | undefined, body: string | Uint8Array,
  signature: string | null | undefined, toleranceSeconds = 300,
): Promise<boolean> {
  const hex = /^sha256=([0-9a-f]{64})$/.exec(signature ?? '')?.[1];
  if (!hex || !timestamp || !/^\d{1,12}$/.test(timestamp)) return false;
  if (Math.abs(Date.now() / 1000 - Number(timestamp)) > toleranceSeconds) return false;
  const encoder = new TextEncoder();
  const prefix = encoder.encode(`${timestamp}.`);
  const content = typeof body === 'string' ? encoder.encode(body) : body;
  const signed = new Uint8Array(prefix.length + content.length);
  signed.set(prefix);
  signed.set(content, prefix.length);
  const key = await crypto.subtle.importKey(
    'raw', encoder.encode(secret), { name: 'HMAC', hash: 'SHA-256' }, false, ['verify']);
  const expected = Uint8Array.from(hex.match(/../g) ?? [], (byte) => Number.parseInt(byte, 16));
  // Constant-time comparison.
  return crypto.subtle.verify('HMAC', key, expected, signed);
}
