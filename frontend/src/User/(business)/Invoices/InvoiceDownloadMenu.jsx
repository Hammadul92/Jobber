import { useEffect, useRef, useState } from "react";
import { LuChevronDown, LuDownload, LuFileText, LuReceipt } from "react-icons/lu";
import { getBaseUrl } from "../../../store/apis/baseConfig";

// The invoice downloads once it has been emailed (not cancelled); the receipt is
// proof of payment, so it only exists once the invoice is paid. The server enforces both.
const DOCUMENTS = {
  invoice: {
    label: "Invoice",
    icon: LuFileText,
    path: "download-invoice",
    filename: (number, status) => `${number}${status === "PAID" ? "-paid" : ""}.pdf`,
    unavailable: (status, wasSent) => {
      if (status === "CANCELLED") return "Cancelled invoices cannot be downloaded.";
      return wasSent ? "" : "Available once the invoice is sent by email.";
    },
  },
  receipt: {
    label: "Receipt",
    icon: LuReceipt,
    path: "download-receipt",
    filename: (number) => `${number}-receipt.pdf`,
    unavailable: (status) => (status === "PAID" ? "" : "Available once the invoice is marked paid."),
  },
};

export default function InvoiceDownloadMenu({
  invoiceId, invoiceNumber, status, wasSent, token, onError, buttonClassName,
}) {
  const [isOpen, setIsOpen] = useState(false);
  const [downloading, setDownloading] = useState(null);
  const wrapperRef = useRef(null);
  const buttonRef = useRef(null);

  useEffect(() => {
    if (!isOpen) return undefined;
    const handlePointerDown = (event) => {
      if (!wrapperRef.current?.contains(event.target)) setIsOpen(false);
    };
    const handleKeyDown = (event) => {
      if (event.key === "Escape") {
        setIsOpen(false);
        buttonRef.current?.focus();
      }
    };
    // pointerdown, not mousedown: iOS Safari skips mouse events for some taps.
    document.addEventListener("pointerdown", handlePointerDown);
    document.addEventListener("keydown", handleKeyDown);
    return () => {
      document.removeEventListener("pointerdown", handlePointerDown);
      document.removeEventListener("keydown", handleKeyDown);
    };
  }, [isOpen]);

  const download = async (key) => {
    const doc = DOCUMENTS[key];
    setIsOpen(false);
    setDownloading(key);
    try {
      const response = await fetch(`${getBaseUrl()}/finance/invoice/${invoiceId}/${doc.path}/`, {
        headers: { Authorization: `Token ${token}` },
      });
      if (!response.ok) {
        const payload = await response.json().catch(() => ({}));
        throw new Error(payload.detail || `Failed to download the ${doc.label.toLowerCase()}.`);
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
      onError?.(err.message || `Failed to download the ${doc.label.toLowerCase()}.`);
    } finally {
      setDownloading(null);
    }
  };

  return (
    <div ref={wrapperRef} className="relative">
      <button
        ref={buttonRef}
        type="button"
        className={buttonClassName}
        disabled={Boolean(downloading)}
        aria-haspopup="menu"
        aria-expanded={isOpen}
        onClick={() => setIsOpen((open) => !open)}
      >
        <LuDownload className="mr-2 h-4 w-4" aria-hidden="true" />
        {downloading ? "Downloading..." : "Download"}
        <LuChevronDown
          className={`ml-1.5 h-4 w-4 transition-transform ${isOpen ? "rotate-180" : ""}`}
          aria-hidden="true"
        />
      </button>

      {isOpen && (
        <div
          role="menu"
          aria-label="Download PDF"
          className="absolute right-0 z-30 mt-2 w-64 rounded-xl border border-gray-200 bg-white p-1.5 text-left shadow-[0_14px_28px_rgba(15,23,42,0.08)]"
        >
          {Object.entries(DOCUMENTS).map(([key, doc]) => {
            const reason = doc.unavailable(status, wasSent);
            const Icon = doc.icon;
            return (
              <button
                key={key}
                type="button"
                role="menuitem"
                disabled={Boolean(reason)}
                title={reason || undefined}
                onClick={() => download(key)}
                className="flex w-full items-start gap-3 rounded-lg px-3 py-2 text-left transition hover:bg-accent/10 disabled:cursor-not-allowed! disabled:hover:bg-transparent"
              >
                <Icon
                  className={`mt-0.5 h-4 w-4 shrink-0 ${reason ? "text-slate-300" : "text-secondary"}`}
                  aria-hidden="true"
                />
                <span className="min-w-0">
                  <span className={`block text-sm font-semibold ${reason ? "text-slate-400" : "text-slate-800"}`}>
                    {doc.label} PDF
                  </span>
                  {reason && <span className="block text-xs text-slate-400">{reason}</span>}
                </span>
              </button>
            );
          })}
        </div>
      )}
    </div>
  );
}
