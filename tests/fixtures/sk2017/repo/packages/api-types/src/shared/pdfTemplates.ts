import { z } from "zod/v4";

/** Canonical ids for the PDF report templates an agent can choose from. */
export const PDF_TEMPLATE_IDS = [
  "template-1",
  "template-3",
  "template-4",
  "template-6",
] as const;

export const pdfTemplateIdSchema = z.enum(PDF_TEMPLATE_IDS);
export type PdfTemplateId = z.infer<typeof pdfTemplateIdSchema>;

/** System default applied when a user has not saved a template preference. */
export const DEFAULT_PDF_TEMPLATE_ID: PdfTemplateId = "template-1";
