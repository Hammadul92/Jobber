import { LuCalendar } from "react-icons/lu";
import { formatDate } from "../../utils/formatDate";

// The subscription period an invoice bills, e.g. "Monthly · December 2026".
// period is the API's invoice.billing_period; one-time invoices have none.
export default function BillingPeriodBadge({ period, className = "" }) {
  if (!period) return null;
  return (
    <span
      className={`inline-flex items-center gap-1 whitespace-nowrap rounded-full bg-indigo-50 px-2.5 py-0.5 text-[11px] font-semibold text-indigo-700 ${className}`}
      title={`${period.cycle} subscription: ${formatDate(period.start)} – ${formatDate(period.end)}`}
    >
      <LuCalendar className="h-3 w-3 shrink-0" aria-hidden="true" />
      {period.cycle} · {period.label}
    </span>
  );
}
