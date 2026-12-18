// Runs in Qt's isolated ApplicationWorld, on the archive search page only.
// Never pass the layout's account, configuration or login data to QGIS.
(function (id, path, kind) {
    "use strict";
    const origin = "https://historiskekort.dataforsyningen.dk";
    if (location.origin !== origin || !/^\/kort\/?$/.test(location.pathname))
        return {error: "Log ind på Historiske Kort igen.", status: 401};
    const jobs = globalThis.hkJobs || (globalThis.hkJobs = new Map());
    const image = kind === "image";
    const url = new URL(path, origin);
    if (url.origin !== origin || !(image
            ? /^\/api\/arkiv\/download\/.+/.test(url.pathname)
            : /^\/kort(\/[^/]+)?\/__data\.json$/.test(url.pathname)))
        return {error: "Ukendt adresse i Historiske Kort."};
    const ctrl = new AbortController();
    const job = {ctrl, result: null};
    jobs.set(id, job);

    // The landing cards have links of the form /kort?kortgruppe=... .
    // This fallback only reads group names on the loaded archive page.
    function visibleGroups() {
        const names = new Set();
        if (kind !== "groups" || location.origin !== origin ||
                !/^\/kort\/?$/.test(location.pathname)) return [];
        for (const link of document.querySelectorAll("a[href*='kortgruppe=']")) {
            const target = new URL(link.href, origin);
            if (target.origin !== origin || !/^\/kort\/?$/.test(target.pathname)) continue;
            const values = target.searchParams.getAll("kortgruppe");
            if (values.length === 1 && values[0].trim()) names.add(values[0].trim());
        }
        return Array.from(names, kortgruppe => ({kortgruppe}));
    }

    function readPage(text) {
        // SvelteKit's navigation response: each layout/page has a separate
        // flattened array of values. Only follow the data roots we need.
        let page;
        try { page = JSON.parse(text); }
        catch (_) { page = JSON.parse(text.split("\n")[0]); }
        if (page.type === "redirect")
            return {status: 401, error: "Log ind på Historiske Kort igen."};
        const out = {};
        for (const n of (page.nodes || []).slice(1)) {
            if (!n) continue;
            if (n.type === "error")
                return {status: n.status || 0, error: "Arkivet kunne ikke vise siden."};
            const data = n.data;
            if (!Array.isArray(data) || !data[0]) continue;
            const cache = new Map();
            function read(i) {
                if (!Number.isInteger(i) || i < 0 || i >= data.length) return null;
                if (cache.has(i)) return cache.get(i);
                const v = data[i];
                if (!v || typeof v !== "object") return v;
                if (v[0] === "Date") return v[1];
                const copy = Array.isArray(v) ? [] : Object.create(null);
                cache.set(i, copy);
                for (const k of Object.keys(v)) copy[k] = read(v[k]);
                return copy;
            }
            const roots = data[0];
            if (kind === "groups" && "facets" in roots) {
                const f = read(roots.facets);
                if (f && f.kort) out.groups = f.kort.kortgrupper;
            }
            if (kind === "groups" && "mapGroups" in roots) out.cards = read(roots.mapGroups);
            if (kind === "search" && "results" in roots) out.results = read(roots.results);
            if (kind === "detail" && "item" in roots) out.item = read(roots.item);
        }
        if (kind === "groups" && !(Array.isArray(out.groups) && out.groups.length)
                && !(Array.isArray(out.cards) && out.cards.length)) {
            out.cards = visibleGroups();
        }
        return {json: JSON.stringify(out), status: 200};
    }

    function fail() {
        const cards = visibleGroups();
        if (cards.length) {
            job.result = {json: JSON.stringify({cards}), status: 200};
            return;
        }
        job.result = {error: "Kunne ikke læse svaret fra Historiske Kort. Kontrollér forbindelsen og log ind igen."};
    }

    async function nextBlock() {
        // One block in flight; don't copy the entire original into the JS heap.
        const chunks = [];
        let size = 0, done = false;
        while (size < 384 * 1024) {
            const part = await job.reader.read();
            if (part.done) { done = true; break; }
            chunks.push(part.value);
            size += part.value.length;
        }
        if (done && size === 0) {
            job.result = {chunk: "", total: job.total, done: true, status: 200};
            return;
        }
        const file = new FileReader();
        file.onerror = fail;
        file.onload = () => {
            job.result = {chunk: file.result.split(",")[1], total: job.total, done, status: 200};
        };
        file.readAsDataURL(new Blob(chunks));
    }
    job.more = () => nextBlock().catch(fail);
    fetch(url.href, {credentials: "same-origin", mode: image ? "cors" : "same-origin",
                      cache: "no-store", redirect: image ? "follow" : "manual",
                      signal: ctrl.signal}).then(async res => {
        if (res.status === 401 || res.type === "opaqueredirect")
            job.result = {status: 401, error: "Log ind på Historiske Kort igen."};
        else if (res.status === 404 && kind === "groups" && visibleGroups().length)
            job.result = {json: JSON.stringify({cards: visibleGroups()}), status: 200};
        else if (!res.ok)
            job.result = {status: res.status, error: "Historiske Kort afviste forespørgslen."};
        else if (/text\/html/i.test(res.headers.get("content-type")))
            job.result = {status: 401, error: "Log ind på Historiske Kort igen."};
        else if (!image)
            job.result = readPage(await res.text());
        else {
            job.total = Number(res.headers.get("content-length")) || 0;
            job.reader = res.body.getReader();
            job.more();
        }
    }).catch(fail);
    return {started: true};
})
