import { useState } from "react";
import { LuFileText, LuReceipt } from "react-icons/lu";
import { getBaseUrl } from "../../../store/apis/baseConfig";

// The invoice PDF exists once the invoice has been issued: emailed, or settled
// (a paid invoice is final even if it was never emailed). The receipt is proof
// of payment, so it only exists once the invoice is paid. The server enforces both.
const DOCUMENTS = [
  {
    key: "invoice",
    label: "Invoice PDF",
    icon: LuFileText,
    path: "download-invoice",
    filename: (number, status) => `${number}${status === "PAID" ? "-paid" : ""}.pdf`,
    disabledReason: (status, wasSent) => {
      if (status === "CANCELLED") return "Cancelled invoices cannot be downloaded.";
      return wasSent || status === "PAID" ? "" : "Available once the invoice is sent or paid.";
    },
  },
  {
    key: "receipt",
    label: "Receipt PDF",
    icon: LuReceipt,
    path: "download-receipt",
    filename: (number) => `${number}-receipt.pdf`,
    disabledReason: (status) => (status === "PAID" ? "" : "Available once the invoice is marked paid."),
  },
];

/** Menu items that download the invoice and receipt PDFs, plus the in-flight state. */
export default function useInvoiceDownloads({ invoiceId, invoiceNumber, status, wasSent, token, onError }) {
  const [downloading, setDownloading] = useState(false);

  const download = async (doc) => {
    setDownloading(true);
    try {
      const response = await fetch(`${getBaseUrl()}/finance/invoice/${invoiceId}/${doc.path}/`, {
        headers: { Authorization: `Token ${token}` },
      });
      if (!response.ok) {
        const payload = await response.json().catch(() => ({}));
        throw new Error(payload.detail || `Failed to download the ${doc.label}.`);
      }
      const url = URL.createObjectURL(await response.blob());
      const link = document.createElement("a");
      link.href = url;
      link.download = doc.filename(invoiceNumber, status);
      document.body.appendChild(link);
      link.click();
      link.remove();
      URL.revokeObjectURL(url);
    } catch (err) {
      onError?.(err.message || `Failed to download the ${doc.label}.`);
    } finally {
      setDownloading(false);
    }
  };

  const items = DOCUMENTS.map((doc) => ({
    key: doc.key,
    label: doc.label,
    icon: doc.icon,
    disabledReason: doc.disabledReason(status, wasSent),
    onSelect: () => download(doc),
  }));

  return { items, downloading };
}
