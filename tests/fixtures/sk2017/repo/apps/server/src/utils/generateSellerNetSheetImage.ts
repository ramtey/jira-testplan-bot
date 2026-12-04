import { createCanvas } from "canvas";

const NET_COLOR = "#F28C28";
const LOAN_COLOR = "#E8ECF2";
const COSTS_COLOR = "#2F6FDE";

export interface SellerChartInput {
  salePrice: number;
  loanBalance: number;
  closingCosts: number;
}

/** Slices of the upper semicircle, in drawing order. Only positive amounts get a slice. */
export function semicircleSlices({ salePrice, loanBalance, closingCosts }: SellerChartInput) {
  const net = salePrice - loanBalance - closingCosts;
  const parts = [
    { key: "net", value: Math.max(net, 0), color: NET_COLOR },
    { key: "loan", value: Math.max(loanBalance, 0), color: LOAN_COLOR },
    { key: "costs", value: Math.max(closingCosts, 0), color: COSTS_COLOR },
  ].filter((p) => p.value > 0);
  const total = parts.reduce((sum, p) => sum + p.value, 0);
  let start = Math.PI;
  return parts.map((p) => {
    const sweep = total > 0 ? (p.value / total) * Math.PI : 0;
    const slice = { ...p, start, end: start + sweep };
    start += sweep;
    return slice;
  });
}

/** "-$135,377" with ".24" as a superscript; the sign goes before the dollar sign. */
export function formatNet(net: number) {
  const sign = net < 0 ? "-" : "";
  const abs = Math.abs(net);
  const dollars = Math.trunc(abs).toLocaleString("en-US");
  const cents = Math.round((abs - Math.trunc(abs)) * 100).toString().padStart(2, "0");
  return { main: `${sign}$${dollars}`, cents: `.${cents}` };
}

export async function generateSellerNetSheetImage(input: SellerChartInput) {
  const canvas = createCanvas(600, 320);
  const ctx = canvas.getContext("2d");
  for (const s of semicircleSlices(input)) {
    ctx.beginPath();
    ctx.strokeStyle = s.color;
    ctx.lineWidth = 48;
    ctx.arc(300, 280, 220, s.start, s.end);
    ctx.stroke();
  }
  const net = formatNet(input.salePrice - input.loanBalance - input.closingCosts);
  ctx.fillText(net.main, 260, 250);
  ctx.fillText(net.cents, 260 + ctx.measureText(net.main).width, 236);
  return canvas.toBuffer("image/png");
}
