import type { ImageSourcePropType } from "react-native";

import type { PdfTemplateId } from "@net-calc/api-types";
import { PDF_TEMPLATE_IDS } from "@net-calc/api-types";

import template1Thumbnail from "../../assets/images/pdf-templates/template-1.png";
import template3Thumbnail from "../../assets/images/pdf-templates/template-3.png";
import template4Thumbnail from "../../assets/images/pdf-templates/template-4.png";
import template6Thumbnail from "../../assets/images/pdf-templates/template-6.png";

interface PdfTemplateDisplay {
  label: string;
  thumbnail: ImageSourcePropType;
}

const PDF_TEMPLATE_REGISTRY: Record<PdfTemplateId, PdfTemplateDisplay> = {
  "template-1": { label: "Template 1", thumbnail: template1Thumbnail },
  "template-3": { label: "Template 3", thumbnail: template3Thumbnail },
  "template-4": { label: "Template 4", thumbnail: template4Thumbnail },
  "template-6": { label: "Template 6", thumbnail: template6Thumbnail },
};

export const PDF_TEMPLATES = PDF_TEMPLATE_IDS.map((id) => ({ id, ...PDF_TEMPLATE_REGISTRY[id] }));
