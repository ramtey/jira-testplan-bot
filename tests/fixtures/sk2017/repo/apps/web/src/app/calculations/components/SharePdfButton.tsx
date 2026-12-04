import { api } from "../../../lib/api";

// Seller and buyer estimate pages: "Share PDF" uses the template saved in Settings.
export function SharePdfButton({ calculationId }: { calculationId: string }) {
  async function onClick() {
    const blob = await api.postBlob(`/api/calculations/${calculationId}/share/pdf`, {});
    window.open(URL.createObjectURL(blob), "_blank");
  }
  return (
    <button data-testid="share-pdf-button" onClick={onClick}>
      Share PDF
    </button>
  );
}
