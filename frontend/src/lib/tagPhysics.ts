/**
 * lib/tagPhysics.ts: the hanging tag as a small physical system.
 *
 * Pure functions, no DOM, so the behaviour can be tested on its own
 * (tagPhysics.test.ts). Units are CSS pixels and seconds; y grows downward.
 *
 * The model, kept to what reads as "real" at a glance:
 *   - The eyelet is a point mass on an ELASTIC STRING tied to a fixed anchor.
 *     A string only pulls: when the eyelet is closer to the anchor than the
 *     string's natural length, the string is slack and only gravity acts.
 *   - The string's natural length is chosen so that, at rest, gravity
 *     stretches it to exactly the drawn length: the tag comes back to rest
 *     precisely where it hung.
 *   - The tag swings from its eyelet as a pendulum whose pivot moves. In the
 *     pivot's frame the tag feels gravity minus the pivot's acceleration, so a
 *     jerked string kicks the tag into a swing and a falling tag does not
 *     swing at all.
 *   - The edges of the screen are walls the eyelet bounces off, losing energy.
 *
 * Angles are radians, measured like CSS `rotate()`: positive is clockwise,
 * which moves a hanging tag's foot to the LEFT.
 */

export interface TagState {
  /** Eyelet position. */
  x: number;
  y: number;
  /** Eyelet velocity. */
  vx: number;
  vy: number;
  /** The tag's swing about the eyelet, on top of its resting tilt. */
  th: number;
  /** Angular velocity of the swing. */
  om: number;
}

export interface Anchor {
  /** Where the string is tied (the nav rule, above the tag). */
  ax: number;
  ay: number;
  /** The string's drawn length: anchor to eyelet at rest. */
  length: number;
}

export interface Bounds {
  minX: number;
  maxX: number;
  minY: number;
  maxY: number;
}

export const PHYSICS = {
  /** Gravity. Larger than 9.8 m/s² in pixels would suggest, so the motion
   *  reads at screen scale rather than in slow motion. */
  g: 2600,
  /** String stiffness per unit mass (1/s²). Sets the rebound rate: a period
   *  of about 0.7s, a few visible rebounds before it settles. */
  k: 80,
  /** Air drag on the eyelet (1/s). Damping ratio of about 0.14. */
  drag: 2.5,
  /** Distance from the eyelet to the tag's centre of mass: the pendulum. */
  pendulum: 380,
  /** Angular damping (1/s). */
  swingDrag: 2.4,
  /** How much speed a wall hit keeps. */
  restitution: 0.45,
  /** The fastest a throw is allowed to leave the hand (px/s). */
  maxSpeed: 6000,
  /** The swing never passes this (radians), so the tag cannot wrap around. */
  maxSwing: 0.95,
} as const;

/** Natural (unstretched) length: gravity alone stretches it to `length`. */
export function naturalLength(a: Anchor): number {
  return Math.max(8, a.length - PHYSICS.g / PHYSICS.k);
}

/** Where the eyelet rests. */
export function restPoint(a: Anchor): { x: number; y: number } {
  return { x: a.ax, y: a.ay + a.length };
}

export function atRest(a: Anchor): TagState {
  const r = restPoint(a);
  return { x: r.x, y: r.y, vx: 0, vy: 0, th: 0, om: 0 };
}

function clampSpeed(vx: number, vy: number): [number, number] {
  const s = Math.hypot(vx, vy);
  if (s <= PHYSICS.maxSpeed) return [vx, vy];
  const f = PHYSICS.maxSpeed / s;
  return [vx * f, vy * f];
}

function clampSwing(s: TagState) {
  if (s.th > PHYSICS.maxSwing) { s.th = PHYSICS.maxSwing; s.om = Math.min(0, s.om); }
  if (s.th < -PHYSICS.maxSwing) { s.th = -PHYSICS.maxSwing; s.om = Math.max(0, s.om); }
}

/** Walls: the eyelet is kept inside `b`, and a hit reverses and damps it. */
export function collide(s: TagState, b: Bounds): void {
  const e = PHYSICS.restitution;
  if (s.x < b.minX) { s.x = b.minX; if (s.vx < 0) s.vx = -s.vx * e; }
  if (s.x > b.maxX) { s.x = b.maxX; if (s.vx > 0) s.vx = -s.vx * e; }
  if (s.y < b.minY) { s.y = b.minY; if (s.vy < 0) s.vy = -s.vy * e; }
  if (s.y > b.maxY) { s.y = b.maxY; if (s.vy > 0) s.vy = -s.vy * e; }
}

/** The string's pull on the eyelet (per unit mass): zero when slack. */
export function stringForce(s: Pick<TagState, 'x' | 'y'>, a: Anchor): { fx: number; fy: number; taut: number } {
  const dx = s.x - a.ax;
  const dy = s.y - a.ay;
  const d = Math.hypot(dx, dy);
  const L0 = naturalLength(a);
  if (d <= L0 || d === 0) return { fx: 0, fy: 0, taut: 0 };
  const pull = PHYSICS.k * (d - L0);
  return { fx: (-pull * dx) / d, fy: (-pull * dy) / d, taut: d - L0 };
}

/**
 * Pendulum about a moving pivot whose acceleration is (pax, pay):
 *   θ'' = (pax·cosθ − (g − pay)·sinθ) / l − c·θ'
 */
function swing(s: TagState, pax: number, pay: number, dt: number) {
  const { g, pendulum, swingDrag } = PHYSICS;
  const alpha = (pax * Math.cos(s.th) - (g - pay) * Math.sin(s.th)) / pendulum - swingDrag * s.om;
  s.om += alpha * dt;
  s.th += s.om * dt;
  clampSwing(s);
}

/** One step of free flight after the tag is let go. Mutates and returns `s`. */
export function stepFree(s: TagState, a: Anchor, b: Bounds, dt: number): TagState {
  const n = Math.max(1, Math.ceil(dt / (1 / 240)));
  const h = dt / n;
  for (let i = 0; i < n; i++) {
    const { fx, fy } = stringForce(s, a);
    const axl = fx - PHYSICS.drag * s.vx;
    const ayl = fy + PHYSICS.g - PHYSICS.drag * s.vy;
    s.vx += axl * h;
    s.vy += ayl * h;
    [s.vx, s.vy] = clampSpeed(s.vx, s.vy);
    s.x += s.vx * h;
    s.y += s.vy * h;
    collide(s, b);
    swing(s, axl, ayl, h);
  }
  return s;
}

/**
 * One step while the tag is held. The hand moves the eyelet to `target`; the
 * velocity is tracked (smoothed) so a release becomes a throw. The tag is
 * held by its body, so instead of swinging freely it turns to point its
 * eyelet along a taut string, and leans against the direction it is moved.
 */
export function stepHeld(s: TagState, a: Anchor, b: Bounds, target: { x: number; y: number }, dt: number): TagState {
  if (dt <= 0) return s;
  const tx = Math.min(b.maxX, Math.max(b.minX, target.x));
  const ty = Math.min(b.maxY, Math.max(b.minY, target.y));
  const ivx = (tx - s.x) / dt;
  const ivy = (ty - s.y) / dt;
  const keep = Math.exp(-dt / 0.06);
  [s.vx, s.vy] = clampSpeed(s.vx * keep + ivx * (1 - keep), s.vy * keep + ivy * (1 - keep));
  s.x = tx;
  s.y = ty;

  const { taut } = stringForce(s, a);
  const tension = Math.min(1, taut / 40);
  // Angle of the string seen from the eyelet: positive when the anchor is to
  // the right. A taut string turns the tag's top toward it, and turning the
  // top to the right is a CLOCKWISE (positive) rotate(). Moving the hand to
  // the right makes the top lag to the left: negative.
  const towardAnchor = Math.atan2(a.ax - s.x, s.y - a.ay);
  const lean = Math.max(-0.3, Math.min(0.3, -s.vx * 0.0001));
  const want = towardAnchor * 0.6 * tension + lean;
  const kh = 90, ch = 14;
  s.om += (kh * (want - s.th) - ch * s.om) * dt;
  s.th += s.om * dt;
  clampSwing(s);
  return s;
}

/** Close enough to rest to stop simulating and hand the tag back to CSS. */
export function isSettled(s: TagState, a: Anchor): boolean {
  const r = restPoint(a);
  return Math.hypot(s.x - r.x, s.y - r.y) < 0.8
    && Math.hypot(s.vx, s.vy) < 12
    && Math.abs(s.th) < 0.004
    && Math.abs(s.om) < 0.03;
}

/**
 * The string as an SVG path from the anchor to the eyelet. Taut, it is a
 * straight line that thins as it stretches; slack, it sags into a curve whose
 * depth is what the spare length would hang to.
 */
export function ropePath(s: Pick<TagState, 'x' | 'y'>, a: Anchor): { d: string; width: number } {
  const dx = s.x - a.ax;
  const dy = s.y - a.ay;
  const dist = Math.hypot(dx, dy);
  const L0 = naturalLength(a);
  if (dist >= L0) {
    const width = Math.max(1.1, Math.min(2, 2 * Math.sqrt(a.length / Math.max(dist, 1))));
    return { d: `M${a.ax.toFixed(1)},${a.ay.toFixed(1)} L${s.x.toFixed(1)},${s.y.toFixed(1)}`, width };
  }
  const sag = Math.sqrt(Math.max(0, L0 * L0 - dist * dist)) * 0.55;
  const mx = (a.ax + s.x) / 2;
  const my = (a.ay + s.y) / 2 + sag;
  return { d: `M${a.ax.toFixed(1)},${a.ay.toFixed(1)} Q${mx.toFixed(1)},${my.toFixed(1)} ${s.x.toFixed(1)},${s.y.toFixed(1)}`, width: 2 };
}
