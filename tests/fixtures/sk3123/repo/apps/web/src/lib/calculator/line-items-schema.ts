// Synthetic, sanitized excerpt for the SK-3123 regression (rule AS).
import { z } from "zod";

export const lineItemSchema = z.object({
  name: z.string().trim().min(2, "Fee name must be at least 2 characters"),
  amount: z.number().min(0),
});
