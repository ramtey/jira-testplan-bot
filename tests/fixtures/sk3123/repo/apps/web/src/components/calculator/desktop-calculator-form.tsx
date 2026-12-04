// Synthetic, sanitized excerpt for the SK-3123 regression (rule AS).
import { LineItemsList } from "./line-items-list";

export function DesktopCalculatorForm({ sections, additional }: FormProps) {
  return (
    <form>
      {sections.map((s) => (
        <Section key={s.id} section={s} />
      ))}
      <LineItemsList listKey="customFees" label="Miscellaneous Fees" />
      {additional.length > 0 && (
        <details className="additional-details">
          <summary>Additional details and closing costs</summary>
          {additional.map((a) => (
            <LineItemsList key={a.key} listKey={a.key} label={a.label} />
          ))}
        </details>
      )}
    </form>
  );
}
