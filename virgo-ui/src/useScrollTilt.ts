import { useEffect } from 'react';

export default function useScrollTilt() {
  useEffect(() => {
    const motion = window.matchMedia('(prefers-reduced-motion: reduce)');
    const offsets = new WeakMap<HTMLElement, number>();
    let active: HTMLElement | null = null;
    let angle = 0;
    let frame = 0;
    let resetTimer: number | undefined;

    function reset() {
      window.clearTimeout(resetTimer);
      window.cancelAnimationFrame(frame);
      frame = 0;
      active?.style.removeProperty('--scroll-tilt');
      active = null;
    }

    function onScroll(event: Event) {
      const target = event.target === document ? document.scrollingElement : event.target;
      if (!(target instanceof HTMLElement) || motion.matches) return;

      const current = target.scrollTop;
      const previous = offsets.get(target) ?? 0;
      offsets.set(target, current);
      if (current === previous) return;

      if (active !== target) reset();
      active = target;
      angle = Math.max(-0.7, Math.min(0.7, (current - previous) * 0.035));
      if (!frame) {
        frame = window.requestAnimationFrame(() => {
          frame = 0;
          active?.style.setProperty('--scroll-tilt', `${angle}deg`);
        });
      }
      window.clearTimeout(resetTimer);
      resetTimer = window.setTimeout(reset, 95);
    }

    document.addEventListener('scroll', onScroll, { passive: true, capture: true });
    motion.addEventListener('change', reset);
    return () => {
      document.removeEventListener('scroll', onScroll, true);
      motion.removeEventListener('change', reset);
      reset();
    };
  }, []);
}
