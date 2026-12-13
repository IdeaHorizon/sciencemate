import Image from "next/image";
import brandMark from "./brand-mark.png";

export function BrandIcon({ size = 24 }: { size?: number }) {
  return <Image className="brand-mark" src={brandMark} alt="" width={size} height={size} unoptimized draggable={false} />;
}
