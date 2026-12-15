import { describe, expect, test } from "bun:test";

import { sparklineGeometry } from "../src/design-app/ops.jsx";

const allFinite = (g: ReturnType<typeof sparklineGeometry>) =>
	g.pts.every(([x, y]: number[]) => Number.isFinite(x) && Number.isFinite(y)) &&
	(g.capY === null || Number.isFinite(g.capY)) &&
	!/NaN|Infinity/.test(g.linePath) &&
	!/NaN|Infinity/.test(g.areaPath);

describe("sparklineGeometry", () => {
	test("fallback snapshot (cap 0, no series) yields no cap line and no paths", () => {
		const g = sparklineGeometry([], 0);
		expect(g.capY).toBeNull();
		expect(g.linePath).toBe("");
		expect(g.areaPath).toBe("");
		expect(g.pts).toEqual([]);
	});

	test("all-zero series with zero cap stays finite", () => {
		const g = sparklineGeometry([0, 0, 0], 0);
		expect(allFinite(g)).toBe(true);
		expect(g.capY).toBeNull();
		expect(g.linePath).toBe("M 0.0,94.0 L 50.0,94.0 L 100.0,94.0");
	});

	test("single-point series does not divide by zero on x", () => {
		const g = sparklineGeometry([1], 2);
		expect(allFinite(g)).toBe(true);
		expect(g.pts).toEqual([[100, 100 - 0.5 * 85 - 6]]);
	});

	test("missing cap and non-numeric values are treated as zero", () => {
		const g = sparklineGeometry([null, 0.5, undefined], undefined);
		expect(allFinite(g)).toBe(true);
		expect(g.capY).toBeNull();
	});

	test("real 14-day spend series keeps the design geometry", () => {
		const series = [0.0098, 0.1601, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0, 0];
		const g = sparklineGeometry(series, 10);
		expect(allFinite(g)).toBe(true);
		expect(g.capY).toBeCloseTo(100 - 85 - 6);
		expect(g.pts).toHaveLength(14);
		expect(g.pts[0][0]).toBe(0);
		expect(g.pts[13][0]).toBe(100);
		expect(g.linePath.startsWith("M 0.0,")).toBe(true);
		expect(g.areaPath.endsWith(" L 100,100 L 0,100 Z")).toBe(true);
	});

	test("NaN, Infinity and -Infinity plot as zero spend", () => {
		const g = sparklineGeometry([Number.NaN, Number.POSITIVE_INFINITY, Number.NEGATIVE_INFINITY, 1], 2);
		expect(allFinite(g)).toBe(true);
		const zeroY = 100 - 6;
		expect(g.pts.slice(0, 3).map(([, y]: number[]) => y)).toEqual([zeroY, zeroY, zeroY]);
		expect(g.pts[3][1]).toBeCloseTo(100 - 0.5 * 85 - 6);
	});

	test("non-finite cap draws no cap line", () => {
		for (const cap of [Number.NaN, Number.POSITIVE_INFINITY, Number.NEGATIVE_INFINITY]) {
			const g = sparklineGeometry([0.5, 1], cap);
			expect(allFinite(g)).toBe(true);
			expect(g.capY).toBeNull();
		}
	});

	test("negative spend is clamped to zero and stays inside the viewBox", () => {
		const g = sparklineGeometry([-5, -0.1, 1], 1);
		expect(allFinite(g)).toBe(true);
		for (const [, y] of g.pts) {
			expect(y).toBeGreaterThanOrEqual(0);
			expect(y).toBeLessThanOrEqual(100);
		}
		expect(g.pts[0][1]).toBe(100 - 6);
		expect(g.pts[1][1]).toBe(100 - 6);
	});

	test("negative cap draws no cap line", () => {
		const g = sparklineGeometry([1, 2], -3);
		expect(allFinite(g)).toBe(true);
		expect(g.capY).toBeNull();
	});

	test("[-Number.MAX_VALUE, 1] with cap 1 never yields Infinity", () => {
		const g = sparklineGeometry([-Number.MAX_VALUE, 1], 1);
		expect(allFinite(g)).toBe(true);
		expect(g.pts[0]).toEqual([0, 100 - 6]);
		expect(g.pts[1][0]).toBe(100);
		expect(g.pts[1][1]).toBeCloseTo(100 - 85 - 6);
		expect(g.capY).toBeCloseTo(100 - 85 - 6);
	});
});
