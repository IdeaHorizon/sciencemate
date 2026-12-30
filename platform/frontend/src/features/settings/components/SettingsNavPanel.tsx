"use client";

import { useId, useRef, useState, type ReactNode } from "react";
import { ChevronDown, Menu } from "lucide-react";
import { useT } from "@/shared/i18n";

/** Keep search and navigation together in the page and modal. Only the
 * narrow layout needs a disclosure. The desktop sidebar is always visible. */
export function SettingsNavPanel({ children }: { children: ReactNode }) {
  const t = useT();
  const id = useId();
  const toggle = useRef<HTMLButtonElement>(null);
  const [expanded, setExpanded] = useState(false);
  const close = () => {
    setExpanded(false);
    toggle.current?.focus();
  };

  return (
    <>
      <button
        type="button"
        ref={toggle}
        className="settings-nav-toggle"
        aria-controls={id}
        aria-expanded={expanded}
        onClick={() => setExpanded(!expanded)}
      >
        <Menu size={16} aria-hidden />
        {t({ zh: "设置分类", en: "Settings menu" })}
        <ChevronDown size={15} aria-hidden />
      </button>
      <div
        id={id}
        className="settings-nav-panel"
        onClickCapture={(event) => {
          if (expanded && !event.metaKey && !event.ctrlKey && !event.shiftKey &&
              (event.target as Element).closest(".settings-nav-link")) close();
        }}
        onKeyDown={(event) => {
          if (event.key === "Escape" && expanded && toggle.current?.offsetWidth) {
            event.preventDefault();
            close();
          }
        }}
      >
        {children}
      </div>
    </>
  );
}
