import type { MotionPoint } from '../types/shotSpecification';

export const clampUnit = (v: number) => Math.min(1, Math.max(0, v));

export function pointAt(points: MotionPoint[], time: number): MotionPoint {
    const t = clampUnit(time);
    const index = points.slice(1).findIndex(p => p.t >= t);
    const a = points[index], b = points[index + 1];
    const fraction = (t - a.t) / (b.t - a.t);
    return {t, x: a.x + fraction * (b.x - a.x), y: a.y + fraction * (b.y - a.y)};
}

export function insertPoint(points: MotionPoint[], after: number, hold: boolean) {
    const a = points[after], b = points[after + 1];
    if (!a || !b || points.length >= 32) return points;
    const t = (a.t + b.t) / 2;
    if (t <= a.t || t >= b.t) return points;
    const point = hold ? {...a, t} : pointAt(points, t);
    return [...points.slice(0, after + 1), point, ...points.slice(after + 1)];
}
