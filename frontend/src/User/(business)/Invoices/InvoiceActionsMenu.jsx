import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { LuChevronDown } from "react-icons/lu";

/**
 * One button that opens a menu of grouped actions.
 *
 * sections: [{ title, items: [{ key, label, icon, onSelect, disabledReason, danger }] }]
 * An item with a disabledReason stays visible, greyed out, with the reason under it.
 * The menu is placed against the viewport, so it stays on screen wherever the
 * button sits (on phones the button wraps to the left edge).
 */
const MENU_WIDTH = 320;
const EDGE_GAP = 8;

function menuPosition(button) {
  const rect = button.getBoundingClientRect();
  const viewportWidth = document.documentElement.clientWidth;
  const viewportHeight = window.innerHeight;
  const width = Math.min(MENU_WIDTH, viewportWidth - EDGE_GAP * 2);
  // Line the menu's right edge up with the button's, then keep it on screen.
  const left = Math.min(
    Math.max(rect.right - width, EDGE_GAP),
    viewportWidth - width - EDGE_GAP,
  );
  const spaceBelow = viewportHeight - rect.bottom - EDGE_GAP * 2;
  const spaceAbove = rect.top - EDGE_GAP * 2;
  // Open upwards only when there is clearly more room above the button.
  if (spaceBelow < 240 && spaceAbove > spaceBelow) {
    return { left, width, bottom: viewportHeight - rect.top + EDGE_GAP, maxHeight: spaceAbove };
  }
  return { left, width, top: rect.bottom + EDGE_GAP, maxHeight: spaceBelow };
}

export default function InvoiceActionsMenu({
  label, icon: ButtonIcon, sections, busyLabel, buttonClassName, menuLabel = label,
}) {
  const [isOpen, setIsOpen] = useState(false);
  const [position, setPosition] = useState(null);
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

  useLayoutEffect(() => {
    if (!isOpen) return undefined;
    const place = () => buttonRef.current && setPosition(menuPosition(buttonRef.current));
    place();
    // Capture scrolls of any scrolling parent, not just the window.
    window.addEventListener("resize", place);
    window.addEventListener("scroll", place, true);
    return () => {
      window.removeEventListener("resize", place);
      window.removeEventListener("scroll", place, true);
    };
  }, [isOpen]);

  const visibleSections = sections.filter((section) => section.items.length);

  return (
    <div ref={wrapperRef} className="relative">
      <button
        ref={buttonRef}
        type="button"
        className={buttonClassName}
        disabled={Boolean(busyLabel)}
        aria-haspopup="menu"
        aria-expanded={isOpen}
        onClick={() => setIsOpen((open) => !open)}
      >
        {ButtonIcon && <ButtonIcon className="mr-2 h-4 w-4" aria-hidden="true" />}
        {busyLabel || label}
        <LuChevronDown
          className={`ml-1.5 h-4 w-4 transition-transform ${isOpen ? "rotate-180" : ""}`}
          aria-hidden="true"
        />
      </button>

      {isOpen && position && (
        <div
          role="menu"
          aria-label={menuLabel}
          style={position}
          className="fixed z-50 overflow-y-auto overscroll-contain rounded-xl border border-gray-200 bg-white p-1.5 text-left shadow-[0_14px_28px_rgba(15,23,42,0.12)]"
        >
          {visibleSections.map((section, index) => (
            <div
              key={section.title || index}
              role="group"
              aria-label={section.title}
              className={index ? "mt-1.5 border-t border-slate-100 pt-1.5" : ""}
            >
              {section.title && (
                <p className="px-3 pb-1 pt-1.5 text-[11px] font-semibold uppercase tracking-[0.08em] text-slate-400">
                  {section.title}
                </p>
              )}
              {section.items.map((item) => (
                <MenuItem
                  key={item.key}
                  item={item}
                  onSelect={() => {
                    setIsOpen(false);
                    item.onSelect();
                  }}
                />
              ))}
            </div>
          ))}
        </div>
      )}
    </div>
  );
}

function MenuItem({ item, onSelect }) {
  const { label, icon: Icon, disabledReason, danger } = item;
  const disabled = Boolean(disabledReason);
  const labelColor = disabled ? "text-slate-400" : danger ? "text-rose-600" : "text-slate-800";
  const iconColor = disabled ? "text-slate-300" : danger ? "text-rose-500" : "text-secondary";
  return (
    <button
      type="button"
      role="menuitem"
      disabled={disabled}
      onClick={onSelect}
      className={`flex w-full items-start gap-3 rounded-lg px-3 py-2 text-left transition disabled:cursor-not-allowed! disabled:hover:bg-transparent ${
        danger ? "hover:bg-rose-50" : "hover:bg-accent/10"
      }`}
    >
      {Icon && <Icon className={`mt-0.5 h-4 w-4 shrink-0 ${iconColor}`} aria-hidden="true" />}
      <span className="min-w-0">
        <span className={`block text-sm font-semibold ${labelColor}`}>{label}</span>
        {disabledReason && <span className="block text-xs leading-5 text-slate-400">{disabledReason}</span>}
      </span>
    </button>
  );
}
