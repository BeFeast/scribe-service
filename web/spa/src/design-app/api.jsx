import React from "react";
import { usePoll } from "../hooks/usePoll";
import { createPollLoop } from "../hooks/pollLoop";
import { adaptConfig, adaptFailure, adaptJob, adaptLibraryRow, adaptOps, adaptTranscript, adaptUsers } from "./adapters.js";

export function useScribeRuntime(auth, route) {
	const [core, setCore] = React.useState({ loading: true, error: null, transcripts: [], libraryTotal: 0, activeJobs: [], failures: [], stats: adaptOps(null), spendSeries: [], users: [], currentUser: null, config: adaptConfig(null) });
	const [currentTranscript, setCurrentTranscript] = React.useState({ loading: false, error: null, value: null });
	const [currentJob, setCurrentJob] = React.useState({ loading: false, error: null, value: null });
	const [currentJobLog, setCurrentJobLog] = React.useState({ connected: false, error: null, lines: [] });

	const refreshCore = React.useCallback(async (signal) => {
		try {
			const [library, jobs, failures, ops, config] = await Promise.all([
				fetchJson(auth, "/api/library?limit=100", signal),
				fetchJson(auth, "/api/jobs/active", signal),
				fetchJson(auth, "/api/jobs/recent-failures?limit=12", signal).catch(() => ({ jobs: [] })),
				fetchJson(auth, "/api/ops", signal).catch(() => null),
				fetchJson(auth, "/api/config", signal).catch(() => null),
			]);
			const stats = adaptOps(ops);
			setCore((previous) => ({
				...previous,
				loading: false,
				error: null,
				transcripts: (library?.rows ?? []).map(adaptLibraryRow),
				libraryTotal: totalFromLibrary(library),
				activeJobs: (jobs?.jobs ?? []).map(adaptJob),
				failures: (failures?.jobs ?? ops?.recent_failures ?? []).map(adaptFailure),
				stats,
				spendSeries: ops?.spend_series_14d ?? [],
				config: adaptConfig(config?.config),
			}));
		} catch (error) {
			if (!signal?.aborted) {
				setCore((previous) => ({ ...previous, loading: false, error: messageOf(error) }));
			}
		}
	}, [auth]);

	// Single visibility-aware polling timer for the core library/jobs/ops
	// views. usePoll suspends while document.hidden (no network calls),
	// fires an immediate deduped refresh on focus, and aborts overlapping
	// in-flight refreshes via the AbortSignal it passes to refreshCore.
	usePoll(refreshCore, 5000, { enabled: auth.bootstrap === "ready" });

	const wasSignedIn = React.useRef(auth.signedIn);
	React.useEffect(() => {
		if (auth.bootstrap !== "ready") {
			return;
		}
		if (!wasSignedIn.current && auth.signedIn) {
			const controller = new AbortController();
			void refreshCore(controller.signal);
			wasSignedIn.current = true;
			return () => controller.abort();
		}
		wasSignedIn.current = auth.signedIn;
	}, [auth.bootstrap, auth.signedIn, refreshCore]);

	// Detail polling runs only while the transcript's summary is still being
	// generated and stops once the state is terminal; an explicit refresh
	// (e.g. after "Generate summary") bumps the nonce and starts it again.
	const [transcriptRefreshNonce, setTranscriptRefreshNonce] = React.useState(0);
	React.useEffect(() => {
		if (route.page !== "transcript" || route.params.id === undefined) {
			setCurrentTranscript({ loading: false, error: null, value: null });
			return;
		}
		const id = route.params.id;
		setCurrentTranscript((previous) =>
			previous.value?.id === id ? previous : { loading: true, error: null, value: null },
		);
		const loop = createTranscriptPoll({
			auth,
			id,
			setTranscript: setCurrentTranscript,
			isHidden: () => document.hidden,
			setTimeout: (handler, ms) => window.setTimeout(handler, ms),
			clearTimeout: (handle) => window.clearTimeout(handle),
		});
		const onVisibilityChange = () => loop.onVisibilityChange();
		document.addEventListener("visibilitychange", onVisibilityChange);
		loop.tick();
		return () => {
			loop.stop();
			document.removeEventListener("visibilitychange", onVisibilityChange);
		};
	}, [auth, route.page, route.params.id, transcriptRefreshNonce]);

	React.useEffect(() => {
		if (route.page !== "job" || route.params.id === undefined) {
			setCurrentJob({ loading: false, error: null, value: null });
			setCurrentJobLog({ connected: false, error: null, lines: [] });
			return;
		}
		const controller = new AbortController();
		let timer = 0;
		let running = false;
		let stopped = false;
		setCurrentJob((previous) => ({ loading: true, error: null, value: previous.value?.id === route.params.id ? previous.value : null }));
		const scheduleNext = () => {
			window.clearTimeout(timer);
			timer = 0;
			if (!stopped && !document.hidden) {
				timer = window.setTimeout(load, 2000);
			}
		};
		const load = async () => {
			if (stopped || running) {
				return;
			}
			running = true;
			try {
				const body = await fetchJson(auth, "/jobs/" + route.params.id, controller.signal);
				if (controller.signal.aborted) return;
				const job = adaptJob(body);
				setCurrentJob({ loading: false, error: null, value: job });
				if (isInFlight(job.status)) {
					scheduleNext();
				}
			} catch (error) {
				if (controller.signal.aborted) return;
				setCurrentJob((previous) => ({ loading: false, error: messageOf(error), value: previous.value }));
				if (isTransientFetchError(error)) {
					scheduleNext();
				}
			} finally {
				running = false;
			}
		};
		const onVisibilityChange = () => {
			if (document.hidden) {
				window.clearTimeout(timer);
				timer = 0;
				return;
			}
			void load();
		};
		document.addEventListener("visibilitychange", onVisibilityChange);
		void load();
		return () => {
			stopped = true;
			controller.abort();
			window.clearTimeout(timer);
			document.removeEventListener("visibilitychange", onVisibilityChange);
		};
	}, [auth, route.page, route.params.id]);

	React.useEffect(() => {
		if (
			route.page !== "job" ||
			route.params.id === undefined ||
			currentJob.loading ||
			currentJob.error ||
			currentJob.value?.id !== route.params.id
		) {
			setCurrentJobLog({ connected: false, error: null, lines: [] });
			return;
		}
		const controller = new AbortController();
		setCurrentJobLog({ connected: false, error: null, lines: [] });
		void streamJobLog(auth, route.params.id, controller.signal, (line) => {
			setCurrentJobLog((previous) => ({
				connected: true,
				error: null,
				lines: [...previous.lines, line].slice(-200),
			}));
		})
			.then(() => {
				if (!controller.signal.aborted) {
					setCurrentJobLog((previous) => ({ ...previous, connected: false }));
				}
			})
			.catch((error) => {
				if (!controller.signal.aborted) {
					setCurrentJobLog((previous) => ({ ...previous, connected: false, error: messageOf(error) }));
				}
			});
		return () => controller.abort();
	}, [auth, route.page, route.params.id, currentJob.loading, currentJob.error, currentJob.value?.id]);

	React.useEffect(() => {
		if (route.page !== "settings") return;
		const controller = new AbortController();
		let me = null;
		setCore((previous) => ({ ...previous, currentUser: null, users: [] }));
		fetchJson(auth, "/api/auth/me", controller.signal)
			.then((body) => {
				me = body;
				if (!controller.signal.aborted) setCore((previous) => ({ ...previous, currentUser: me }));
				if (body?.role !== "admin") return [];
				return fetchJson(auth, "/api/admin/users", controller.signal);
			})
			.then((users) => {
				if (!controller.signal.aborted) setCore((previous) => ({ ...previous, users: adaptUsers(me, users) }));
			})
			.catch(() => {
				if (!controller.signal.aborted) setCore((previous) => ({ ...previous, currentUser: me, users: [] }));
			});
		return () => controller.abort();
	}, [auth, route.page]);

	return {
		...core,
		currentTranscript,
		currentJob,
		currentJobLog,
		refreshCore: () => {
			const controller = new AbortController();
			void refreshCore(controller.signal);
		},
		refreshTranscript: () => {
			setTranscriptRefreshNonce((value) => value + 1);
			void refreshCore(new AbortController().signal);
		},
		refreshJob: async (id, signal) => {
			const job = adaptJob(await fetchJson(auth, "/jobs/" + id, signal));
			if (!signal?.aborted) setCurrentJob({ loading: false, error: null, value: job });
			return job;
		},
		cancelJob: async (id, signal) => {
			const job = adaptJob(await fetchJson(auth, "/admin/jobs/" + id + "/cancel", signal, { method: "POST" }));
			if (!signal?.aborted) setCurrentJob({ loading: false, error: null, value: job });
			await refreshCore(new AbortController().signal);
			return job;
		},
		retryJob: async (id, signal) => {
			const job = adaptJob(await fetchJson(auth, "/admin/jobs/" + id + "/retry", signal, { method: "POST" }));
			if (!signal?.aborted) setCurrentJob({ loading: false, error: null, value: job });
			await refreshCore(new AbortController().signal);
			return job;
		},
		deleteJob: async (id, signal) => {
			// Only the DELETE awaits; a 204 resolves immediately so callers
			// (Job detail → navigate("queue"), History → reload row list)
			// acknowledge the dismiss even if a transient refresh error
			// would otherwise mask it. refreshCore records its own error
			// state and never rejects, so fire it best-effort in the
			// background.
			await deleteJob(auth, id, signal);
			void refreshCore(new AbortController().signal);
		},
		applyConfig: (config) => {
			setCore((previous) => ({ ...previous, config: adaptConfig(config) }));
		},
	};
}

export async function fetchJson(auth, url, signal, init = {}, request = auth.protectedFetch) {
	const response = await request(url, { cache: "no-store", signal, ...init });
	if (response.status === 401 || response.status === 403) auth.maybeAutoSignIn();
	if (!response.ok) throw new HttpError(response.status, await responseMessage(response));
	return response.json();
}

export async function deleteJob(auth, id, signal) {
	const response = await auth.protectedFetch("/admin/jobs/" + id, { method: "DELETE", cache: "no-store", signal });
	if (response.status === 401 || response.status === 403) auth.maybeAutoSignIn();
	if (!response.ok) throw new HttpError(response.status, await responseMessage(response));
}

function totalFromLibrary(library) {
	const total = Number(library?.total);
	return Number.isFinite(total) ? total : (library?.rows ?? []).length;
}

export async function streamJobLog(auth, id, signal, onLine) {
	const response = await auth.protectedFetch("/api/jobs/" + id + "/log/stream", { cache: "no-store", signal });
	if (response.status === 401 || response.status === 403) auth.maybeAutoSignIn();
	if (!response.ok) throw new HttpError(response.status, await responseMessage(response));
	if (!response.body) throw new Error("log stream unavailable");

	const reader = response.body.getReader();
	const decoder = new TextDecoder();
	let buffer = "";
	while (!signal.aborted) {
		const { value, done } = await reader.read();
		if (done) break;
		buffer += decoder.decode(value, { stream: true });
		const events = buffer.split("\n\n");
		buffer = events.pop() ?? "";
		for (const event of events) {
			for (const line of event.split("\n")) {
				if (line.startsWith("data:")) onLine(parseLogLine(line.slice(5).trimStart()));
			}
		}
	}
}

export class HttpError extends Error {
	constructor(status, message) {
		super(message);
		this.status = status;
	}
}

export async function responseMessage(response) {
	try {
		const body = await response.json();
		if (typeof body?.detail === "string") return body.detail;
		if (Array.isArray(body?.detail)) return body.detail.map((entry) => entry?.msg ?? JSON.stringify(entry)).join("; ");
	} catch {}
	return ("HTTP " + response.status + " " + response.statusText).trim();
}

function messageOf(error) {
	return error instanceof Error ? error.message : String(error);
}

function isTransientFetchError(error) {
	return error instanceof HttpError && (error.status === 408 || error.status === 429 || error.status >= 500);
}

export function isInFlight(status) {
	return ["queued", "downloading", "transcribing", "summarizing"].includes(status);
}

function parseLogLine(raw) {
	try {
		return JSON.parse(raw);
	} catch {
		return { ts: new Date().toISOString(), lvl: "INFO", msg: raw };
	}
}

export async function refreshTranscript(auth, id, signal, setTranscript) {
	try {
		const body = await fetchJson(auth, "/transcripts/" + id, signal);
		if (signal.aborted) return undefined;
		const value = adaptTranscript(body);
		setTranscript({ loading: false, error: null, value });
		return { ok: true, value };
	} catch (error) {
		if (signal.aborted) return undefined;
		setTranscript((previous) => ({ ...previous, loading: false, error: messageOf(error) }));
		return { ok: false, transient: !(error instanceof HttpError) || isTransientFetchError(error) };
	}
}

// Keep polling while a job is still producing this transcript's summary
// (or the last attempt hit a transient error); stop on any terminal state:
// ready, failed, not_requested, unavailable, or a non-retryable HTTP error.
export function shouldKeepPollingTranscript(result) {
	if (result === undefined) return true;
	if (!result.ok) return result.transient;
	return result.value?.summary_state === "generating";
}

export function createTranscriptPoll({ auth, id, setTranscript, interval = 5000, isHidden, setTimeout, clearTimeout }) {
	const loop = createPollLoop({
		fn: async (signal) => {
			const result = await refreshTranscript(auth, id, signal, setTranscript);
			if (!signal.aborted && !shouldKeepPollingTranscript(result)) loop.stop();
		},
		interval,
		isHidden,
		setTimeout,
		clearTimeout,
	});
	return loop;
}
