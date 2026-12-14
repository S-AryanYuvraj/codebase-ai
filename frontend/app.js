// Workspace frontend, no build step. All API text goes in through
// textContent and DOM nodes, never innerHTML, so answers, code and
// diffs cannot inject markup into the page.
"use strict";

const $ = (id) => document.getElementById(id);
const HISTORY_KEY = "codebase-ai-history";
const RECENTS_KEY = "codebase-ai-recent-imports";
const MAX_ZIP_BYTES = 4 * 1024 * 1024;
const MAX_SHARED_QUESTION = 500;
const MAX_RENDERED_LINES = 5000;
const DEFAULT_QUESTION =
  "How does apply_discount handle the SAVE10 coupon?";
const SAMPLE_QUESTIONS = [
  ["SAVE10 discount", "How does apply_discount handle the SAVE10 coupon?"],
  ["Password hashing", "How are passwords hashed and verified?"],
  ["Cancel a shipped order", "Can a customer stop a parcel that already left?"],
  ["Free delivery", "When do customers pay nothing for delivery?"],
  ["Payment signature", "How does verify_payment_signature check a payment?"],
];
const GENERIC_QUESTIONS = [
  ["What does it do?", "What does this repo do, and where is the main entry point?"],
  ["How is it organised?", "How is this codebase organised? Name the main modules."],
  ["Config and settings", "Where are configuration and settings loaded?"],
  ["Error handling", "How does this code handle errors?"],
  ["Tests", "What tests exist, and what do they cover?"],
];
let lastAnswer = null;
/* The workspace session every workspace, file, ask, and evaluator call
   is scoped to. The source_id lives only in this in-memory object. It
   is sent as the X-Source-Id header, never in a URL, a request body,
   localStorage, or a share link. Boot creates a fresh sample session
   for this visit, and every import creates its own session, so another
   visitor cannot replace this workspace. An import replaces the
   current source only after success, so a failed or cancelled import
   leaves the old workspace untouched. */
let currentSource = {
  source_id: null, type: "sample", label: "Sample shop", url: null,
  ref: null, imported_at: null, history_scope: null, recent_time: null,
};
let importController = null;
let importRun = 0;
let importPhaseTimer = null;
let workspaceGeneration = 0;
let importSessionCounter = 0;
/* Question kept across an expiry, reimport, or switch to the sample. */
let pendingQuestion = "";
/* Identity of a session the server has told us is gone (409). */
let expiredIdentity = null;

function isSampleSource(source) {
  const s = source || currentSource;
  return String(s.type || "").toLowerCase().includes("sample");
}

/* A workspace is identified by its type and session id, not by its
   label. Two zips with the same file name, or the same repo imported
   twice, are different sessions. */
function sourceIdentity(source) {
  const s = source || currentSource;
  return String(s.type || "unknown").toLowerCase() + ":" +
    (s.source_id || "pending");
}

function isExpiredSource(source) {
  return Boolean(expiredIdentity) &&
    expiredIdentity === sourceIdentity(source);
}

/* History is kept in this browser, so its key must never contain the
   session id. The sample and a public GitHub URL are stable scopes.
   A zip gets a scope unique to that import (label plus import time),
   so two zips with the same name do not share history. Zip contents
   are never stored. */
function historyScope(source) {
  const s = source || currentSource;
  if (isSampleSource(s)) return "sample";
  const type = String(s.type || "").toLowerCase();
  if (type.includes("github") && s.url) return "github:" + s.url;
  if (s.history_scope) return s.history_scope;
  if (type.includes("local")) return "local:" + s.label;
  return type + ":" + s.label + ":" + (s.imported_at || "session");
}

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

/* The session id is sent only as a header, and only on the calls that
   need a workspace: ask, workspace, file, and evaluate. Health,
   imports, and the PR reviewer get no session header. The reviewer
   checks the diff you paste and does not use the workspace at all. */
function apiHeaders(json, source) {
  const headers = {};
  if (json !== false) headers["Content-Type"] = "application/json";
  const keyInput = $("apiKey");
  const apiKey = keyInput ? keyInput.value.trim() : "";
  if (apiKey) headers["X-API-Key"] = apiKey;
  if (source && source.source_id) {
    headers["X-Source-Id"] = source.source_id;
  }
  return headers;
}

function errorDetail(data) {
  if (!data || typeof data !== "object") return "";
  if (typeof data.detail === "string") return data.detail;
  if (Array.isArray(data.detail)) {
    return data.detail
      .map((item) => (item && (item.msg || item.message)) || "")
      .filter(Boolean).join(". ");
  }
  if (data.detail && typeof data.detail === "object") {
    return data.detail.message || data.detail.detail || "";
  }
  return data.message || data.error || "";
}

function errorCode(data) {
  if (!data || typeof data !== "object") return "";
  if (data.detail && typeof data.detail === "object" &&
      typeof data.detail.code === "string") {
    return data.detail.code;
  }
  return typeof data.code === "string" ? data.code : "";
}

async function requestJson(url, options) {
  const res = await fetch(url, options || {});
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const err = new Error(
      errorDetail(data) || ("Request failed, HTTP " + res.status));
    err.status = res.status;
    err.code = errorCode(data);
    throw err;
  }
  return data;
}

function postJson(url, body, options) {
  const opts = Object.assign({}, options || {});
  const source = opts.source || null;
  delete opts.source;
  return requestJson(url, Object.assign({
    method: "POST",
    headers: apiHeaders(true, source),
    body: JSON.stringify(body || {}),
  }, opts));
}

function getJson(url, options) {
  const opts = Object.assign({}, options || {});
  const source = opts.source || null;
  delete opts.source;
  return requestJson(url, Object.assign(
    { headers: apiHeaders(true, source) }, opts));
}

/* A 409 with code workspace_expired means this session is absent or
   unknown on the server. The evaluator also uses 409 for its
   sample-only rule, so that code must not be read as an expiry. */
function isWorkspaceExpired(err, source, context) {
  if (!err || err.status !== 409) return false;
  if (err.code) return err.code === "workspace_expired";
  if (/expired|unknown.*(source|session|workspace)/i
      .test(err.message || "")) {
    return true;
  }
  /* No code to go on. Ask, workspace, and file only use 409 for an
     expired session. The evaluator also uses it for its sample-only
     rule, so there a bare 409 on an imported repo means sample only. */
  if (context === "evaluate") return isSampleSource(source);
  return true;
}

/* Shared questions come from the URL, so cap them, strip control
   characters, and only ever prefill them. They never run on their
   own. Only the built-in sample question may auto-run on boot. */
function sanitizeSharedQuestion(raw) {
  if (typeof raw !== "string") return "";
  return raw
    .replace(/[\u0000-\u001f\u007f]/g, " ")
    .replace(/\s+/g, " ")
    .trim()
    .slice(0, MAX_SHARED_QUESTION)
    .trim();
}

function capShareQuestion(question) {
  return sanitizeSharedQuestion(question);
}

/* A session id must never travel in a link. If an old or crafted link
   carries one, ignore it and take it out of the address bar. This
   visit always creates its own session instead. */
function stripSessionFromUrl() {
  try {
    const url = new URL(location.href);
    let changed = false;
    ["source_id", "sourceId", "session_id"].forEach((name) => {
      if (url.searchParams.has(name)) {
        url.searchParams.delete(name);
        changed = true;
      }
    });
    if (changed && history && history.replaceState) {
      history.replaceState(null, "", url.pathname + url.search + url.hash);
    }
  } catch (err) {
    /* a clean address bar is a nicety, never block the page on it */
  }
}

/* Say plainly where code snippets may go, based on what health
   reports. No model key means labelled extractive fallback on the
   server, and nothing is sent to a model provider. */
function providerDisclosure(health) {
  const data = health && typeof health === "object" ? health : {};
  const raw = data.provider || data.llm_provider ||
    data.model_provider || data.modelProvider || "";
  const provider = typeof raw === "string" ? raw.trim() : "";
  const lower = provider.toLowerCase();
  const keyFlags = [
    data.model_configured, data.provider_configured,
    data.has_model_key, data.model_key_configured,
    data.api_key_configured,
  ].filter((value) => typeof value === "boolean");
  const noKey = data.fallback === true ||
    data.extractive_fallback === true ||
    lower.includes("mock") || lower.includes("fallback") ||
    lower.startsWith("extractive") || lower === "none" ||
    keyFlags.includes(false);
  if (noKey) {
    return "No model key is configured on this server, so answers " +
      "use labelled extractive fallback on the server. Your code " +
      "and questions are not sent to a model provider.";
  }
  if (provider) {
    return "A model provider is configured on this server (" +
      provider + "). Relevant code snippets and your question may " +
      "be sent to " + provider + " to write the answer.";
  }
  return "If a model key is configured on the server, relevant code " +
    "snippets and your question may be sent to that model provider. " +
    "If no model key is configured, answers use labelled extractive " +
    "fallback on the server.";
}

function updateProviderNote(health) {
  const note = $("providerNote");
  if (note) note.textContent = providerDisclosure(health);
}

function cleanAnswerText(text) {
  return String(text || "")
    .replace(/\s*\[[^\]\s]+:\d+-\d+\]/g, "")
    .replace(/[ \t]+\n/g, "\n")
    .trim();
}

function setRepoStatus(state, text) {
  const dot = document.querySelector("#repoStatus .status-dot");
  if (dot) dot.className = "status-dot " + state;
  $("repoStatusText").textContent = text;
}

/* Expiry: the server no longer knows this session. Keep the question,
   say what happened in plain words, and offer two clear ways out.
   Import the same repo again, or switch to a fresh sample session.
   Nothing is silently swapped under the user. */
function capturePendingQuestion(question) {
  const fromBox = $("question") ? $("question").value.trim() : "";
  pendingQuestion = (question && String(question).trim()) ||
    pendingQuestion || fromBox || "";
  if (pendingQuestion && $("question")) {
    $("question").value = pendingQuestion;
  }
  return pendingQuestion;
}

function expiredReimportLabel(source) {
  const s = source || currentSource;
  const type = String(s.type || "").toLowerCase();
  if (type.includes("github")) return "Import this GitHub repo again";
  if (type.includes("zip")) return "Pick the zip again";
  if (isSampleSource(s)) return "Load the sample again";
  return "Import again";
}

function showWorkspaceExpired(question, source) {
  const s = source || currentSource;
  if (sourceIdentity(s) !== sourceIdentity(currentSource)) return;
  expiredIdentity = sourceIdentity(s);
  capturePendingQuestion(question);
  const banner = $("expiredBanner");
  if (banner) {
    $("expiredTitle").textContent = s.source_id
      ? "This workspace session has expired"
      : "No workspace session yet";
    $("expiredText").textContent =
      "The server no longer has " + s.label + " for this visit. " +
      "Import it again, or switch to the sample. " +
      (pendingQuestion
        ? "Your question is kept in the box below, ready to ask again."
        : "Nothing was switched for you.");
    $("expiredReimport").textContent = expiredReimportLabel(s);
    $("expiredSample").hidden = isSampleSource(s);
    banner.hidden = false;
  }
  setRepoStatus("error", "Workspace session expired");
}

function hideWorkspaceExpired() {
  const banner = $("expiredBanner");
  if (banner) banner.hidden = true;
}

function switchToSamplePreserving(question) {
  capturePendingQuestion(question);
  return importSample({
    saveRecent: true,
    autoAsk: false,
    preserveQuestion: pendingQuestion,
  });
}

function reimportCurrent(question) {
  capturePendingQuestion(question);
  const s = currentSource;
  const type = String(s.type || "").toLowerCase();
  if (type.includes("github") && s.url) {
    $("githubUrl").value = s.url;
    return importGithub(s.url);
  }
  if (isSampleSource(s)) {
    return importSample({
      autoAsk: false,
      preserveQuestion: pendingQuestion,
    });
  }
  /* Zip contents are not stored, so the file has to be picked again.
     The question stays in the box and is restored after the import. */
  const panel = $("importPanel");
  if (panel && panel.scrollIntoView) {
    panel.scrollIntoView({ block: "start" });
  }
  showImportError(
    "Pick " + s.label + " again to start a new session. " +
    "Your question is kept below.",
    type.includes("zip") ? $("zipDropzone") : $("githubUrl"));
  return false;
}

function expiredActions(question) {
  const actions = el("div", "actions");
  const again = el("button", "ghost", expiredReimportLabel(currentSource));
  again.type = "button";
  again.addEventListener("click", () => reimportCurrent(question));
  actions.append(again);
  if (!isSampleSource()) {
    const sample = el("button", "ghost", "Switch to sample");
    sample.type = "button";
    sample.addEventListener("click", () =>
      switchToSamplePreserving(question));
    actions.append(sample);
  }
  return actions;
}

function expiredCard(question, source) {
  const s = source || currentSource;
  const card = el("div", "error-card");
  card.append(
    el("strong", "", "This workspace session has expired"),
    el("span", "", "The server no longer has " + s.label +
      " for this visit, so this was not answered from some other " +
      "repo. Import it again, or switch to the sample." +
      (question ? " Your question is kept in the box below." : "")),
    expiredActions(question)
  );
  return card;
}

$("expiredReimport").addEventListener("click", () => reimportCurrent());
$("expiredSample").addEventListener("click", () =>
  switchToSamplePreserving());

/* Import: GitHub URL, zip upload, or the sample shop.
   One request does fetch plus indexing, so progress is indeterminate:
   the phase label moves validate, then fetch or upload, then index. */
function humanSourceType(source) {
  const type = String(source.type || "").toLowerCase();
  if (type.includes("github")) return "GitHub repo";
  if (type.includes("zip")) return "Zip upload";
  if (type.includes("sample")) return "Sample shop";
  if (type.includes("local")) return "Local folder";
  return "Imported repo";
}

function validationError(message) {
  const err = new Error(message);
  err.isValidation = true;
  return err;
}

function validateGithubUrl(raw) {
  const text = String(raw || "").trim();
  if (!text) throw validationError("Paste a GitHub repo URL first.");
  let candidate = text;
  if (/^[A-Za-z0-9][A-Za-z0-9-]*\/[A-Za-z0-9_.-]+$/.test(candidate)) {
    candidate = "https://github.com/" + candidate;
  } else if (/^(www\.)?github\.com\//i.test(candidate)) {
    candidate = "https://" + candidate;
  }
  let url;
  try {
    url = new URL(candidate);
  } catch (err) {
    throw validationError("That does not look like a URL. Use https://github.com/owner/repo.");
  }
  if (!["http:", "https:"].includes(url.protocol) ||
      !["github.com", "www.github.com"].includes(url.hostname.toLowerCase())) {
    throw validationError("Only github.com repo URLs work here. Use https://github.com/owner/repo.");
  }
  if (url.username || url.password || url.search || url.hash || url.port) {
    throw validationError("Remove any login details or query text from the URL. Public repos only, no tokens.");
  }
  const parts = url.pathname.split("/").filter(Boolean);
  const hasRef = parts.length > 2;
  if (parts.length < 2 || (hasRef && (parts[2] !== "tree" || parts.length < 4))) {
    throw validationError("Paste the repo home page or a branch page: https://github.com/owner/repo or https://github.com/owner/repo/tree/main.");
  }
  const owner = parts[0];
  const repo = parts[1].replace(/\.git$/i, "");
  const ref = hasRef ? parts.slice(3).join("/") : null;
  if (!/^[A-Za-z0-9](?:[A-Za-z0-9-]*[A-Za-z0-9])?$/.test(owner) ||
      !/^[A-Za-z0-9_.-]+$/.test(repo) || repo === "." || repo === ".." ||
      (ref && !ref.split("/").every((part) =>
        /^[A-Za-z0-9._-]+$/.test(part) && !part.startsWith(".") &&
        !part.startsWith("-") && !part.endsWith(".lock")))) {
    throw validationError("That owner, repo, or branch name does not look right. Check the URL and try again.");
  }
  return {
    url: "https://github.com/" + owner + "/" + repo +
      (ref ? "/tree/" + ref : ""),
    label: owner + "/" + repo,
    ref,
  };
}

function validateZipFile(file) {
  if (!file) throw validationError("Pick a .zip file first.");
  if (!/\.zip$/i.test(file.name || "")) {
    throw validationError("That file is not a .zip. Zip the repo folder and try again.");
  }
  if (!file.size) throw validationError("That zip is empty. Zip the repo folder and try again.");
  if (file.size > MAX_ZIP_BYTES) {
    throw validationError("That zip is " + (file.size / (1024 * 1024)).toFixed(1) +
      " MB. The hosted limit is 4 MB, so remove build output, dependencies, and .git, then try again.");
  }
}

function setImportControlsDisabled(disabled) {
  ["githubUrl", "githubImportBtn", "zipDropzone", "zipFile",
   "sampleImportBtn", "backToSample", "resetImport", "clearRecents",
   "evalBackToSample", "expiredReimport", "expiredSample"].forEach((id) => {
    const node = $(id);
    if (node) node.disabled = disabled;
  });
  document.querySelectorAll(".recent-item").forEach((node) => {
    node.disabled = disabled;
  });
}

function setImportPhase(phase, text) {
  $("importProgressText").textContent = text;
  document.querySelectorAll(".progress-steps li").forEach((step) => {
    step.classList.toggle("active", step.dataset.phase === phase);
  });
}

function showImportError(message, focusNode) {
  const box = $("importError");
  box.textContent = message;
  box.hidden = false;
  if (focusNode) focusNode.focus();
  else box.focus();
}

function clearImportError() {
  $("importError").hidden = true;
  $("importError").textContent = "";
  $("githubUrl").removeAttribute("aria-invalid");
}

function beginImport() {
  if (importController) return null;
  importController = new AbortController();
  const run = ++importRun;
  clearImportError();
  $("importPanel").setAttribute("aria-busy", "true");
  $("importProgress").hidden = false;
  $("cancelImport").disabled = false;
  setImportControlsDisabled(true);
  setImportPhase("validating", "Validating");
  return { run, signal: importController.signal };
}

function scheduleIndexingPhase(run, text) {
  clearTimeout(importPhaseTimer);
  importPhaseTimer = setTimeout(() => {
    if (run === importRun && importController) {
      setImportPhase("indexing", text);
    }
  }, 1400);
}

function finishImport(run) {
  if (run !== importRun) return;
  clearTimeout(importPhaseTimer);
  importController = null;
  $("importPanel").removeAttribute("aria-busy");
  $("importProgress").hidden = true;
  setImportControlsDisabled(false);
}

function handleImportError(err, run) {
  finishImport(run);
  const stillThere = currentSource.source_id &&
    !isExpiredSource(currentSource);
  const tail = stillThere
    ? " You are still asking " + currentSource.label + "."
    : " Your previous workspace session has expired, so import " +
      "again or switch to the sample. Your question is kept below.";
  if (err && err.name === "AbortError") {
    showImportError("Import cancelled." + tail);
    return;
  }
  showImportError("Import failed. " + (err.message || "Try again.") + tail);
}

/* Recent imports: label, type, URL, and time only. Never file
   contents, and never the session id. Older entries are cleaned down
   to those fields when read, so nothing extra stays in storage. */
function loadRecents() {
  try {
    const items = JSON.parse(localStorage.getItem(RECENTS_KEY) || "[]");
    if (!Array.isArray(items)) return [];
    const cleaned = items
      .filter((item) => item && typeof item.label === "string" &&
        typeof item.time === "string")
      .map((item) => ({
        label: item.label.slice(0, 200),
        type: typeof item.type === "string" ? item.type.slice(0, 40) : "",
        url: typeof item.url === "string" ? item.url.slice(0, 500) : null,
        time: item.time.slice(0, 40),
      }))
      .slice(0, 6);
    if (JSON.stringify(cleaned) !== JSON.stringify(items)) {
      try {
        localStorage.setItem(RECENTS_KEY, JSON.stringify(cleaned));
      } catch (err) {}
    }
    return cleaned;
  } catch (err) {
    return [];
  }
}

function saveRecent(source) {
  const entry = {
    label: String(source.label || "").slice(0, 200),
    type: String(source.type || "").toLowerCase(),
    url: source.url || null,
    time: new Date().toISOString(),
  };
  /* A GitHub repo or the sample is the same recent each time. A zip
     is a new import session each time, even with the same file name,
     so same-named zips stay as separate entries told apart by time. */
  const kept = loadRecents().filter((item) => {
    if (entry.type.includes("zip")) return true;
    return !(item.type === entry.type &&
      (item.url || null) === entry.url &&
      (entry.url || item.label === entry.label));
  });
  const items = [entry].concat(kept).slice(0, 6);
  try {
    localStorage.setItem(RECENTS_KEY, JSON.stringify(items));
  } catch (err) {
    /* recents are a nicety, never block an import on them */
  }
  return entry;
}

function renderRecents() {
  const items = loadRecents();
  const wrap = $("recentImports");
  const list = $("recentList");
  wrap.hidden = !items.length;
  list.replaceChildren();
  items.forEach((item) => {
    const when = new Date(item.time);
    const whenText = Number.isNaN(when.getTime()) ? "" :
      when.toLocaleString([], {
        day: "numeric", month: "short", hour: "numeric", minute: "2-digit",
      });
    const isSample = item.type.includes("sample") ||
      (!item.type && !item.url && item.label === "Sample shop");
    const button = el("button", "recent-item");
    button.type = "button";
    /* Current means this exact import session, matched by the time
       recorded in memory when it was saved. A label match alone is
       not enough, since another zip can share the name. */
    if (currentSource.recent_time &&
        item.time === currentSource.recent_time &&
        item.label === currentSource.label &&
        (item.url || null) === (currentSource.url || null)) {
      button.classList.add("current");
    }
    button.append(
      el("span", "", item.label),
      el("span", "", (item.url || (isSample
        ? "Sample repo" : "Zip, pick the file again")) +
        (whenText ? " · " + whenText : ""))
    );
    button.setAttribute("aria-label", "Import " + item.label + " again");
    button.addEventListener("click", () => {
      if (item.url) {
        $("githubUrl").value = item.url;
        importGithub(item.url);
      } else if (isSample) {
        importSample({ autoAsk: true, saveRecent: true });
      } else {
        capturePendingQuestion();
        showImportError("Zip contents are not stored in this browser, " +
          "so pick " + item.label + " again to re-import it. " +
          "Your question is kept below.",
          $("zipDropzone"));
      }
    });
    list.append(button);
  });
}

function renderChips() {
  const box = $("questionChips");
  const questions = isSampleSource() ? SAMPLE_QUESTIONS : GENERIC_QUESTIONS;
  box.setAttribute("aria-label", isSampleSource()
    ? "Sample questions" : "Suggested questions for " + currentSource.label);
  box.replaceChildren();
  questions.forEach(([label, question]) => {
    const chip = el("button", "chip", label);
    chip.type = "button";
    chip.disabled = !currentSource.source_id;
    chip.addEventListener("click", () => {
      $("question").value = question;
      ask(question);
    });
    box.append(chip);
  });
}

function resetEvaluator() {
  const result = $("evalResult");
  result.replaceChildren();
  const empty = el("div", "empty-state");
  if (isSampleSource()) {
    empty.append(
      el("strong", "", "No run yet."),
      el("span", "", "Run it to see accuracy, citation precision and " +
        "recall, checker pass rate, latency, and the failures."));
  } else {
    empty.append(
      el("strong", "", "Sample only."),
      el("span", "", "The 30 golden questions are about the sample shop, " +
        "not " + currentSource.label + ". Switch to the sample to run this."));
  }
  result.append(empty);
}

function updateEvaluatorNote() {
  const note = $("evalSourceNote");
  if (isSampleSource()) {
    note.hidden = true;
    return;
  }
  note.hidden = false;
  $("evalSourceNoteText").textContent =
    "Evaluator is sample only. Its golden questions were written for the " +
    "sample shop, so it will refuse " + currentSource.label +
    ". Switch to the sample to run it. Ask and PR reviewer still work here.";
}

function resetThreadForSource() {
  lastAnswer = null;
  const thread = $("thread");
  thread.replaceChildren();
  const empty = el("div", "empty-state");
  if (isSampleSource()) {
    empty.append(
      el("strong", "", "Sample shop is loaded."),
      el("span", "", "Ask your own question, or tap a sample question above."));
  } else {
    empty.append(
      el("strong", "", currentSource.label + " is loaded."),
      el("span", "", "Ask what it does, where it starts, or how a part " +
        "works. Answers cite files from this repo only."));
  }
  thread.append(empty);
  $("codeTitle").textContent = "Code viewer";
  $("codeMeta").textContent = "Click a file or citation";
  $("codeViewer").replaceChildren(
    el("p", "empty", "The exact lines behind an answer will open here, highlighted."));
}

function normalizeSource(data, fallback) {
  const source = (data && data.source) || {};
  const type = String(source.type || fallback.type || "").toLowerCase();
  let label = source.label || fallback.label;
  if (type.includes("sample") && (!label || label === "sample_repo")) {
    label = "Sample shop";
  }
  const importedAt = new Date().toISOString();
  importSessionCounter += 1;
  /* Zip and other one-off imports get a history scope unique to this
     import session, built from the label and import time. It holds no
     file contents and no session id, so it is safe to keep in this
     browser. The session id itself stays in memory only. */
  let history = null;
  if (type.includes("zip") ||
      (!type.includes("sample") && !type.includes("github") &&
       !type.includes("local"))) {
    history = type + ":" + label + ":" + importedAt + ":" +
      importSessionCounter;
  }
  return {
    source_id: (data && data.source_id) || source.source_id || null,
    type,
    label,
    url: source.url || fallback.url || null,
    ref: source.ref || fallback.ref || null,
    imported_at: importedAt,
    history_scope: history,
    recent_time: null,
  };
}

function applySource(next, stats, options) {
  const opts = options || {};
  /* Identity is type plus session id. A fresh session for the same
     repo is still a new workspace, so the thread resets. */
  const identityChanged =
    sourceIdentity(next) !== sourceIdentity(currentSource);
  currentSource = next;
  workspaceGeneration += 1;
  if (identityChanged) {
    expiredIdentity = null;
    hideWorkspaceExpired();
  }
  $("sourceTitle").textContent = next.label;
  $("statFilesLabel").textContent = next.label;
  $("questionLabel").textContent = "Question about " + next.label;
  $("question").placeholder = isSampleSource()
    ? "Ask about the sample shop, for example: where is stock reserved?"
    : "Ask about " + next.label + ", for example: where is the entry point?";
  if (identityChanged || opts.resetThread) {
    $("question").value = "";
    resetThreadForSource();
    resetEvaluator();
  }
  /* A question kept across an expiry or a shared link goes back in
     the box. It is not asked again on its own. */
  const preserved = typeof opts.preserveQuestion === "string"
    ? opts.preserveQuestion : pendingQuestion;
  if (preserved && !opts.autoAsk) {
    $("question").value = preserved.slice(0, 2000);
  }
  $("askBtn").disabled = !next.source_id;
  $("evalBtn").disabled = !next.source_id;
  renderChips();
  updateEvaluatorNote();
  renderHistory();
  const banner = $("sourceBanner");
  banner.hidden = false;
  $("sourceBannerTitle").textContent = next.label + " loaded";
  const detail = [humanSourceType(next), "own session for this visit"];
  if (next.ref) detail.push("ref " + next.ref);
  if (next.url) detail.push(next.url);
  if (stats) {
    if (typeof stats.files_scanned === "number") {
      detail.push(stats.files_scanned + " files scanned");
    }
    if (typeof stats.chunks === "number") {
      detail.push(stats.chunks + " chunks indexed");
    }
    const skipped = typeof stats.skipped_total === "number"
      ? stats.skipped_total
      : (stats.skipped && typeof stats.skipped.total === "number"
        ? stats.skipped.total : stats.skipped);
    if (typeof skipped === "number") {
      detail.push(skipped + " skipped");
    }
    if (typeof stats.elapsed_ms === "number") {
      detail.push(Math.round(stats.elapsed_ms) + " ms");
    }
  }
  $("sourceBannerDetail").textContent = detail.join(" · ");
  $("backToSample").hidden = isSampleSource();
  if (opts.saveRecent) {
    next.recent_time = saveRecent(next).time;
  }
  renderRecents();
  setRepoStatus("warming", "Loading files");
  return workspaceGeneration;
}

async function completeImport(data, fallback, options) {
  const opts = options || {};
  const generation = applySource(
    normalizeSource(data, fallback), data, opts);
  await loadWorkspace(generation);
  if (generation !== workspaceGeneration) return;
  if (opts.sharedQuestion) {
    /* A question from a shared link is prefilled only. The visitor
       reads it and presses Ask. It never runs by itself. */
    const thread = $("thread");
    thread.replaceChildren();
    const empty = el("div", "empty-state");
    empty.append(
      el("strong", "", "Shared question loaded."),
      el("span", "", "It is in the box below and has not been run. " +
        "Press Ask to run it against the sample shop, or edit it first."));
    thread.append(empty);
    if (opts.preserveQuestion) {
      $("question").value = opts.preserveQuestion;
    }
    pendingQuestion = "";
    return;
  }
  if (opts.stayOnTab) {
    if (opts.preserveQuestion || pendingQuestion) {
      $("question").value =
        (opts.preserveQuestion || pendingQuestion).slice(0, 2000);
      pendingQuestion = "";
    }
    if (opts.focusNode) opts.focusNode.focus();
    return;
  }
  selectTab("ask");
  if (opts.autoAsk) {
    /* Only the built-in sample question auto-runs, and only when the
       visitor asked for the sample or just opened the page with no
       shared question. */
    const question = opts.question || DEFAULT_QUESTION;
    pendingQuestion = "";
    $("question").value = question;
    ask(question);
  } else {
    if (opts.preserveQuestion || pendingQuestion) {
      $("question").value =
        (opts.preserveQuestion || pendingQuestion).slice(0, 2000);
      pendingQuestion = "";
    }
    if (opts.focusQuestion !== false) {
      $("question").focus();
    }
  }
}

async function importGithub(rawUrl) {
  const started = beginImport();
  if (!started) return false;
  try {
    const target = validateGithubUrl(rawUrl);
    $("githubUrl").value = target.url;
    setImportPhase("fetching", "Fetching " + target.label + " from GitHub");
    scheduleIndexingPhase(started.run,
      "Indexing " + target.label + ". Large repos take a bit longer");
    const data = await postJson("/api/import/github",
      { url: target.url }, { signal: started.signal });
    finishImport(started.run);
    await completeImport(data,
      { type: "github", label: target.label, url: target.url },
      { saveRecent: true });
    return true;
  } catch (err) {
    if (err && err.isValidation) {
      finishImport(started.run);
      $("githubUrl").setAttribute("aria-invalid", "true");
      showImportError(err.message, $("githubUrl"));
    } else {
      handleImportError(err, started.run);
    }
    return false;
  }
}

async function importZip(file) {
  const started = beginImport();
  if (!started) return false;
  try {
    validateZipFile(file);
    setImportPhase("fetching",
      "Uploading " + file.name + " (" +
      (file.size / (1024 * 1024)).toFixed(1) + " MB)");
    scheduleIndexingPhase(started.run, "Indexing files from " + file.name);
    const form = new FormData();
    form.append("file", file);
    const data = await requestJson("/api/import/zip", {
      method: "POST",
      headers: apiHeaders(false),
      body: form,
      signal: started.signal,
    });
    finishImport(started.run);
    await completeImport(data,
      { type: "zip", label: file.name, url: null },
      { saveRecent: true });
    return true;
  } catch (err) {
    if (err && err.isValidation) {
      finishImport(started.run);
      showImportError(err.message, $("zipDropzone"));
    } else {
      handleImportError(err, started.run);
    }
    return false;
  }
}

async function importSample(options) {
  const opts = options || {};
  const started = beginImport();
  if (!started) return false;
  try {
    setImportPhase("fetching", "Loading the sample shop");
    scheduleIndexingPhase(started.run, "Indexing the sample shop");
    /* Every sample load creates a fresh session for this visit. There
       is no shared sample workspace to fall back to, and no session
       id is ever invented on the client. */
    const data = await postJson("/api/import/sample", {},
      { signal: started.signal });
    finishImport(started.run);
    await completeImport(data,
      { type: "sample", label: "Sample shop", url: null },
      {
        saveRecent: Boolean(opts.saveRecent),
        autoAsk: Boolean(opts.autoAsk),
        question: opts.question,
        stayOnTab: Boolean(opts.stayOnTab),
        focusNode: opts.focusNode,
        focusQuestion: opts.focusQuestion,
        preserveQuestion: opts.preserveQuestion,
        sharedQuestion: Boolean(opts.sharedQuestion),
        resetThread: true,
      });
    return true;
  } catch (err) {
    handleImportError(err, started.run);
    return false;
  }
}

$("githubForm").addEventListener("submit", (event) => {
  event.preventDefault();
  importGithub($("githubUrl").value);
});

$("zipDropzone").addEventListener("click", () => $("zipFile").click());
$("zipFile").addEventListener("change", () => {
  const file = $("zipFile").files[0];
  $("zipFile").value = "";
  if (file) importZip(file);
});
["dragenter", "dragover"].forEach((name) => {
  $("zipDropzone").addEventListener(name, (event) => {
    event.preventDefault();
    if (!$("zipDropzone").disabled) $("zipDropzone").classList.add("dragover");
  });
});
$("zipDropzone").addEventListener("dragleave", () => {
  $("zipDropzone").classList.remove("dragover");
});
$("zipDropzone").addEventListener("drop", (event) => {
  event.preventDefault();
  $("zipDropzone").classList.remove("dragover");
  if ($("zipDropzone").disabled) return;
  const file = event.dataTransfer && event.dataTransfer.files[0];
  if (file) importZip(file);
  else showImportError("No file came with that drop. Drop a .zip, or click to browse.",
    $("zipDropzone"));
});
/* Stop the browser opening a zip dropped outside the dropzone. */
["dragover", "drop"].forEach((name) => {
  document.addEventListener(name, (event) => {
    if (event.dataTransfer &&
        Array.from(event.dataTransfer.types || []).includes("Files")) {
      event.preventDefault();
    }
  });
});

$("sampleImportBtn").addEventListener("click", () =>
  importSample({ autoAsk: true, saveRecent: true }));
$("backToSample").addEventListener("click", () =>
  importSample({ autoAsk: true, saveRecent: true }));
$("evalBackToSample").addEventListener("click", () =>
  importSample({
    saveRecent: true, stayOnTab: true, focusNode: $("evalBtn"),
  }));
$("cancelImport").addEventListener("click", () => {
  if (!importController) return;
  $("cancelImport").disabled = true;
  setImportPhase("fetching", "Cancelling import");
  importController.abort();
});
$("resetImport").addEventListener("click", () => {
  if (importController) return;
  $("githubUrl").value = "";
  $("zipFile").value = "";
  clearImportError();
  $("githubUrl").focus();
});
$("clearRecents").addEventListener("click", () => {
  try { localStorage.removeItem(RECENTS_KEY); } catch (err) {}
  renderRecents();
});

/* Tabs */
document.querySelectorAll(".tab").forEach((tab) => {
  tab.addEventListener("click", () => selectTab(tab.dataset.tab));
});

function selectTab(name) {
  document.querySelectorAll(".tab").forEach((tab) => {
    const active = tab.dataset.tab === name;
    tab.classList.toggle("active", active);
    tab.setAttribute("aria-selected", active ? "true" : "false");
  });
  $("panel-ask").hidden = name !== "ask";
  $("panel-evaluator").hidden = name !== "evaluator";
  $("panel-review").hidden = name !== "review";
}

/* File tree and code viewer */
async function loadWorkspace(generation) {
  const gen = generation === undefined ? workspaceGeneration : generation;
  const source = currentSource;
  const tree = $("fileTree");
  if (!source.source_id || isExpiredSource(source)) {
    showWorkspaceExpired("", source);
    tree.replaceChildren(el("p", "empty",
      "This workspace session has expired. Import the repo again, " +
      "or switch to the sample, using the prompt above."));
    return;
  }
  try {
    const data = await getJson("/api/workspace", { source });
    if (gen !== workspaceGeneration) return;
    const files = Array.isArray(data.files) ? data.files : [];
    tree.replaceChildren();
    if (!files.length) {
      tree.append(el("p", "empty",
        "No files were indexed from " + source.label +
        ". Try another repo, or go back to the sample."));
      $("statFiles").textContent = "0 files";
      setRepoStatus("error", "Nothing indexed");
      return;
    }
    files.forEach((file) => {
      const button = el("button", "file-item");
      button.type = "button";
      button.append(
        el("span", "file-name", file.file),
        el("span", "file-meta", file.chunks + " chunks")
      );
      if (file.symbols && file.symbols.length) {
        button.title = file.symbols.join(", ");
      }
      button.addEventListener("click", () => openFile(file.file));
      tree.append(button);
    });
    const chunks = typeof data.chunks === "number" ? data.chunks :
      files.reduce((sum, file) => sum + (file.chunks || 0), 0);
    $("statFiles").textContent = files.length + " files";
    $("statFilesLabel").textContent = source.label;
    setRepoStatus("ready", files.length + " files, " + chunks + " chunks indexed");
  } catch (err) {
    if (gen !== workspaceGeneration) return;
    if (isWorkspaceExpired(err, source)) {
      showWorkspaceExpired("", source);
      tree.replaceChildren(el("p", "empty",
        "This workspace session has expired. Import the repo again, " +
        "or switch to the sample, using the prompt above."));
      return;
    }
    tree.replaceChildren(el("p", "empty", "Could not load files. " + err.message));
    setRepoStatus("error", "Could not load files");
  }
}

async function openFile(path, highlight) {
  const source = currentSource;
  const gen = workspaceGeneration;
  const viewer = $("codeViewer");
  $("codeTitle").textContent = path;
  $("codeMeta").textContent = highlight
    ? "Lines " + highlight[0] + " to " + highlight[1] + " cited"
    : "Full file";
  if (!source.source_id || isExpiredSource(source)) {
    showWorkspaceExpired("", source);
    viewer.replaceChildren(expiredCard(pendingQuestion, source));
    return;
  }
  viewer.replaceChildren(el("p", "empty", "Loading code"));
  try {
    const data = await getJson(
      "/api/file?path=" + encodeURIComponent(path), { source });
    if (gen !== workspaceGeneration) return;
    const lines = Array.isArray(data.lines) ? data.lines : [];
    const total = lines.length;
    /* Cap what is rendered so a huge file cannot freeze the page.
       When a citation sits past the cap, render a window that
       includes the cited lines instead of the start of the file. */
    let startIndex = 0;
    if (highlight && highlight[1] > MAX_RENDERED_LINES) {
      startIndex = Math.max(0, Math.min(
        highlight[0] - 101,
        Math.max(0, total - MAX_RENDERED_LINES)));
    }
    const endIndex = Math.min(total, startIndex + MAX_RENDERED_LINES);
    const rendered = endIndex - startIndex;
    viewer.replaceChildren();
    if (total > rendered) {
      viewer.append(el("p", "code-truncation",
        "Showing lines " + (startIndex + 1).toLocaleString() + " to " +
        endIndex.toLocaleString() + " of " + total.toLocaleString() +
        ". Rendering is capped at " +
        MAX_RENDERED_LINES.toLocaleString() +
        " lines so the page stays responsive. The rest of the file " +
        "is not rendered here."));
    }
    const pre = el("div", "code-lines");
    for (let index = startIndex; index < endIndex; index += 1) {
      const number = index + 1;
      const row = el("div", "code-line");
      if (highlight && number >= highlight[0] && number <= highlight[1]) {
        row.classList.add("highlight");
        if (number === highlight[0]) row.id = "cite-anchor";
      }
      row.append(
        el("span", "line-no", String(number)),
        el("span", "line-text", String(lines[index] || " "))
      );
      pre.append(row);
    }
    viewer.append(pre);
    if (total > rendered && endIndex < total) {
      viewer.append(el("p", "code-truncation bottom",
        "Lines after " + endIndex.toLocaleString() +
        " are not rendered here."));
    }
    if (total) {
      $("codeMeta").textContent = (highlight
        ? "Lines " + highlight[0] + " to " + highlight[1] + " cited"
        : "Full file") + " · " + total.toLocaleString() + " lines";
    }
    const anchor = document.getElementById("cite-anchor");
    if (anchor && anchor.scrollIntoView) {
      anchor.scrollIntoView({ block: "center" });
    }
    document.querySelectorAll(".file-item").forEach((item) => {
      const name = item.querySelector(".file-name");
      item.classList.toggle(
        "active", Boolean(name) && name.textContent === path);
    });
  } catch (err) {
    if (gen !== workspaceGeneration) return;
    if (isWorkspaceExpired(err, source)) {
      showWorkspaceExpired("", source);
      viewer.replaceChildren(expiredCard(pendingQuestion, source));
      return;
    }
    viewer.replaceChildren(
      el("p", "empty", "Could not open that file. " + err.message)
    );
  }
}

function parseCitation(citation) {
  const match = String(citation).match(/^(.+):(\d+)-(\d+)$/);
  if (!match) return null;
  return { file: match[1], start: Number(match[2]), end: Number(match[3]) };
}

/* History, kept per workspace scope so sample questions never leak
   into an imported repo and the other way round. The scope key never
   contains a session id: the sample is one scope, a public GitHub
   repo is scoped by its URL, and each zip import gets its own scope
   from its label and import time. Older flat lists migrate to the
   sample scope, which is where they were asked. Older keys that held
   a session id or a bare label are dropped, since a bare label mixes
   up same-named zips. */
function cleanHistoryItems(items) {
  if (!Array.isArray(items)) return [];
  return items
    .filter((item) => typeof item === "string" && item.trim())
    .map((item) => item.slice(0, 2000))
    .slice(0, 20);
}

function loadHistoryStore() {
  try {
    const parsed = JSON.parse(localStorage.getItem(HISTORY_KEY) || "{}");
    const raw = Array.isArray(parsed) ? { sample: parsed }
      : (parsed && typeof parsed === "object" ? parsed : {});
    const store = {};
    Object.keys(raw).forEach((key) => {
      const items = cleanHistoryItems(raw[key]);
      if (!items.length) return;
      if (key.startsWith("url:")) {
        store["github:" + key.slice(4)] = items;
      } else if (!key.startsWith("id:") && !key.startsWith("label:")) {
        store[key] = items;
      }
      /* id: and label: keys from older versions are dropped. */
    });
    if (JSON.stringify(store) !== JSON.stringify(raw)) {
      try {
        localStorage.setItem(HISTORY_KEY, JSON.stringify(store));
      } catch (err) {}
    }
    return store;
  } catch (err) {
    return {};
  }
}

function loadHistory(source) {
  return cleanHistoryItems(loadHistoryStore()[historyScope(source)]);
}

function renderHistory() {
  const box = $("history");
  const items = loadHistory();
  box.replaceChildren();
  if (!items.length) {
    box.append(el("p", "empty",
      "Questions about " + currentSource.label + " will stay here."));
    return;
  }
  items.slice(0, 12).forEach((question) => {
    const button = el("button", "history-item", question);
    button.type = "button";
    button.addEventListener("click", () => {
      selectTab("ask");
      $("question").value = question;
      ask(question);
    });
    box.append(button);
  });
}

function saveHistory(question, source) {
  const store = loadHistoryStore();
  const scope = historyScope(source);
  store[scope] = [question].concat(
    loadHistory(source).filter((item) => item !== question)
  ).slice(0, 20);
  try {
    localStorage.setItem(HISTORY_KEY, JSON.stringify(store));
  } catch (err) {
    /* history is a nicety, never block an answer on it */
  }
  if (scope === historyScope()) renderHistory();
}

$("clearHistory").addEventListener("click", () => {
  const store = loadHistoryStore();
  delete store[historyScope()];
  try {
    localStorage.setItem(HISTORY_KEY, JSON.stringify(store));
  } catch (err) {}
  renderHistory();
});

/* Ask thread */
function traceStrip(trace) {
  const strip = el("ol", "trace");
  (trace || []).forEach((entry) => {
    const item = el("li", "trace-step");
    item.append(
      el("span", "trace-actor", entry.actor),
      el("span", "trace-action", entry.action),
      el("span", "trace-detail", entry.detail || "")
    );
    strip.append(item);
  });
  return strip;
}

function answerCard(question, data, source) {
  const answerSource = source || currentSource;
  const wrap = el("div", "turn");
  wrap.append(el("div", "question-bubble", question));
  const card = el("article", "answer-card");

  const top = el("div", "answer-top");
  top.append(el(
    "span",
    data.verified ? "verified-badge" : "unverified-badge",
    data.verified ? "Citations verified" : "Citations not fully verified"
  ));
  const meta = [];
  if (typeof data.attempts === "number") {
    meta.push(data.attempts + (data.attempts === 1 ? " attempt" : " attempts"));
  }
  if (typeof data.elapsed_ms === "number") {
    meta.push(Math.round(data.elapsed_ms) + " ms");
  }
  if (data.cached) meta.push("cached");
  if (meta.length) top.append(el("span", "meta", meta.join(" · ")));
  card.append(top);

  if (data.trace && data.trace.length) card.append(traceStrip(data.trace));

  const body = el("div", "answer-text");
  const cleaned = cleanAnswerText(data.text) || "No answer returned.";
  cleaned.split(/\n{2,}/).forEach((paragraph) => {
    paragraph.split("\n").forEach((line) => {
      if (line.trim()) body.append(el("p", "", line.replace(/^-\s*/, "")));
    });
  });
  card.append(body);

  const citations = Array.isArray(data.citations) ? data.citations : [];
  const checks = Array.isArray(data.checks) ? data.checks : [];
  if (citations.length) {
    const section = el("div", "citations");
    section.append(el("h3", "", "Proof. Click a citation to see the lines."));
    const list = el("div", "citation-list");
    citations.forEach((citation) => {
      const check = checks.find((c) => c.citation === citation);
      const button = el("button", "citation-chip");
      button.type = "button";
      button.append(
        el("span", check && check.ok ? "check-ok" : "check-bad",
           check && check.ok ? "✓" : "⚠"),
        el("span", "", citation)
      );
      if (check && check.reason) button.title = check.reason;
      button.addEventListener("click", () => {
        /* Citations belong to the session that produced the answer.
           Never open them against a different workspace. */
        if (sourceIdentity(answerSource) !==
            sourceIdentity(currentSource)) {
          showWorkspaceExpired(question, currentSource);
          return;
        }
        const parsed = parseCitation(citation);
        if (parsed) openFile(parsed.file, [parsed.start, parsed.end]);
      });
      list.append(button);
    });
    section.append(list);
    card.append(section);
  } else {
    card.append(el("p", "provider",
      "No citation came back, so the Checker marked this unsupported."));
  }

  const provider = String(data.provider || "");
  card.append(el("p", "provider", provider.startsWith("mock")
    ? "Provider: labelled extractive fallback. Citations are still checked."
    : "Provider: " + (provider || "unknown")));

  const actions = el("div", "answer-actions");
  const copyBtn = el("button", "ghost", "Copy answer");
  copyBtn.type = "button";
  copyBtn.addEventListener("click", async () => {
    const text = answerMarkdown(question, data, answerSource);
    try {
      await navigator.clipboard.writeText(text);
      copyBtn.textContent = "Copied";
    } catch (err) {
      copyBtn.textContent = "Copy failed";
    }
    setTimeout(() => { copyBtn.textContent = "Copy answer"; }, 1600);
  });
  const downloadBtn = el("button", "ghost", "Download .md");
  downloadBtn.type = "button";
  downloadBtn.addEventListener("click", () => {
    const blob = new Blob([answerMarkdown(question, data, answerSource)],
                          { type: "text/markdown" });
    const link = document.createElement("a");
    link.href = URL.createObjectURL(blob);
    link.download = "codebase-ai-answer.md";
    link.click();
    URL.revokeObjectURL(link.href);
  });
  const shareBtn = el("button", "ghost", "Share question link");
  shareBtn.type = "button";
  shareBtn.addEventListener("click", async () => {
    /* Share links carry the question only, capped. They never carry
       a session id, so opening one starts a fresh sample session
       and the question waits for a click. */
    const shared = capShareQuestion(question);
    const url = location.origin + location.pathname +
      "?q=" + encodeURIComponent(shared);
    try {
      await navigator.clipboard.writeText(url);
      shareBtn.textContent = shared.length < question.trim().length
        ? "Link copied, question shortened" : "Link copied";
    } catch (err) {
      shareBtn.textContent = "Copy failed";
    }
    setTimeout(() => { shareBtn.textContent = "Share question link"; }, 1600);
  });
  actions.append(copyBtn, downloadBtn, shareBtn);
  card.append(actions);

  wrap.append(card);
  return wrap;
}

function answerMarkdown(question, data, source) {
  const s = source || currentSource;
  const lines = [
    "# Codebase AI answer",
    "",
    "Question: " + question,
    "Source: " + s.label + (s.url ? " (" + s.url + ")" : ""),
    "",
    cleanAnswerText(data.text),
    "",
    "Citations: " + (data.citations || []).join(", "),
    "Verified: " + (data.verified ? "yes" : "no"),
    "Provider: " + (data.provider || "unknown"),
    "",
    "Live demo: " + location.origin,
  ];
  return lines.join("\n");
}

async function ask(question) {
  const source = currentSource;
  const gen = workspaceGeneration;
  const thread = $("thread");
  const button = $("askBtn");
  const empty = thread.querySelector(".empty-state");
  if (empty) empty.remove();
  const loading = el("div", "turn");
  loading.append(el("div", "question-bubble", question));
  if (!source.source_id || isExpiredSource(source)) {
    /* No live session for this visit. Do not call the server without
       one, since that could land on another visitor workspace. Keep
       the question and show the reimport prompt. */
    capturePendingQuestion(question);
    showWorkspaceExpired(question, source);
    loading.append(expiredCard(question, source));
    thread.append(loading);
    loading.scrollIntoView({ block: "end" });
    return;
  }
  const box = el("div", "loading");
  box.append(el("span", "spinner"),
             el("span", "", "Planner is picking tools, then search, answer, checker"));
  loading.append(box);
  thread.append(loading);
  loading.scrollIntoView({ block: "end" });
  button.disabled = true;
  button.textContent = "Asking";
  try {
    const data = await postJson("/api/ask", { question }, { source });
    saveHistory(question, source);
    if (gen !== workspaceGeneration) return;
    lastAnswer = data;
    loading.replaceWith(answerCard(question, data, source));
    const first = (data.citations || [])[0];
    const parsed = first ? parseCitation(first) : null;
    if (parsed) openFile(parsed.file, [parsed.start, parsed.end]);
  } catch (err) {
    if (gen !== workspaceGeneration) return;
    const error = el("div", "turn");
    error.append(el("div", "question-bubble", question));
    if (isWorkspaceExpired(err, source)) {
      capturePendingQuestion(question);
      showWorkspaceExpired(question, source);
      error.append(expiredCard(question, source));
    } else {
      const card = el("div", "error-card");
      card.append(
        el("strong", "", "Could not answer that"),
        el("span", "", err.message + " Try a suggested question, or check " +
          source.label + " imported correctly.")
      );
      error.append(card);
    }
    loading.replaceWith(error);
  } finally {
    button.disabled = !currentSource.source_id;
    button.textContent = "Ask";
  }
}

$("askForm").addEventListener("submit", (event) => {
  event.preventDefault();
  const question = $("question").value.trim();
  if (!question) {
    $("question").focus();
    $("question").placeholder = "Type a question first, or tap a sample above";
    return;
  }
  ask(question);
});

$("question").addEventListener("keydown", (event) => {
  if (event.key === "Enter" && !event.shiftKey) {
    event.preventDefault();
    $("askForm").requestSubmit();
  }
});

/* Evaluator */
function metricCard(label, value, detail) {
  const card = el("div", "metric-card");
  card.append(
    el("span", "metric-label", label),
    el("strong", "metric-value", value),
    el("span", "metric-detail", detail)
  );
  const pct = parseFloat(value);
  if (!Number.isNaN(pct) && value.includes("%")) {
    const bar = el("div", "bar");
    const fill = el("div", "bar-fill");
    fill.style.width = Math.max(0, Math.min(100, pct)) + "%";
    bar.append(fill);
    card.append(bar);
  }
  return card;
}

function pct(value) {
  return Math.round((value || 0) * 100) + "%";
}

async function runEvaluator() {
  const source = currentSource;
  const gen = workspaceGeneration;
  const result = $("evalResult");
  const button = $("evalBtn");
  if (!source.source_id || isExpiredSource(source)) {
    capturePendingQuestion();
    showWorkspaceExpired(pendingQuestion, source);
    result.replaceChildren(expiredCard(pendingQuestion, source));
    return;
  }
  button.disabled = true;
  button.textContent = "Running 30 questions";
  result.replaceChildren();
  const box = el("div", "loading");
  box.append(el("span", "spinner"),
             el("span", "", "Running the golden set through the harness"));
  result.append(box);
  try {
    const data = await postJson("/api/evaluate", {}, { source });
    if (gen !== workspaceGeneration) return;
    result.replaceChildren();
    const grid = el("div", "metric-grid");
    grid.append(
      metricCard("Answer accuracy", pct(data.answer_accuracy),
                 data.passed + " of " + data.dataset_size + " passed"),
      metricCard("Citation precision", pct(data.citation_precision),
                 "verified citations out of all citations"),
      metricCard("Citation recall", pct(data.citation_recall),
                 "expected file was the top citation"),
      metricCard("Checker pass rate", pct(data.checker_pass_rate),
                 "answers with every citation verified"),
      metricCard("Latency p50", Math.round(data.latency_ms.p50) + " ms",
                 "avg " + Math.round(data.latency_ms.avg) +
                 " ms, p95 " + Math.round(data.latency_ms.p95) + " ms"),
      metricCard("Provider", data.fallback ? "Fallback" : "Model",
                 Object.keys(data.providers || {}).join(", "))
    );
    result.append(grid);
    result.append(el("p", "eval-note", data.note +
      (data.cached ? " Cached run for this index." : "")));

    const failures = data.failures || [];
    const failHead = el("h3", "eval-head",
      failures.length
        ? "Failures, " + failures.length + " of " + data.dataset_size
        : "No failures in this run");
    result.append(failHead);
    if (failures.length) {
      const list = el("div", "case-list");
      failures.forEach((item) => {
        const row = el("div", "case-row fail");
        row.append(
          el("strong", "", item.question),
          el("span", "", "Expected " + item.expected_file +
             ", cited " + (item.cited_files.join(", ") || "nothing")),
          el("span", "case-reason", item.failure)
        );
        list.append(row);
      });
      result.append(list);
      result.append(el("p", "eval-note",
        "These are mostly paraphrase questions. TF-IDF matches words, " +
        "not meaning, so ranking misses are expected. Embeddings are " +
        "the next step, and this set is how I would prove they help."));
    }

    const details = document.createElement("details");
    details.className = "all-cases";
    const summary = el("summary", "", "All 30 cases");
    details.append(summary);
    const list = el("div", "case-list");
    (data.cases || []).forEach((item) => {
      const row = el("div", "case-row" + (item.passed ? " pass" : " fail"));
      row.append(
        el("strong", "", (item.passed ? "Pass. " : "Fail. ") + item.question),
        el("span", "", item.citations.join(", ") + " · " +
           Math.round(item.latency_ms) + " ms")
      );
      list.append(row);
    });
    details.append(list);
    result.append(details);
  } catch (err) {
    if (gen !== workspaceGeneration) return;
    result.replaceChildren();
    if (isWorkspaceExpired(err, source, "evaluate")) {
      capturePendingQuestion();
      showWorkspaceExpired(pendingQuestion, source);
      result.append(expiredCard(pendingQuestion, source));
      return;
    }
    const sampleOnly = err.code === "evaluator_sample_only" ||
      !isSampleSource(source);
    const card = el("div", "error-card");
    card.append(el("strong", "", sampleOnly
                  ? "Evaluator is sample only"
                  : "Evaluator could not run"),
                el("span", "", err.message));
    result.append(card);
    if (sampleOnly) {
      const actions = el("div", "actions");
      const switchBtn = el("button", "ghost", "Switch to sample and run it there");
      switchBtn.type = "button";
      switchBtn.addEventListener("click", () =>
        importSample({ saveRecent: true, stayOnTab: true,
                       focusNode: $("evalBtn") }));
      actions.append(switchBtn);
      result.append(actions);
    }
  } finally {
    button.disabled = !currentSource.source_id;
    button.textContent = "Run evaluator";
  }
}

$("evalBtn").addEventListener("click", runEvaluator);

/* Reviewer */
const RULE_TITLES = {
  "hardcoded-secret": "Possible hardcoded secret",
  "eval-exec": "Unsafe eval / exec",
  "sql-concat": "SQL built by string formatting",
  "bare-except": "Bare except clause",
  "debug-print": "Debug output left in",
  "todo": "Unresolved TODO / FIXME",
  "long-line": "Very long line",
  "missing-tests": "No test file in this diff",
};

$("reviewBtn").addEventListener("click", async () => {
  const result = $("reviewResult");
  const button = $("reviewBtn");
  const diff = $("diff").value.trim();
  result.hidden = false;
  if (!diff) {
    result.replaceChildren(el("div", "error-card",
      "Paste a diff first. The reviewer needs a unified diff to check."));
    return;
  }
  button.disabled = true;
  button.textContent = "Reviewing";
  result.replaceChildren();
  const box = el("div", "loading");
  box.append(el("span", "spinner"),
             el("span", "", "Running review rules over the diff"));
  result.append(box);
  try {
    /* The reviewer is independent of the workspace. No session
       header and no session id in the body. */
    const data = await postJson("/api/review", { diff });
    result.replaceChildren();
    if (data.trace) result.append(traceStrip(data.trace));
    const findings = data.findings || [];
    const summary = el("div", "review-summary");
    summary.append(
      el("strong", "", findings.length
        ? findings.length + (findings.length === 1 ? " finding" : " findings")
        : "No findings. Clean diff."),
      el("span", "", data.summary || "")
    );
    result.append(summary);
    const list = el("div", "findings");
    findings.forEach((finding) => {
      const severity = ["high", "medium", "low"].includes(finding.severity)
        ? finding.severity : "low";
      const card = el("article", "finding");
      const content = el("div");
      content.append(
        el("h3", "", RULE_TITLES[finding.rule] || finding.rule),
        el("p", "", finding.message || "")
      );
      if (finding.file) {
        content.append(el("p", "location",
          finding.file + (finding.line ? ":" + finding.line : "")));
      }
      card.append(el("span", "severity " + severity, severity), content);
      list.append(card);
    });
    result.append(list);
  } catch (err) {
    result.replaceChildren();
    const card = el("div", "error-card");
    card.append(el("strong", "", "Could not review that diff"),
                el("span", "", err.message));
    result.append(card);
  } finally {
    button.disabled = false;
    button.textContent = "Review sample diff";
  }
});

/* Settings, local indexing */
$("indexBtn").addEventListener("click", async () => {
  const status = $("indexStatus");
  status.textContent = "Indexing";
  try {
    const path = $("path").value.trim();
    const data = await postJson("/api/index", { path });
    status.textContent = "Indexed " + data.path + ": " +
      data.files_scanned + " files, " + data.chunks + " chunks.";
    const isSample = path === "sample_repo";
    capturePendingQuestion();
    const generation = applySource(normalizeSource(data, {
      type: isSample ? "sample" : "local",
      label: isSample ? "Sample shop" : path,
      url: null, ref: null,
    }), data, { resetThread: true, preserveQuestion: pendingQuestion });
    pendingQuestion = "";
    await loadWorkspace(generation);
    selectTab("ask");
  } catch (err) {
    status.textContent = "Index failed. " + err.message +
      " Local paths only work on a local install. On the public demo, " +
      "use the GitHub, zip, or sample import at the top.";
  }
});

/* Boot: health, then a fresh sample session for this visit, then
   one prepared answer. The sample loads first so the page opens as
   a working product, not an empty import form. A shared question in
   the link is capped and prefilled only. It never runs on its own,
   and a session id in a link is ignored and removed. If the sample
   import fails, nothing is asked against whatever workspace another
   visitor may have on the server. */
(async function boot() {
  stripSessionFromUrl();
  const shared = sanitizeSharedQuestion(
    new URLSearchParams(location.search).get("q"));
  if (shared) {
    $("question").value = shared;
    const thread = $("thread");
    thread.replaceChildren();
    const empty = el("div", "empty-state");
    empty.append(
      el("strong", "", "Shared question loaded."),
      el("span", "", "Loading your sample workspace. The question " +
        "is in the box below and will not run until you press Ask."));
    thread.append(empty);
  }
  renderHistory();
  renderRecents();
  renderChips();
  let health = {};
  try {
    health = await getJson("/api/health");
  } catch (err) {
    updateProviderNote(null);
    setRepoStatus("error", "Backend unreachable. Refresh to retry.");
    $("thread").replaceChildren();
    const card = el("div", "error-card");
    card.append(el("strong", "", "Backend unreachable"),
                el("span", "", "Refresh the page. First request after idle can be slow." +
                  (shared ? " Your shared question is kept in the box below." : "")));
    $("thread").append(card);
    if (shared) $("question").value = shared;
    return;
  }
  updateProviderNote(health);
  if (health.public_demo === false) {
    $("demoNote").textContent =
      "Local install. Each visit gets its own workspace session. " +
      "Import from GitHub or a zip above, use the sample, or index " +
      "a local path from the settings section below. " +
      providerDisclosure(health);
  } else if (health.public_demo === true) {
    $("demoNote").textContent =
      "Public demo: each visit gets its own workspace session. " +
      "Import a public GitHub repo or a zip up to 4 MB, or use the " +
      "bundled sample shop. " + providerDisclosure(health) +
      " Citations are checked against the index.";
  }
  const loaded = await importSample({
    autoAsk: !shared,
    question: DEFAULT_QUESTION,
    preserveQuestion: shared,
    sharedQuestion: Boolean(shared),
    focusQuestion: false,
  });
  if (!loaded) {
    $("thread").replaceChildren();
    const card = el("div", "error-card");
    const retry = el("button", "ghost", "Load the sample again");
    retry.type = "button";
    retry.addEventListener("click", () => importSample({
      autoAsk: !shared,
      question: DEFAULT_QUESTION,
      preserveQuestion: shared,
      sharedQuestion: Boolean(shared),
      focusQuestion: false,
    }));
    const actions = el("div", "actions");
    actions.append(retry);
    card.append(
      el("strong", "", "Sample workspace did not load"),
      el("span", "", "No question was asked. Load the sample again, " +
        "or import a repo above." +
        (shared ? " Your shared question is kept in the box below." : "")),
      actions);
    $("thread").append(card);
    $("question").value = shared || "";
    setRepoStatus("error", "Sample did not load");
  }
})();
