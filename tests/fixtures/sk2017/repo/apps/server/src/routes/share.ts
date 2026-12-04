import { Router } from "express";

import { renderPdf } from "../pdf-templates";
import { loadCalculation } from "../services/calculations";
import { requireUser } from "../middleware/auth";

// POST /api/calculations/:id/share/pdf  { templateId }  -> application/pdf
export const shareRouter = Router();

shareRouter.post("/calculations/:id/share/pdf", requireUser, async (req, res) => {
  const calc = await loadCalculation(req.user.id, req.params.id);
  if (!calc) return res.status(404).json({ error: "Calculation not found" });
  const templateId = req.body.templateId ?? req.user.pdfTemplateId ?? "template-1";
  const pdf = await renderPdf(templateId, calc);
  res.type("application/pdf").send(pdf);
});
