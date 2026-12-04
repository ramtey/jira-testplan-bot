import type { PdfTemplateId } from "@net-calc/api-types";

import { generateSellerNetSheetImage } from "../utils/generateSellerNetSheetImage";
import { renderTemplate1 } from "./template-1/render";
import { renderTemplate3 } from "./template-3/render";
import { renderTemplate4 } from "./template-4/render";
import { renderTemplate6 } from "./template-6/render";

export async function renderPdf(templateId: PdfTemplateId, calc: SellerCalculation) {
  switch (templateId) {
    case "template-1": {
      // Only template-1 draws the seller chart card.
      const chart = calc.side === "seller" ? await generateSellerNetSheetImage(calc) : undefined;
      return renderTemplate1(calc, { chart });
    }
    case "template-3":
      return renderTemplate3(calc);
    case "template-4":
      return renderTemplate4(calc);
    case "template-6":
      return renderTemplate6(calc);
  }
}
