"use client";

import { useEffect, useRef, useState } from "react";

// One viewport observer for the whole list, regardless of the number of projects.
const rows = new Map<Element, (visible: boolean) => void>();
let observer: IntersectionObserver | undefined;

export function observeProjectCard(row: Element, setVisible: (visible: boolean) => void) {
  if (typeof IntersectionObserver === "undefined") {
    setVisible(true);
    return;
  }
  observer ??= new IntersectionObserver((entries) => {
    for (const entry of entries) rows.get(entry.target)?.(entry.isIntersecting);
  });
  rows.set(row, setVisible);
  observer.observe(row);
  return () => {
    rows.delete(row);
    observer?.unobserve(row);
    if (!rows.size) {
      observer?.disconnect();
      observer = undefined;
    }
  };
}

export function useProjectCardVisibility<T extends HTMLElement = HTMLAnchorElement>() {
  const rowRef = useRef<T>(null);
  const [visible, setVisible] = useState(false);
  useEffect(() => {
    if (rowRef.current) return observeProjectCard(rowRef.current, setVisible);
  }, []);
  return { rowRef, visible };
}
