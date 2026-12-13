import { describe, it, expect } from 'vitest';
import {
  PHYSICS, atRest, restPoint, naturalLength, stringForce, stepFree, stepHeld,
  isSettled, ropePath, collide, type Anchor, type Bounds, type TagState,
} from './tagPhysics';

const A: Anchor = { ax: 700, ay: 76, length: 98 };
const B: Bounds = { minX: 30, maxX: 1410, minY: 10, maxY: 860 };
const DT = 1 / 60;

function run(s: TagState, seconds: number, onStep?: (s: TagState, t: number) => void) {
  for (let t = 0; t < seconds; t += DT) { stepFree(s, A, B, DT); onStep?.(s, t); }
  return s;
}

describe('the hanging tag', () => {
  it('stays exactly where it hangs when nothing touches it', () => {
    const s = run(atRest(A), 3);
    const r = restPoint(A);
    expect(s.x).toBeCloseTo(r.x, 3);
    expect(s.y).toBeCloseTo(r.y, 3);
    expect(Math.abs(s.th)).toBeLessThan(1e-6);
  });

  it('at rest, the string pulls up exactly as hard as gravity pulls down', () => {
    const f = stringForce(restPoint(A), A);
    expect(f.fx).toBeCloseTo(0, 6);
    expect(f.fy).toBeCloseTo(-PHYSICS.g, 3);
  });

  it('a slack string does not push: near the anchor only gravity acts', () => {
    const near = { x: A.ax + 5, y: A.ay + naturalLength(A) - 20 };
    expect(stringForce(near, A)).toEqual({ fx: 0, fy: 0, taut: 0 });
    // Let go there and the tag falls, it is not shoved.
    const s: TagState = { ...near, vx: 0, vy: 0, th: 0, om: 0 };
    stepFree(s, A, B, DT);
    expect(s.vy).toBeGreaterThan(0);
  });

  it('pulled far away and let go, it comes back and settles where it hung', () => {
    const s: TagState = { x: 1200, y: 700, vx: 0, vy: 0, th: 0.3, om: 0 };
    let settledAt = -1;
    run(s, 10, (st, t) => { if (settledAt < 0 && isSettled(st, A)) settledAt = t; });
    expect(settledAt).toBeGreaterThan(0.8);   // not a snap: it travels and rebounds
    expect(settledAt).toBeLessThan(9);        // and it does come to rest
    const r = restPoint(A);
    expect(Math.hypot(s.x - r.x, s.y - r.y)).toBeLessThan(1);
  });

  it('rebounds a few times, each one smaller than the last', () => {
    // Dropped straight down from a stretch: count the bounces in y.
    const s: TagState = { ...atRest(A), y: restPoint(A).y + 300 };
    const peaks: number[] = [];
    let prevVy = 0;
    run(s, 8, (st) => {
      if (prevVy < 0 && st.vy >= 0) peaks.push(Math.abs(st.y - restPoint(A).y));
      prevVy = st.vy;
    });
    const visible = peaks.filter((p) => p > 3);
    expect(visible.length).toBeGreaterThanOrEqual(2);
    expect(visible.length).toBeLessThanOrEqual(8);
    for (let i = 1; i < visible.length; i++) expect(visible[i]).toBeLessThan(visible[i - 1]);
  });

  it('bounces off the edge of the screen instead of leaving it', () => {
    const s: TagState = { x: B.maxX - 1, y: 400, vx: 3000, vy: 0, th: 0, om: 0 };
    collide(Object.assign(s, { x: B.maxX + 40 }), B);
    expect(s.x).toBe(B.maxX);
    expect(s.vx).toBeLessThan(0);
    expect(Math.abs(s.vx)).toBeCloseTo(3000 * PHYSICS.restitution, 6);
  });

  it('a sideways jerk of the eyelet swings the foot the other way (CSS clockwise is +)', () => {
    // Thrown to the right: the eyelet accelerates right, the foot lags left,
    // which in CSS rotate() terms is a positive (clockwise) angle.
    const s: TagState = { ...atRest(A), x: A.ax - 400 };
    stepFree(s, A, B, DT);
    expect(s.vx).toBeGreaterThan(0);
    expect(s.om).toBeGreaterThan(0);
  });

  it('a release while moving becomes a throw', () => {
    const s = atRest(A);
    for (let i = 0; i < 20; i++) stepHeld(s, A, B, { x: s.x + 15, y: s.y }, DT);
    expect(s.vx).toBeGreaterThan(400);       // about 900 px/s, smoothed
    const x0 = s.x;
    stepFree(s, A, B, DT);
    expect(s.x).toBeGreaterThan(x0);
  });

  it('held on a taut string, the tag turns its top toward the anchor', () => {
    // Pulled down and to the right: the anchor is up-left, so the top turns
    // left, which is counter-clockwise: a negative rotate().
    const s = atRest(A);
    for (let i = 0; i < 90; i++) stepHeld(s, A, B, { x: A.ax + 400, y: A.ay + 500 }, DT);
    expect(s.th).toBeLessThan(-0.2);
    const t = atRest(A);
    for (let i = 0; i < 90; i++) stepHeld(t, A, B, { x: A.ax - 400, y: A.ay + 500 }, DT);
    expect(t.th).toBeGreaterThan(0.2);
  });

  it('a held tag follows the hand but never past the screen edge', () => {
    const s = atRest(A);
    stepHeld(s, A, B, { x: -500, y: 5000 }, DT);
    expect(s.x).toBe(B.minX);
    expect(s.y).toBe(B.maxY);
  });

  it('the string is straight when taut, thinner when stretched, and sags when slack', () => {
    const rest = ropePath(restPoint(A), A);
    expect(rest.d).toMatch(/^M[\d.]+,[\d.]+ L/);
    const far = ropePath({ x: A.ax + 500, y: A.ay + 600 }, A);
    expect(far.width).toBeLessThan(rest.width);
    const slack = ropePath({ x: A.ax + 10, y: A.ay + 10 }, A);
    expect(slack.d).toContain(' Q');
  });
});
