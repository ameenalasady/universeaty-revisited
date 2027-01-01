import { useLayoutEffect, useState } from "react";

export interface VisibleViewport {
  /** Distance from the top of the layout viewport to the visible area, in px. */
  top: number;
  /** Height of the area that is not covered by the on-screen keyboard, in px. */
  height: number;
}

/**
 * Tracks the part of the page that the on-screen keyboard leaves visible.
 *
 * Mobile browsers open the keyboard over the page: only the visual viewport
 * shrinks, so `position: fixed` elements and `dvh` units ignore it. Returns null
 * while disabled or where `visualViewport` is unsupported.
 */
export function useVisibleViewport(enabled: boolean): VisibleViewport | null {
  const [visible, setVisible] = useState<VisibleViewport | null>(null);

  useLayoutEffect(() => {
    const viewport = window.visualViewport;
    if (!enabled || !viewport) return;

    const update = () => {
      // Pinch zoom also shrinks and pans the visual viewport. Undo the scale and
      // ignore the pan, so only the keyboard has an effect.
      const isZoomed = viewport.scale > 1.01;
      const top = isZoomed ? 0 : Math.max(0, Math.floor(viewport.offsetTop));
      const height = Math.ceil(viewport.height * viewport.scale);
      setVisible((prev) => (prev?.top === top && prev.height === height ? prev : { top, height }));
    };

    update();
    viewport.addEventListener("resize", update);
    viewport.addEventListener("scroll", update);
    return () => {
      viewport.removeEventListener("resize", update);
      viewport.removeEventListener("scroll", update);
      setVisible(null);
    };
  }, [enabled]);

  return visible;
}
