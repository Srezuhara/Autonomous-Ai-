/**
 * hooks/useHangingTag.tsx: hold the hero tag, pull it on its string, let go.
 *
 * Press and hold the tag for HOLD_MS (mouse or touch) and it comes off its
 * rest: it follows the pointer anywhere on screen while the string stretches
 * from its anchor on the nav rule. Let go and the string pulls it home under
 * gravity, swinging from its eyelet, with a few rebounds (lib/tagPhysics).
 *
 * Rules that keep it from getting in the way:
 *   - Pressing on the App line, a button or a link never picks the tag up.
 *   - Moving more than SLOP px before the hold completes cancels it, so a
 *     drag-to-select (mouse) or a scroll (touch) behaves exactly as before.
 *   - Under reduced motion it is off entirely.
 *   - Once the tag is held on a touch screen, the page must not scroll under
 *     the finger: a non-passive touchmove listener cancels the scroll then,
 *     and only then. The long-press menu and text callout are suppressed
 *     while the hold is charging.
 *
 * Geometry is read from the static string element (`stringRef`) every
 * frame, so scrolling or resizing mid-flight keeps the anchor honest. The
 * moving element (`dragRef`) is transformed directly, outside React, and the
 * string is drawn in a fixed SVG portalled to <body> (a fixed element inside a
 * transformed ancestor would not be fixed).
 */
import { useCallback, useEffect, useRef, useState, type ReactNode, type RefObject } from 'react';
import { createPortal } from 'react-dom';
import {
  atRest, isSettled, ropePath, stepFree, stepHeld, restPoint,
  type Anchor, type Bounds, type TagState,
} from '@/lib/tagPhysics';

export const HOLD_MS = 2000;
const SLOP = 10;
const NO_GRAB = 'input, textarea, select, button, a, label, [role="button"]';

export type TagPhase = 'idle' | 'charging' | 'held' | 'free';

function readAnchor(el: HTMLElement): Anchor {
  const r = el.getBoundingClientRect();
  return { ax: r.left + r.width / 2, ay: r.top, length: Math.max(20, r.height) };
}

function readBounds(): Bounds {
  const w = window.innerWidth;
  const h = window.innerHeight;
  return { minX: 24, maxX: w - 24, minY: 8, maxY: h - 48 };
}

export function useHangingTag({
  dragRef, stringRef, enabled,
}: {
  dragRef: RefObject<HTMLElement | null>;
  stringRef: RefObject<HTMLElement | null>;
  enabled: boolean;
}): { phase: TagPhase; rope: ReactNode } {
  const [phase, setPhase] = useState<TagPhase>('idle');
  const phaseRef = useRef<TagPhase>('idle');
  const state = useRef<TagState | null>(null);
  const target = useRef({ x: 0, y: 0 });
  const grabOffset = useRef({ x: 0, y: 0 });
  const pressAt = useRef({ x: 0, y: 0, id: -1 });
  const timer = useRef<number | null>(null);
  const raf = useRef<number | null>(null);
  const lastT = useRef(0);
  const startedAt = useRef(0);
  const pathRef = useRef<SVGPathElement | null>(null);
  /* The loop calls the latest `frame` through a ref, so it never schedules
     itself by a name that is still being declared. */
  const frameRef = useRef<(t: number) => void>(() => {});
  const tick = useCallback((t: number) => frameRef.current(t), []);

  const go = useCallback((p: TagPhase) => { phaseRef.current = p; setPhase(p); }, []);

  const paint = useCallback(() => {
    const el = dragRef.current;
    const str = stringRef.current;
    const s = state.current;
    if (!el || !str || !s) return;
    const a = readAnchor(str);
    const rest = restPoint(a);
    el.style.transform = `translate(${(s.x - rest.x).toFixed(2)}px, ${(s.y - rest.y).toFixed(2)}px) rotate(${s.th.toFixed(4)}rad)`;
    const p = pathRef.current;
    if (p) {
      const { d, width } = ropePath(s, a);
      p.setAttribute('d', d);
      p.setAttribute('stroke-width', width.toFixed(2));
    }
  }, [dragRef, stringRef]);

  const stopLoop = useCallback(() => {
    if (raf.current != null) cancelAnimationFrame(raf.current);
    raf.current = null;
  }, []);

  const settle = useCallback(() => {
    stopLoop();
    state.current = null;
    const el = dragRef.current;
    if (el) el.style.transform = '';
    document.body.style.removeProperty('user-select');
    document.body.style.removeProperty('-webkit-user-select');
    go('idle');
  }, [dragRef, go, stopLoop]);

  const frame = useCallback((t: number) => {
    const str = stringRef.current;
    const s = state.current;
    if (!str || !s) { settle(); return; }
    const dt = Math.min(1 / 30, Math.max(0, (t - lastT.current) / 1000));
    lastT.current = t;
    const a = readAnchor(str);
    const b = readBounds();
    if (phaseRef.current === 'held') {
      stepHeld(s, a, b, target.current, dt || 1 / 60);
    } else {
      stepFree(s, a, b, dt);
      // Settled, or a safety stop if something keeps it from ever settling.
      if (isSettled(s, a) || t - startedAt.current > 15000) { settle(); return; }
    }
    paint();
    raf.current = requestAnimationFrame(tick);
  }, [paint, settle, stringRef, tick]);

  useEffect(() => { frameRef.current = frame; }, [frame]);

  const cancelHold = useCallback(() => {
    if (timer.current != null) window.clearTimeout(timer.current);
    timer.current = null;
    if (phaseRef.current === 'charging') go('idle');
  }, [go]);

  const release = useCallback(() => {
    if (phaseRef.current !== 'held') return;
    startedAt.current = performance.now();
    go('free');
  }, [go]);

  const grab = useCallback(() => {
    timer.current = null;
    const str = stringRef.current;
    const el = dragRef.current;
    if (!str || !el || phaseRef.current !== 'charging') return;
    const a = readAnchor(str);
    const s = atRest(a);
    state.current = s;
    grabOffset.current = { x: pressAt.current.x - s.x, y: pressAt.current.y - s.y };
    target.current = { x: s.x, y: s.y };
    window.getSelection?.()?.removeAllRanges();
    document.body.style.setProperty('user-select', 'none');
    document.body.style.setProperty('-webkit-user-select', 'none');
    try { el.setPointerCapture(pressAt.current.id); } catch { /* already released */ }
    navigator.vibrate?.(12);
    go('held');
    lastT.current = performance.now();
    stopLoop();
    raf.current = requestAnimationFrame(tick);
  }, [dragRef, go, stopLoop, stringRef, tick]);

  useEffect(() => {
    const el = dragRef.current;
    if (!el || !enabled) return;

    const onDown = (e: PointerEvent) => {
      if (phaseRef.current !== 'idle') return;
      if (e.pointerType === 'mouse' && e.button !== 0) return;
      if ((e.target as Element | null)?.closest(NO_GRAB)) return;
      pressAt.current = { x: e.clientX, y: e.clientY, id: e.pointerId };
      go('charging');
      timer.current = window.setTimeout(grab, HOLD_MS);
    };
    const onMove = (e: PointerEvent) => {
      if (e.pointerId !== pressAt.current.id) return;
      if (phaseRef.current === 'charging') {
        if (Math.hypot(e.clientX - pressAt.current.x, e.clientY - pressAt.current.y) > SLOP) cancelHold();
      } else if (phaseRef.current === 'held') {
        target.current = { x: e.clientX - grabOffset.current.x, y: e.clientY - grabOffset.current.y };
      }
    };
    const onUp = (e: PointerEvent) => {
      if (e.pointerId !== pressAt.current.id) return;
      if (phaseRef.current === 'charging') cancelHold();
      else release();
    };
    /* Touch: stop the page scrolling under a held tag. Only while held, so
       an ordinary swipe across the tag still scrolls the page. */
    const onTouchMove = (e: TouchEvent) => {
      if (phaseRef.current === 'held' && e.cancelable) e.preventDefault();
    };
    /* The long-press menu (Android) and callout fire long before 2s. */
    const onContext = (e: Event) => {
      if (phaseRef.current === 'charging' || phaseRef.current === 'held') e.preventDefault();
    };
    const onBlur = () => { cancelHold(); release(); };

    el.addEventListener('pointerdown', onDown);
    window.addEventListener('pointermove', onMove);
    window.addEventListener('pointerup', onUp);
    window.addEventListener('pointercancel', onUp);
    el.addEventListener('touchmove', onTouchMove, { passive: false });
    el.addEventListener('contextmenu', onContext);
    window.addEventListener('blur', onBlur);
    return () => {
      el.removeEventListener('pointerdown', onDown);
      window.removeEventListener('pointermove', onMove);
      window.removeEventListener('pointerup', onUp);
      window.removeEventListener('pointercancel', onUp);
      el.removeEventListener('touchmove', onTouchMove);
      el.removeEventListener('contextmenu', onContext);
      window.removeEventListener('blur', onBlur);
      if (timer.current != null) window.clearTimeout(timer.current);
    };
  }, [cancelHold, dragRef, enabled, go, grab, release]);

  // Leaving the page mid-flight: put everything back.
  useEffect(() => () => {
    stopLoop();
    document.body.style.removeProperty('user-select');
    document.body.style.removeProperty('-webkit-user-select');
  }, [stopLoop]);

  // If reduced motion is switched on mid-flight, drop the tag home at once.
  useEffect(() => { if (!enabled && phaseRef.current !== 'idle') settle(); }, [enabled, settle]);

  const active = phase === 'held' || phase === 'free';
  const rope = active
    ? createPortal(
        <svg className="tg-rope" aria-hidden width="100%" height="100%">
          <path ref={pathRef} fill="none" stroke="#5A4C36" strokeLinecap="round" strokeWidth={2} />
        </svg>,
        document.body,
      )
    : null;

  return { phase, rope };
}
