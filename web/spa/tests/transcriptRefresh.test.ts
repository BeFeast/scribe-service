import { expect, test } from "bun:test";
import { createTranscriptPoll, refreshTranscript, shouldKeepPollingTranscript } from "../src/design-app/api.jsx";
import { createPollLoop } from "../src/hooks/pollLoop";
const flush = () => new Promise(resolve => setTimeout(resolve, 0));

test("detail polling replaces saved partial with completed summary without navigation", async () => {
 let ready = false;
 let state: any;
 let next: (() => void) | undefined;
 const auth = { protectedFetch: async () => Response.json({id:517, summary_md:ready ? "Completed summary" : null, summary_state:ready ? "ready" : "generating"}) };
 const loop = createPollLoop({
  fn: signal => refreshTranscript(auth,517,signal,(value: any) => {state=value;}),
  interval:5000, isHidden:()=>false,
  setTimeout: callback => {next=callback;return 1;}, clearTimeout:()=>{next=undefined;},
 });
 loop.tick(); await flush();
 expect(state.value.summary_state).toBe("generating");
 ready=true; next?.(); await flush();
 expect(state.value.summary_md).toBe("Completed summary");
 expect(state.value.id).toBe(517);
 loop.stop();
});

test("navigation abort prevents previous transcript response from replacing current detail", async () => {
 let respond: ((value:Response)=>void) | undefined;
 const auth = {protectedFetch: () => new Promise<Response>(resolve=>{respond=resolve;})};
 const controller = new AbortController();
 let updates=0;
 const request=refreshTranscript(auth,517,controller.signal,()=>{updates++;});
 controller.abort();
 respond?.(Response.json({id:517,summary_md:"stale"}));
 await request;
 expect(updates).toBe(0);
});

function drivenPoll(responses: Array<() => Response>) {
 let calls = 0;
 let state: any;
 let next: (() => void) | undefined;
 const auth = {
  protectedFetch: async () => responses[Math.min(calls++, responses.length - 1)](),
  maybeAutoSignIn: () => {},
 };
 const loop = createTranscriptPoll({
  auth, id: 517, setTranscript: (value: any) => { state = typeof value === "function" ? value(state ?? {}) : value; },
  isHidden: () => false,
  setTimeout: (callback: () => void) => { next = callback; return 1; },
  clearTimeout: () => { next = undefined; },
 });
 return { loop, get calls() { return calls; }, get state() { return state; }, get next() { return next; } };
}

test("detail polling continues while generating and stops once the summary is ready", async () => {
 const poll = drivenPoll([
  () => Response.json({ id: 517, summary_md: null, summary_state: "generating" }),
  () => Response.json({ id: 517, summary_md: null, summary_state: "generating" }),
  () => Response.json({ id: 517, summary_md: "Done", summary_state: "ready" }),
 ]);
 poll.loop.tick(); await flush();
 expect(poll.state.value.summary_state).toBe("generating");
 expect(poll.next).toBeDefined();
 poll.next?.(); await flush();
 expect(poll.next).toBeDefined();
 poll.next?.(); await flush();
 expect(poll.state.value.summary_md).toBe("Done");
 expect(poll.next).toBeUndefined();
 expect(poll.calls).toBe(3);
 poll.loop.tick(); poll.loop.onVisibilityChange(); await flush();
 expect(poll.calls).toBe(3);
});

for (const summary_state of ["failed", "not_requested", "unavailable"]) {
 test(`detail polling stops on terminal ${summary_state} state`, async () => {
  const poll = drivenPoll([() => Response.json({ id: 517, summary_md: null, summary_state })]);
  poll.loop.tick(); await flush();
  expect(poll.state.value.summary_state).toBe(summary_state);
  expect(poll.next).toBeUndefined();
  expect(poll.calls).toBe(1);
 });
}

test("detail polling retries transient errors but stops on a missing transcript", async () => {
 const transient = drivenPoll([
  () => new Response("busy", { status: 503 }),
  () => Response.json({ id: 517, summary_md: "Done", summary_state: "ready" }),
 ]);
 transient.loop.tick(); await flush();
 expect(transient.next).toBeDefined();
 transient.next?.(); await flush();
 expect(transient.state.value.summary_md).toBe("Done");
 expect(transient.next).toBeUndefined();

 const missing = drivenPoll([() => new Response("nope", { status: 404 })]);
 missing.loop.tick(); await flush();
 expect(missing.state.error).toBeTruthy();
 expect(missing.next).toBeUndefined();
});

test("shouldKeepPollingTranscript only follows active summary work", () => {
 expect(shouldKeepPollingTranscript(undefined)).toBe(true);
 expect(shouldKeepPollingTranscript({ ok: true, value: { summary_state: "generating" } })).toBe(true);
 expect(shouldKeepPollingTranscript({ ok: true, value: { summary_state: "ready" } })).toBe(false);
 expect(shouldKeepPollingTranscript({ ok: false, transient: true })).toBe(true);
 expect(shouldKeepPollingTranscript({ ok: false, transient: false })).toBe(false);
});
