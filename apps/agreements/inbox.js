/* Inbox (release 5.6): every email reply a client sent to an envelope, for the sender and for everyone with team access to
   replies. Read it, answer it from the company mailbox, mark it handled. */
"use strict";
(() => {
  const {$, el, fail, ok, button, api, when, textarea, chip, pageHead, size} = window.tfscKit;
  const state = {tab: "open", q: "", page: 0};
  const view = () => $("inbox-view");

  async function count() {
    try {
      const d = await api("/api/inbox/count");
      const b = $("inbox-count"); if (!b) return;
      b.textContent = String(d.open || ""); b.hidden = !d.open;
    } catch (_) { /* the count is a hint; the page itself reports problems */ }
  }
  window.inboxCount = count;

  async function show(tab) {
    if (tab) state.tab = tab;
    const root = view();
    const d = await api(`/api/inbox?state=${state.tab}&q=${encodeURIComponent(state.q)}&page=${state.page}`);
    const b = $("inbox-count"); if (b) { b.textContent = String(d.open || ""); b.hidden = !d.open; }
    root.replaceChildren();
    root.append(pageHead("INBOX", "Client replies", "Every email a client sent back to an envelope. Answer it from here (it goes from the company mailbox) and mark it handled, so everyone on the team knows it is taken care of."));
    const bar = el("div", "portal-toolbar inbox-toolbar");
    const tabs = el("div", "segmented"); tabs.setAttribute("role", "tablist");
    [["open", `Open${d.open ? ` (${d.open})` : ""}`], ["handled", "Handled"], ["all", "All replies"]].forEach(([key, label]) => {
      const t = el("button", "", label); t.type = "button"; t.setAttribute("aria-pressed", String(state.tab === key));
      t.addEventListener("click", () => { state.tab = key; state.page = 0; window.portalMark?.(`#/inbox/${key}`); show().catch(fail); });
      tabs.append(t);
    });
    const search = el("input"); search.type = "search"; search.placeholder = "Search sender, subject or text"; search.value = state.q; search.setAttribute("aria-label", "Search replies");
    search.addEventListener("keydown", e => { if (e.key === "Enter") { state.q = search.value.trim(); state.page = 0; show().catch(fail); } });
    bar.append(tabs, search, button("Search", () => { state.q = search.value.trim(); state.page = 0; return show(); }));
    root.append(bar);
    if (!d.items.length) {
      root.append(el("div", "empty-state", state.tab === "open" ? "No client reply is waiting. Replies to your envelopes (and to everyone's, with team access) appear here as they arrive."
        : state.q ? "No reply matches your search." : "No replies here yet."));
    }
    const list = el("div", "inbox-list");
    d.items.forEach(item => list.append(card(item)));
    root.append(list);
    if (state.page || d.has_more) {
      const paging = el("div", "portal-paging");
      const prev = button("Previous", () => { state.page--; return show(); }); prev.disabled = !state.page;
      const next = button("Next", () => { state.page++; return show(); }); next.disabled = !d.has_more;
      paging.append(prev, el("span", "", `Page ${state.page + 1}`), next); root.append(paging);
    }
  }

  function card(item) {
    const art = el("article", "inbox-card" + (item.state.handled_at ? " is-handled" : ""));
    const head = el("div", "inbox-head");
    const who = el("div", "inbox-who");
    const name = item.from_name || item.from_addr;
    who.append(el("span", "avatar avatar-sm", name.split(/[\s@.]+/).filter(Boolean).slice(0, 2).map(x => x[0].toUpperCase()).join("") || "·"));
    const whoText = el("div"); whoText.append(el("strong", "", name), el("small", "", item.from_name ? item.from_addr : "")); who.append(whoText);
    const right = el("div", "inbox-meta");
    right.append(item.state.handled_at ? chip("success", "Handled") : chip("warning", "Open"), el("small", "", when(item.received)));
    head.append(who, right);
    art.append(head);
    art.append(el("p", "inbox-subject", item.subject || "(no subject)"));
    if (item.envelope) {
      const env = el("p", "inbox-envelope");
      const open = el("a", "", `Envelope ${item.envelope.ref}`); open.href = `#/envelope/${item.envelope.id}`;
      env.append(open, document.createTextNode(` · ${item.envelope.subject}`));
      const facts = [item.envelope.client && `Client: ${item.envelope.client}`, item.envelope.entity_short, item.envelope.mine ? "Sent by you" : `Sent by ${item.envelope.sender}`].filter(Boolean);
      env.append(el("small", "", facts.join(" · ")));
      art.append(env);
    } else {
      art.append(el("p", "inbox-envelope", "Not tied to an envelope"));
    }
    const text = el("div", "inbox-text"); text.textContent = item.snippet || "(no text)"; art.append(text);
    if (item.files.length) {
      const files = el("div", "file-links");
      item.files.forEach(f => { const a = el("a", "", `${f.name} (${size(f.size)}${f.scan === "clean" ? ", virus-scanned" : ", not scanned"})`); a.href = `/api/esign/attachments/${f.id}`; a.setAttribute("download", ""); files.append(a); });
      art.append(files);
    }
    if (item.state.answers.length) {
      const thread = el("ol", "inbox-thread");
      item.state.answers.forEach(x => { const li = el("li"); li.append(el("strong", "", `${x.by_name} answered · ${when(x.at)}`), el("p", "", x.text)); thread.append(li); });
      art.append(thread);
    }
    if (item.state.handled_at) art.append(el("p", "inbox-handled", `Marked handled by ${item.state.handled_by || "a colleague"} · ${when(item.state.handled_at)}`));
    const actions = el("div", "inbox-actions");
    const composer = el("div", "inbox-composer"); composer.hidden = true;
    const box = textarea("", {rows: 5, maxLength: 8000, placeholder: `Write to ${name}…`}); box.setAttribute("aria-label", `Answer ${name}`);
    const done = el("label", "check-inline"); const doneBox = el("input"); doneBox.type = "checkbox"; doneBox.checked = true; done.append(doneBox, document.createTextNode(" Mark handled after sending"));
    const send = button("Send answer", async () => {
      const d = await api(`/api/inbox/${item.id}/answer`, {text: box.value, handled: doneBox.checked});
      item.state = d.state; ok(`Your answer to ${name} is on its way from the company mailbox.`); await show(); count();
    }, "button button-primary");
    const cancel = button("Cancel", () => { composer.hidden = true; });
    const row = el("div", "inbox-composer-actions"); row.append(done, el("span", "grow"), cancel, send);
    composer.append(box, row);
    if (item.envelope) actions.append(button("Answer", () => { composer.hidden = false; box.focus(); }, "button button-primary"));
    actions.append(item.state.handled_at
      ? button("Reopen", async () => { await api(`/api/inbox/${item.id}/handled`, {handled: false}); ok("Reopened."); await show(); count(); })
      : button("Mark handled", async () => { await api(`/api/inbox/${item.id}/handled`, {handled: true}); ok("Marked handled."); await show(); count(); }));
    if (item.envelope) { const open = el("a", "button button-quiet", "Open envelope"); open.href = `#/envelope/${item.envelope.id}`; actions.append(open); }
    art.append(actions, composer);
    return art;
  }

  window.inboxShow = tab => show(["open", "handled", "all"].includes(tab) ? tab : undefined);
})();
