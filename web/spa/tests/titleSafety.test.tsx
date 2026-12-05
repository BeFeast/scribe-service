import { expect, test } from "bun:test";
import { readFileSync } from "node:fs";
import React from "react";
import { renderToStaticMarkup } from "react-dom/server";
import { LibCards, LibFeed, LibTable } from "../src/design-app/library.jsx";
import { Row } from "../src/design-app/mobile/MobileLibrary.jsx";

const title = "A legacy social caption ".repeat(100);
const row = { id: 722, title, summary_md: "Summary", tags: [], duration_seconds: 12, created_at: new Date().toISOString() };

for (const View of [LibCards, LibFeed, LibTable]) {
  test(`${View.name} preserves the full title in a tooltip and uses the clamp class`, () => {
    const html = renderToStaticMarkup(<View rows={[row]} navigate={() => {}} onTag={() => {}} />);
    expect(html).toContain(`title="${title}"`);
    expect(html).toContain("library-title");
    expect(html).toContain(`>${title}</`);
  });
}

test("mobile Library uses the same safety net", () => {
  const html = renderToStaticMarkup(<Row transcript={row} onOpen={() => {}} />);
  expect(html).toContain(`title="${title}"`);
  expect(html).toContain("library-title");
});

test("CSS bounds Library titles to three lines and lets detail titles wrap", () => {
  const css = readFileSync(new URL("../src/styles.css", import.meta.url), "utf8");
  const clamp = css.match(/\.library-title\s*\{([^}]+)\}/)?.[1] ?? "";
  expect(clamp).toContain("-webkit-line-clamp: 3");
  expect(clamp).toContain("display: -webkit-box");
  expect(clamp).toContain("-webkit-box-orient: vertical");
  expect(clamp).toContain("overflow: hidden");
  expect(css).toMatch(/\.detail-h1,\s*\.detail-title\s*\{\s*overflow-wrap: anywhere;/);
});

test("job, queue and share-sheet titles carry the bounded-title clamp and a full tooltip (#487)", async () => {
  const { JobCard } = await import("../src/design-app/job-pages.jsx");
  const { MobileQueueCard } = await import("../src/design-app/mobile/MobileQueue.jsx");
  const { SheetMeta } = await import("../src/design-app/mobile/ShareSheet.jsx");
  const job = { id: 860, title, status: "transcribing", source: "web", url: "https://example.test/reel/1", elapsed_s: 5, stage: "transcribing", stages: {} };
  const rendered = [
    renderToStaticMarkup(<JobCard job={job} navigate={() => {}} />),
    renderToStaticMarkup(<MobileQueueCard job={job} navigate={() => {}} />),
    renderToStaticMarkup(<SheetMeta transcript={{ ...row, vast_cost: 0 }} />),
  ];
  for (const html of rendered) {
    expect(html).toContain("bounded-title");
    expect(html).toContain(`title="${title}"`);
  }
  const css = readFileSync(new URL("../src/styles.css", import.meta.url), "utf8");
  const clamp = css.match(/\.bounded-title\s*\{([^}]+)\}/)?.[1] ?? "";
  expect(clamp).toContain("-webkit-line-clamp: 3");
  expect(clamp).toContain("overflow: hidden");
  expect(clamp).toContain("overflow-wrap: anywhere");
});
