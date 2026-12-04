import { partnerDocumentFilename } from './filename-sanitizer';

describe('partnerDocumentFilename', () => {
  it('drops dots before the extension', () => {
    expect(partnerDocumentFilename('St. Louis Addendum.pdf')).toBe('St Louis Addendum.pdf');
  });
  it('keeps a name without dots', () => {
    expect(partnerDocumentFilename('Purchase Agreement.pdf')).toBe('Purchase Agreement.pdf');
  });
});
