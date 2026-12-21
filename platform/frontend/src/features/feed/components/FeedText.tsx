import { memo } from "react";
import { renderFeedAbstract } from "../lib/feed-abstract";

/** Keep typesetting out of repeated layout, progress and image updates. */
export const FeedText = memo(function FeedText({ text, paper, original }: {
  text: string | null; paper: boolean; original?: string | null;
}) {
  return text ? renderFeedAbstract(text, paper, original ?? undefined) : null;
});

// A generated SVG contains literal text. A browser can typeset the same
// title directly and wrap long identifiers without squeezing their glyphs.
export function needsTextCover(title: string) {
  return /[$\\₀-₉⁰-⁹¹²³⁺⁻]|<\/?(?:sub|sup)>|&(?:#\w+|[a-z]+);|[!-~]{48}/i.test(title);
}

export function FeedTitleCover({ title, venue, className }: {
  title: string; venue?: string | null; className: string;
}) {
  return (
    <div aria-hidden="true" className={className + " feed-typeset-cover"}>
      <div><FeedText text={title} paper /></div>
      {venue && <small>{venue}</small>}
    </div>
  );
}
