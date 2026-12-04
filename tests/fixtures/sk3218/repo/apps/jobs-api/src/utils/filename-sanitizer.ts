const UNSAFE = /[\\/:*?"<>|\u0000-\u001f]/g;

/** Name stored with the document and used in its S3 key. Unchanged by this PR. */
export function sanitizeDocumentFilename(name: string): string {
  return name.replace(UNSAFE, '').replace(/\s+/g, ' ').trim();
}

/**
 * Name sent to the partner's document endpoint, which only allows
 * [a-zA-Z0-9-_~!$ ^(){}+='] before the extension: drop dots before the
 * extension and collapse repeated whitespace.
 */
export function partnerDocumentFilename(name: string): string {
  const dot = name.lastIndexOf('.');
  if (dot <= 0) return name.replace(/\s+/g, ' ').trim();
  const base = name.slice(0, dot).replace(/\./g, '').replace(/\s+/g, ' ').trim();
  return `${base}${name.slice(dot)}`;
}
