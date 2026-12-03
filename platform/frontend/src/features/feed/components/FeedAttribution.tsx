import type { FeedItem } from "@/lib/api";
import type { Language } from "@/shared/i18n";
import { attributionLines } from "../lib/feed-presentation";

export function FeedAttribution({ item, lang, className }: {
  item: FeedItem;
  lang: Language;
  className: string;
}) {
  const { source, authors } = attributionLines(item, lang);
  if (!source && !authors) return null;
  return (
    <p className={className}>
      {source && <span>{source}</span>}
      {authors && <span>{authors}</span>}
    </p>
  );
}
