// Workspace frontend, no build step. All API text goes in through
// textContent and DOM nodes, never innerHTML, so answers, code and
// diffs cannot inject markup into the page.
"use strict";

const $ = (id) => document.getElementById(id);
const HISTORY_KEY = "codebase-ai-history";
let lastAnswer = null;

function el(tag, className, text) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (text !== undefined) node.textContent = text;
  return node;
}

function apiHeaders() {
  const headers = { "Content-Type": "application/json" };
  const keyInput = $("apiKey");
  const apiKey = keyInput ? keyInput.value.trim() : "";
  if (apiKey) headers["X-API-Key"] = apiKey;
  return headers;
}

async function requestJson(url, options) {
  const res = await fetch(url, options || {});
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const detail = typeof data.detail === "string" ? data.detail : "";
    throw new Error(detail || ("Request failed, HTTP " + res.status));
  }
  return data;
}

function postJson(url, body) {
  return requestJson(url, {
    method: "POST",
    headers: apiHeaders(),
    body: JSON.stringify(body || {}),
  });
}

function getJson(url) {
  return requestJson(url, { headers: apiHeaders() });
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
async function loadWorkspace() {
  const tree = $("fileTree");
  try {
    const data = await getJson("/api/workspace");
    tree.replaceChildren();
    if (!data.files.length) {
      tree.append(el("p", "empty", "Nothing indexed yet. Index a repo from settings below."));
      return;
    }
    data.files.forEach((file) => {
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
    $("statFiles").textContent = data.files.length + " files";
    setRepoStatus("ready", data.files.length + " files, " + data.chunks + " chunks indexed");
  } catch (err) {
    tree.replaceChildren(el("p", "empty", "Could not load files. " + err.message));
    setRepoStatus("error", "Backend unreachable");
  }
}

async function openFile(path, highlight) {
  const viewer = $("codeViewer");
  $("codeTitle").textContent = path;
  $("codeMeta").textContent = highlight
    ? "Lines " + highlight[0] + " to " + highlight[1] + " cited"
    : "Full file";
  viewer.replaceChildren(el("p", "empty", "Loading code"));
  try {
    const data = await getJson("/api/file?path=" + encodeURIComponent(path));
    viewer.replaceChildren();
    const pre = el("div", "code-lines");
    data.lines.forEach((line, index) => {
      const number = index + 1;
      const row = el("div", "code-line");
      if (highlight && number >= highlight[0] && number <= highlight[1]) {
        row.classList.add("highlight");
        if (number === highlight[0]) row.id = "cite-anchor";
      }
      row.append(
        el("span", "line-no", String(number)),
        el("span", "line-text", line || " ")
      );
      pre.append(row);
    });
    viewer.append(pre);
    const anchor = $("cite-anchor");
    if (anchor) anchor.scrollIntoView({ block: "center" });
    document.querySelectorAll(".file-item").forEach((item) => {
      item.classList.toggle(
        "active",
        item.querySelector(".file-name").textContent === path
      );
    });
  } catch (err) {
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

/* History */
function loadHistory() {
  try {
    return JSON.parse(localStorage.getItem(HISTORY_KEY) || "[]");
  } catch (err) {
    return [];
  }
}

function renderHistory() {
  const box = $("history");
  const items = loadHistory();
  box.replaceChildren();
  if (!items.length) {
    box.append(el("p", "empty", "Questions you ask will stay here."));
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

function saveHistory(question) {
  const items = [question].concat(
    loadHistory().filter((item) => item !== question)
  ).slice(0, 20);
  try {
    localStorage.setItem(HISTORY_KEY, JSON.stringify(items));
  } catch (err) {
    /* history is a nicety, never block an answer on it */
  }
  renderHistory();
}

$("clearHistory").addEventListener("click", () => {
  try { localStorage.removeItem(HISTORY_KEY); } catch (err) {}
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

function answerCard(question, data) {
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
    ? "Provider: labelled extractive fallback, no model key configured. Citations are still checked."
    : "Provider: " + (provider || "unknown")));

  const actions = el("div", "answer-actions");
  const copyBtn = el("button", "ghost", "Copy answer");
  copyBtn.type = "button";
  copyBtn.addEventListener("click", async () => {
    const text = answerMarkdown(question, data);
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
    const blob = new Blob([answerMarkdown(question, data)],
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
    const url = location.origin + location.pathname +
      "?q=" + encodeURIComponent(question);
    try {
      await navigator.clipboard.writeText(url);
      shareBtn.textContent = "Link copied";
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

function answerMarkdown(question, data) {
  const lines = [
    "# Codebase AI answer",
    "",
    "Question: " + question,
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
  const thread = $("thread");
  const button = $("askBtn");
  const empty = thread.querySelector(".empty-state");
  if (empty) empty.remove();
  const loading = el("div", "turn");
  loading.append(el("div", "question-bubble", question));
  const box = el("div", "loading");
  box.append(el("span", "spinner"),
             el("span", "", "Planner is picking tools, then search, answer, checker"));
  loading.append(box);
  thread.append(loading);
  loading.scrollIntoView({ block: "end" });
  button.disabled = true;
  button.textContent = "Asking";
  try {
    const data = await postJson("/api/ask", { question });
    lastAnswer = data;
    loading.replaceWith(answerCard(question, data));
    saveHistory(question);
    const first = (data.citations || [])[0];
    const parsed = first ? parseCitation(first) : null;
    if (parsed) openFile(parsed.file, [parsed.start, parsed.end]);
  } catch (err) {
    const error = el("div", "turn");
    error.append(el("div", "question-bubble", question));
    const card = el("div", "error-card");
    card.append(
      el("strong", "", "Could not answer that"),
      el("span", "", err.message + " Try a sample question, or check the repo is indexed.")
    );
    error.append(card);
    loading.replaceWith(error);
  } finally {
    button.disabled = false;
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

document.querySelectorAll(".chip[data-question]").forEach((chip) => {
  chip.addEventListener("click", () => {
    $("question").value = chip.dataset.question;
    ask(chip.dataset.question);
  });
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
  const result = $("evalResult");
  const button = $("evalBtn");
  button.disabled = true;
  button.textContent = "Running 30 questions";
  result.replaceChildren();
  const box = el("div", "loading");
  box.append(el("span", "spinner"),
             el("span", "", "Running the golden set through the harness"));
  result.append(box);
  try {
    const data = await postJson("/api/evaluate", {});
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
    result.replaceChildren();
    const card = el("div", "error-card");
    card.append(el("strong", "", "Evaluator could not run"),
                el("span", "", err.message));
    result.append(card);
  } finally {
    button.disabled = false;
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
    const data = await postJson("/api/index", { path: $("path").value.trim() });
    status.textContent = "Indexed " + data.path + ": " +
      data.files_scanned + " files, " + data.chunks + " chunks.";
    await loadWorkspace();
  } catch (err) {
    status.textContent = "Index failed. " + err.message +
      " On the public demo only the sample shop can be indexed.";
  }
});

/* Boot: health, workspace, one prepared answer, shared question link. */
(async function boot() {
  renderHistory();
  let health = {};
  try {
    health = await getJson("/api/health");
  } catch (err) {
    setRepoStatus("error", "Backend unreachable. Refresh to retry.");
    $("thread").replaceChildren();
    const card = el("div", "error-card");
    card.append(el("strong", "", "Backend unreachable"),
                el("span", "", "Refresh the page. First request after idle can be slow."));
    $("thread").append(card);
    return;
  }
  if (!health.public_demo) {
    $("demoNote").textContent =
      "Local install. Index your own repo from the settings section below.";
  }
  try {
    await postJson("/api/index", { path: "sample_repo" });
  } catch (err) {
    /* ask auto-indexes the sample in public demo mode */
  }
  await loadWorkspace();
  const shared = new URLSearchParams(location.search).get("q");
  const first = shared ||
    "How does apply_discount handle the SAVE10 coupon?";
  $("question").value = first;
  ask(first);
})();
