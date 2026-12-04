/* Release 5.6: correcting an envelope that is out for signature (the agreement's details and clauses; its documents), and the
   company Clause library (Admin › Clause library). Nothing here deletes anything: the server keeps every earlier version. */
"use strict";
(() => {
  const {$, el, fail, ok, button, api, when, field, input, textarea, select, chip, pageHead, backLink, dialog} = window.tfscKit;
  const KIND_TITLES = {baa: "Business Associate Agreement", services: "Services Agreement", nda: "Mutual NDA"};

  // ------------------------------------------------------------------ a word-level comparison (what the client will see changed)
  function words(text) { return String(text || "").split(/(\s+)/).filter(x => x !== ""); }
  function compare(before, after) {
    const a = words(before), b = words(after);
    const out = el("div", "redline");
    if (a.length * b.length > 2_500_000) { out.append(el("p", "muted small", "This clause is too long to compare word by word; the new wording is shown below.")); out.append(el("ins", "", after)); return out; }
    const n = a.length, m = b.length, dp = Array.from({length: n + 1}, () => new Uint16Array(m + 1));
    for (let i = n - 1; i >= 0; i--) for (let j = m - 1; j >= 0; j--) dp[i][j] = a[i] === b[j] ? dp[i + 1][j + 1] + 1 : Math.max(dp[i + 1][j], dp[i][j + 1]);
    let i = 0, j = 0, run = null, kind = "";
    const flush = () => {
      if (run === null) return;
      if (kind === "same") {
        // long unchanged text is shortened to its ends, so the changes stand out
        const w = words(run);
        if (w.length > 70) { out.append(document.createTextNode(w.slice(0, 24).join("")), el("span", "redline-gap", " … "), document.createTextNode(w.slice(-24).join(""))); }
        else out.append(document.createTextNode(run));
      } else out.append(el(kind, "", run));
      run = null;
    };
    const push = (k, w) => { if (k !== kind) { flush(); kind = k; run = ""; } run = (run || "") + w; };
    while (i < n && j < m) {
      if (a[i] === b[j]) { push("same", a[i]); i++; j++; }
      else if (dp[i + 1][j] >= dp[i][j + 1]) { push("del", a[i]); i++; }
      else { push("ins", b[j]); j++; }
    }
    while (i < n) push("del", a[i++]);
    while (j < m) push("ins", b[j++]);
    flush();
    return out;
  }
  const same = (a, b) => String(a || "").replace(/\s+/g, " ").trim() === String(b || "").replace(/\s+/g, " ").trim();

  function tokens(target, list) {
    // the fields a clause may use, inserted where the cursor is
    const wrap = el("div", "token-chips");
    wrap.append(el("span", "muted small", "Insert a field:"));
    list.forEach(f => {
      const b = el("button", "token-chip", f.token); b.type = "button"; b.title = `${f.label}: filled in from each agreement`;
      b.addEventListener("click", () => {
        const s = target.selectionStart ?? target.value.length, e = target.selectionEnd ?? s;
        target.setRangeText(f.token, s, e, "end"); target.focus(); target.dispatchEvent(new Event("input"));
      });
      wrap.append(b);
    });
    return wrap;
  }

  // ------------------------------------------------------------------ Correct › Edit the agreement
  async function correctAgreement(envelope) {
    const d = await api(`/api/esign/envelopes/${envelope.id}/wording`);
    window.portalView?.("esign");
    window.portalMark?.(`#/envelope/${envelope.id}`);
    const view = $("esign-view"); view.replaceChildren();
    const state = {details: {}, clauses: {}, dirty: false};
    const leave = () => { if (state.dirty && !confirm("Leave without sending the correction? Your changes are not saved.")) return; return window.esignOpen(envelope.id); };
    view.append(backLink(`Envelope ${d.envelope.ref}`, leave));
    view.append(pageHead(`CORRECT ENVELOPE ${d.envelope.ref}`, "Edit the agreement",
      "Change what needs changing. The agreement is made again with the same reference, it takes the place of the copy in this envelope, and the client signs the corrected agreement. The earlier version is kept in the agreement's history."));
    if (d.blocked) {
      view.append(el("div", "notice notice-warning", d.blocked));
      view.append(button("Back to the envelope", () => window.esignOpen(envelope.id), "button button-primary"));
      return;
    }
    if (d.signed.length) view.append(el("div", "notice notice-warning", `${d.signed.join(", ")} already signed. Their signature does not carry over to the corrected agreement: they will be asked to sign it again.`));

    const layout = el("div", "correct-layout"); const main = el("div", "correct-main"); const side = el("aside", "correct-side");
    layout.append(main, side); view.append(layout);

    // 1. details
    const details = el("section", "card correct-section");
    details.append(el("h2", "", "1. Details"), el("p", "muted small", "The values printed in the agreement. A change here reaches every clause that uses it."));
    const grid = el("div", "correct-grid");
    d.details.forEach(x => {
      let control;
      if (x.type === "state") control = select(d.states.map(s => [s, s]), x.value);
      else if (x.type === "long") control = textarea(x.value, {rows: 4, maxLength: x.limit});
      else if (x.type === "date") control = input(x.value, "date");
      else if (x.type === "days") control = input(x.value, "number", {min: 1, max: 180, step: 1});
      else control = input(x.value, x.type === "email" ? "email" : "text", {maxLength: x.limit});
      control.addEventListener("input", () => { state.details[x.key] = control.value; state.dirty = true; summary(); });
      control.addEventListener("change", () => { state.details[x.key] = control.value; state.dirty = true; summary(); });
      const f = field(x.label + (x.required ? "" : " (optional)"), control);
      if (x.type === "long") f.classList.add("wide");
      grid.append(f);
    });
    details.append(grid); main.append(details);

    // 2. clauses of each agreement
    let n = 2;
    const search = input("", "search", {placeholder: "Find a clause or a phrase"}); search.setAttribute("aria-label", "Find a clause");
    const sections = [];
    d.documents.forEach(doc => {
      const sec = el("section", "card correct-section");
      sec.append(el("h2", "", `${n++}. ${doc.title}`), el("p", "muted small", `${doc.clauses.length} clauses. Open a clause to change its wording; tables (fees) and the signature page stay as generated.`));
      const list = el("div", "clause-list");
      doc.clauses.forEach(cl => {
        const card = el("details", "clause-card"); card.dataset.find = `${cl.heading} ${cl.text}`.toLowerCase();
        const sum = el("summary", "clause-head");
        sum.append(el("span", `clause-title level-${cl.level}`, cl.heading || "Opening"));
        const flags = el("span", "clause-flags");
        if (cl.changed) flags.append(chip("info", "Changed for this agreement"));
        if (cl.locked) flags.append(chip("muted", "Locked"));
        sum.append(flags); card.append(sum);
        const body = el("div", "clause-body");
        if (cl.locked) {
          body.append(el("p", "notice notice-info", "This clause is locked in the clause library, so only a Super Admin can change it."));
          const text = el("div", "clause-text"); text.textContent = cl.text; body.append(text);
        } else {
          const box = textarea(cl.text, {rows: Math.min(18, Math.max(4, Math.ceil(cl.text.length / 110))), maxLength: 20000});
          box.setAttribute("aria-label", `Wording of ${cl.heading || "the opening"}`);
          const diff = el("div", "clause-diff"); diff.hidden = true;
          const status = el("span", "muted small");
          const update = () => {
            const changed = !same(box.value, cl.text);
            state.clauses[doc.kind] = state.clauses[doc.kind] || {};
            if (changed) state.clauses[doc.kind][cl.key] = box.value; else delete state.clauses[doc.kind][cl.key];
            card.classList.toggle("is-edited", changed);
            status.textContent = changed ? "Edited" : "";
            diff.hidden = !changed; diff.replaceChildren(); if (changed) { diff.append(el("p", "eyebrow", "What changes")); diff.append(compare(cl.text, box.value)); }
            state.dirty = true; summary();
          };
          box.addEventListener("input", update);
          const actions = el("div", "clause-actions");
          actions.append(status, el("span", "grow"));
          actions.append(button("Undo my changes", () => { box.value = cl.text; update(); }));
          if (cl.changed) actions.append(button("Put back the standard wording", () => {
            state.clauses[doc.kind] = state.clauses[doc.kind] || {}; state.clauses[doc.kind][cl.key] = null;
            box.value = cl.text; box.disabled = true; card.classList.add("is-edited"); status.textContent = "Standard wording will be put back"; state.dirty = true; summary();
          }));
          body.append(box, tokensNote(), diff, actions);
        }
        card.append(body); list.append(card);
      });
      sec.append(list); sections.push(sec);
    });
    if (sections.length) {
      const bar = el("div", "clause-search"); bar.append(search); main.append(bar);
      search.addEventListener("input", () => {
        const q = search.value.trim().toLowerCase();
        view.querySelectorAll(".clause-card").forEach(c => { c.hidden = !!q && !c.dataset.find.includes(q); if (q && !c.hidden) c.open = true; });
      });
      sections.forEach(s => main.append(s));
    }
    function tokensNote() { return el("p", "field-note", "Write each paragraph on its own line. Paragraphs you do not change keep their formatting."); }

    // 3. send
    const send = el("section", "card correct-section correct-send");
    send.append(el("h2", "", "Send the corrected agreement"));
    const reason = textarea("", {rows: 2, maxLength: 500, placeholder: "For example: the client asked for a later start date"});
    send.append(field("Why is it corrected? (kept in the activity, not sent to the client)", reason));
    const changes = el("ul", "correct-changes");
    send.append(el("p", "eyebrow", "The client will see"), changes);
    const go = button("Save and send for signature", async () => {
      const body = {version: d.envelope.version, reason: reason.value, details: state.details, clauses: state.clauses};
      if (!Object.keys(state.details).length && !Object.values(state.clauses).some(x => Object.keys(x).length)) throw new Error("Change a detail or a clause first.");
      if (!reason.value.trim()) { reason.focus(); throw new Error("Write why the agreement is corrected."); }
      if (!confirm("Send the corrected agreement? The earlier links stop working at once, and everyone signs the corrected copy.")) return;
      go.textContent = "Preparing the corrected agreement…";
      try {
        const r = await api(`/api/esign/envelopes/${envelope.id}/wording`, body);
        state.dirty = false;
        ok(`Corrected and sent. ${r.result.notified} ${r.result.notified === 1 ? "person was" : "people were"} emailed the corrected agreement${r.result.signed_before ? `; ${r.result.signed_before} will sign again` : ""}. The earlier version is kept.`);
        await window.esignOpen(envelope.id);
      } finally { go.textContent = "Save and send for signature"; }
    }, "button button-primary");
    send.append(go);
    side.append(send);
    function summary() {
      changes.replaceChildren();
      const labels = Object.fromEntries(d.details.map(x => [x.key, x]));
      Object.entries(state.details).forEach(([k, v]) => { if (String(v) !== String(labels[k].value)) changes.append(el("li", "", `${labels[k].label}: ${v || "(removed)"}`)); });
      d.documents.forEach(doc => Object.entries(state.clauses[doc.kind] || {}).forEach(([k, v]) => {
        const cl = doc.clauses.find(x => x.key === k);
        changes.append(el("li", "", `${KIND_TITLES[doc.kind]}, ${cl?.heading || "Opening"}: ${v === null ? "standard wording restored" : "wording updated"}`));
      }));
      if (!changes.children.length) changes.append(el("li", "muted", "Nothing changed yet."));
    }
    summary();
  }

  // ------------------------------------------------------------------ Correct › Replace, remove or add documents
  function readFile(file) {
    return new Promise((resolve, reject) => {
      if (file.size > 15 * 1024 * 1024) { reject(new Error(`${file.name} is larger than 15 MB.`)); return; }
      const r = new FileReader();
      r.onload = () => resolve(String(r.result).split(",")[1] || "");
      r.onerror = () => reject(new Error(`${file.name} could not be read.`));
      r.readAsDataURL(file);
    });
  }
  function correctDocuments(e) {
    const docs = e.documents.filter(x => x.source !== "attachment");
    const rows = [];
    dialog(`Correct the documents · ${e.ref}`, body => {
      body.append(el("p", "portal-note", "Replace a document with a corrected file, take one out, or add one. The earlier files are kept with the envelope. The earlier links stop working, and everyone is asked to sign the corrected envelope."));
      const list = el("div", "doc-fix-list");
      docs.forEach(d => {
        const row = el("div", "doc-fix");
        const name = el("div"); name.append(el("strong", "", d.name), el("small", "muted", ` ${d.pages} page${d.pages === 1 ? "" : "s"}`));
        const what = select([["keep", "Keep"], ["replace", "Replace with a file…"], ["remove", "Remove"]], "keep"); what.setAttribute("aria-label", `What to do with ${d.name}`);
        const file = el("input"); file.type = "file"; file.accept = ".pdf,.docx,.doc,.png,.jpg,.jpeg"; file.hidden = true; file.setAttribute("aria-label", `Replacement for ${d.name}`);
        what.addEventListener("change", () => { file.hidden = what.value !== "replace"; });
        row.append(name, what, file); list.append(row);
        rows.push({d, what, file});
      });
      body.append(list);
      const add = el("input"); add.type = "file"; add.multiple = true; add.accept = ".pdf,.docx,.doc,.png,.jpg,.jpeg";
      body.append(field("Add documents (optional)", add, "PDF, Word or an image, up to 15 MB each."));
      rows.add = add;
      const reason = textarea("", {rows: 2, maxLength: 500}); rows.reason = reason;
      body.append(field("Why are the documents corrected? (kept in the activity)", reason));
      const message = textarea("", {rows: 3, maxLength: 1000, placeholder: "For example: we updated the fee schedule as discussed."}); rows.message = message;
      body.append(field("Message to the recipients (optional)", message, "Their email lists what changed; this note comes first."));
    }, "Save and send for signature", async () => {
      const operations = [];
      for (const r of rows) {
        if (r.what.value === "remove") operations.push({op: "remove", id: r.d.id});
        if (r.what.value === "replace") {
          const f = r.file.files[0]; if (!f) throw new Error(`Choose the file that replaces ${r.d.name}.`);
          operations.push({op: "replace", id: r.d.id, name: f.name, data: await readFile(f)});
        }
      }
      for (const f of rows.add.files) operations.push({op: "add", name: f.name, data: await readFile(f)});
      if (!operations.length) throw new Error("Choose a document to replace or remove, or add one.");
      if (!rows.reason.value.trim()) throw new Error("Write why the documents are corrected.");
      const r = await api(`/api/esign/envelopes/${e.id}/correct-documents`, {version: e.version, reason: rows.reason.value, message: rows.message.value, operations});
      const check = r.result.check_fields || [];
      ok(`Corrected and sent to ${r.result.notified} ${r.result.notified === 1 ? "person" : "people"}. ` +
        (check.length ? `Place the fields on ${check.join(", ")} under Correct › Recipients and fields.` : "The earlier files are kept with the envelope."));
      await window.esignOpen(e.id);
    });
  }

  window.tfscWording = {correct: e => correctAgreement(e).catch(fail), documents: correctDocuments};

  // ------------------------------------------------------------------ Admin › Clause library
  const lib = {entity: "", kind: "services", config: null, open: ""};
  async function clauses() {
    const view = $("admin-view");
    if (!lib.config) lib.config = await api("/api/config");
    if (!lib.entity) lib.entity = lib.config.entities[0]?.name || "";
    const d = await api(`/api/clauses?entity=${encodeURIComponent(lib.entity)}&kind=${lib.kind}`);
    view.replaceChildren();
    view.append(pageHead("ADMIN", "Clause library",
      "Your company's own wording for any clause of the BAA, the Services Agreement and the NDA. Every new agreement uses it from the moment you save. Agreements already made keep the wording they were made with. Every change is kept, with who made it and when."));
    const bar = el("div", "portal-toolbar clause-toolbar");
    if (lib.config.entities.length > 1) {
      const company = select(lib.config.entities.map(x => [x.name, x.short || x.name]), lib.entity); company.setAttribute("aria-label", "Company");
      company.addEventListener("change", () => { lib.entity = company.value; lib.open = ""; clauses().catch(fail); });
      bar.append(company);
    }
    const tabs = el("div", "segmented"); tabs.setAttribute("role", "tablist");
    Object.entries(KIND_TITLES).forEach(([k, label]) => {
      const t = el("button", "", label); t.type = "button"; t.setAttribute("aria-pressed", String(lib.kind === k));
      t.addEventListener("click", () => { lib.kind = k; lib.open = ""; clauses().catch(fail); });
      tabs.append(t);
    });
    const find = input("", "search", {placeholder: "Find a clause"}); find.setAttribute("aria-label", "Find a clause");
    bar.append(tabs, find); view.append(bar);
    const own = d.clauses.filter(x => x.text).length, locked = d.clauses.filter(x => x.locked).length;
    view.append(el("p", "muted small clause-count", `${d.clauses.length} clauses · ${own} with your own wording · ${locked} locked`));
    const list = el("div", "clause-list");
    d.clauses.forEach(cl => list.append(clauseCard(d, cl)));
    view.append(list);
    find.addEventListener("input", () => { const q = find.value.trim().toLowerCase(); list.querySelectorAll(".clause-card").forEach(c => { c.hidden = !!q && !c.dataset.find.includes(q); }); });
  }
  function clauseCard(d, cl) {
    const card = el("details", "clause-card" + (cl.text ? " is-edited" : "")); card.dataset.find = `${cl.heading} ${cl.text || cl.standard}`.toLowerCase();
    if (lib.open === cl.key) card.open = true;
    const sum = el("summary", "clause-head");
    sum.append(el("span", `clause-title level-${cl.level}`, cl.heading || "Opening"));
    const flags = el("span", "clause-flags");
    flags.append(cl.text ? chip("info", `Your wording · version ${cl.version}`) : chip("muted", "Standard wording"));
    if (cl.locked) flags.append(chip("warning", "Locked"));
    sum.append(flags); card.append(sum);
    const body = el("div", "clause-body");
    if (cl.changed_at) body.append(el("p", "muted small", `Last changed by ${cl.changed_by || "a Super Admin"} · ${when(cl.changed_at)}${cl.note ? ` · ${cl.note}` : ""}`));
    const box = textarea(cl.text || cl.standard, {rows: Math.min(18, Math.max(4, Math.ceil((cl.text || cl.standard).length / 110))), maxLength: 20000});
    box.setAttribute("aria-label", `Wording of ${cl.heading || "the opening"}`);
    const diff = el("div", "clause-diff"); diff.hidden = !cl.text;
    const showDiff = () => { diff.replaceChildren(); const changed = !same(box.value, cl.standard); diff.hidden = !changed; if (changed) { diff.append(el("p", "eyebrow", "Compared with the standard wording")); diff.append(compare(cl.standard, box.value)); } };
    box.addEventListener("input", showDiff); showDiff();
    const lock = el("label", "check-inline"); const lockBox = el("input"); lockBox.type = "checkbox"; lockBox.checked = cl.locked;
    lock.append(lockBox, document.createTextNode(" Lock this clause: corrections of an agreement cannot change it (a Super Admin still can)"));
    const note = input(cl.note || "", "text", {maxLength: 300, placeholder: "Note for the history (optional), e.g. approved by counsel"});
    note.setAttribute("aria-label", "Note for the history");
    const actions = el("div", "clause-actions");
    actions.append(button("History", () => showHistory(d, cl)), el("span", "grow"));
    if (cl.text) actions.append(button("Put back the standard wording", async () => {
      if (!confirm("Use the standard wording for this clause in new agreements? Your wording stays in the history.")) return;
      lib.open = cl.key; await api("/api/clauses", {entity: d.entity, kind: d.kind, key: cl.key, standard: true, locked: lockBox.checked, note: note.value});
      ok("New agreements use the standard wording for this clause again."); await clauses();
    }));
    actions.append(button("Save", async () => {
      lib.open = cl.key; await api("/api/clauses", {entity: d.entity, kind: d.kind, key: cl.key, text: box.value, locked: lockBox.checked, note: note.value});
      ok("Saved. New agreements use this wording from now on; agreements already made keep theirs."); await clauses();
    }, "button button-primary"));
    body.append(box, tokens(box, d.fields), diff, lock, note, actions);
    card.append(body);
    return card;
  }
  async function showHistory(d, cl) {
    const h = await api(`/api/clauses/history?entity=${encodeURIComponent(d.entity)}&kind=${d.kind}&key=${encodeURIComponent(cl.key)}`);
    dialog(`History · ${cl.heading || "Opening"}`, body => {
      if (!h.versions.length) { body.append(el("p", "muted", "This clause has always used the standard wording.")); return; }
      const list = el("ol", "clause-history");
      h.versions.forEach(v => {
        const li = el("li");
        li.append(el("strong", "", `Version ${v.version} · ${v.by || "a Super Admin"} · ${when(v.created)}`));
        li.append(el("small", "muted", [v.text ? "Own wording" : "Standard wording", v.locked ? "locked" : "", v.note].filter(Boolean).join(" · ")));
        if (v.text) { const t = el("div", "clause-text"); t.textContent = v.text; li.append(t); }
        list.append(li);
      });
      body.append(list);
    }, "Close", async () => {});
  }
  window.clausesShow = () => clauses().catch(fail);
})();
