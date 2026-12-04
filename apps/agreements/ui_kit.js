/* Small shared helpers for the 5.6 screens (Inbox, Clause library, Correct the agreement): elements, buttons, requests, dialogs. */
"use strict";
(() => {
  const $ = id => document.getElementById(id);
  function el(tag, cls, text) { const e = document.createElement(tag); if (cls) e.className = cls; if (text !== undefined && text !== null) e.textContent = String(text); return e; }
  function fail(e) { if (!e || !e.message) return; const box = $("app-error"); box.textContent = e.message; box.hidden = false; box.scrollIntoView({behavior: "smooth", block: "center"}); }
  let toastTimer = null;
  function ok(text) { $("app-error").hidden = true; let t = document.querySelector(".toast"); if (!t) { t = el("div", "toast"); t.setAttribute("role", "status"); document.body.append(t); } t.textContent = text; t.hidden = false; clearTimeout(toastTimer); toastTimer = setTimeout(() => { t.hidden = true; }, 6000); }
  // A button does nothing while its action is still running: a double click never sends an email twice.
  function button(text, fn, cls = "button button-quiet") {
    const b = el("button", cls, text); b.type = "button";
    b.addEventListener("click", event => { event.stopPropagation(); if (b.dataset.busy) return; b.dataset.busy = "1"; b.setAttribute("aria-busy", "true");
      Promise.resolve().then(fn).catch(fail).finally(() => { delete b.dataset.busy; b.removeAttribute("aria-busy"); }); });
    return b;
  }
  const csrf = () => document.querySelector('meta[name="csrf-token"]').content;
  async function api(path, body) {
    const r = await fetch(path, {method: body === undefined ? "GET" : "POST", headers: body === undefined ? {} : {"Content-Type": "application/json", "X-CSRF-Token": csrf()},
      body: body === undefined ? undefined : JSON.stringify(body), cache: "no-store"});
    let d = {};
    try { d = await r.json(); } catch (_) { /* empty */ }
    if (r.status === 401) { window.tfscSignIn("expired"); throw new Error("Please sign in again."); }
    if (!r.ok) throw new Error(d.error || `The request failed (${r.status}).`);
    return d;
  }
  function when(ts) { return ts ? new Date(ts * 1000).toLocaleString([], {dateStyle: "medium", timeStyle: "short"}) : ""; }
  function field(label, control, note) {
    const wrap = el("div", "field"); const l = el("label", "", label); control.id = control.id || `kit-${Math.random().toString(36).slice(2)}`; l.htmlFor = control.id;
    wrap.append(l, control); if (note) wrap.append(el("p", "field-note", note)); return wrap;
  }
  function input(value = "", type = "text", attrs = {}) { const i = el("input"); i.type = type; i.value = value ?? ""; Object.entries(attrs).forEach(([k, v]) => { i[k] = v; }); return i; }
  function textarea(value = "", attrs = {}) { const t = el("textarea"); t.value = value ?? ""; Object.entries(attrs).forEach(([k, v]) => { t[k] = v; }); return t; }
  function select(options, value) { const s = el("select"); options.forEach(([v, t]) => s.append(new Option(t, v))); s.value = value ?? options[0]?.[0] ?? ""; return s; }
  function chip(tone, label) { return el("span", `chip chip-${tone}`, label); }
  function pageHead(eyebrow, title, sub, actions) {
    const head = el("div", "page-head"); const left = el("div");
    left.append(el("p", "eyebrow", eyebrow), el("h1", "", title)); if (sub) left.append(el("p", "page-sub", sub));
    head.append(left); if (actions) head.append(actions); return head;
  }
  function backLink(text, fn) { const b = el("button", "back-link", `← ${text}`); b.type = "button"; b.addEventListener("click", () => Promise.resolve().then(fn).catch(fail)); return b; }
  function dialog(title, build, confirmText, onConfirm, danger = false) {
    const box = el("dialog", "portal-dialog");
    const form = el("form", "dialog-form"); form.method = "dialog";
    const head = el("div", "dialog-heading"); head.append(el("h2", "", title));
    const close = el("button", "icon-button", "×"); close.type = "button"; close.setAttribute("aria-label", "Close"); close.addEventListener("click", () => box.close());
    head.append(close);
    const body = el("div", "dialog-body");
    const message = el("p", "notice notice-danger"); message.hidden = true;
    build(body);
    body.append(message);
    const foot = el("div", "dialog-footer"); const actions = el("span", "dialog-footer-actions");
    const cancel = el("button", "button button-quiet", "Cancel"); cancel.type = "button"; cancel.addEventListener("click", () => box.close());
    const confirmButton = el("button", danger ? "button button-danger" : "button button-primary", confirmText); confirmButton.type = "submit";
    actions.append(cancel, confirmButton); foot.append(el("span"), actions);
    form.append(body, foot);
    form.addEventListener("submit", async event => {
      event.preventDefault(); confirmButton.disabled = true; message.hidden = true;
      try { await onConfirm(form); box.close(); }
      catch (e) { message.textContent = e.message; message.hidden = false; }
      finally { confirmButton.disabled = false; }
    });
    box.append(head, form); document.body.append(box);
    box.addEventListener("close", () => box.remove());
    box.showModal();
    return box;
  }
  function size(bytes) { return bytes < 1024 * 1024 ? `${Math.max(1, Math.round(bytes / 1024))} KB` : `${(bytes / 1048576).toFixed(1)} MB`; }
  window.tfscKit = {$, el, fail, ok, button, api, when, field, input, textarea, select, chip, pageHead, backLink, dialog, size};
})();
