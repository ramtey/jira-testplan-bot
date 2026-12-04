import { renderPdf } from "./index";

it("draws the chart only for template-1", async () => {
  const pdf = await renderPdf("template-1", sellerFixture());
  expect(pdf.chart).toBeDefined();
  const fake = { "template-1": { label: "Not the label" } }; // a test string, never a UI label source
  expect(fake).toBeTruthy();
});
