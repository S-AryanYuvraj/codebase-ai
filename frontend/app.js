// Static frontend (no build step). The React version in frontend-react/
// talks to the same /api contract. All API text is inserted with
// textContent / DOM nodes, never innerHTML, so answers and diffs cannot
// inject markup into the page.
"use strict";

const $ = (id) => document.getElementById(id);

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

async function postJson(url, body) {
  const res = await fetch(url, {
    method: "POST",
    headers: apiHeaders(),
    body: JSON.stringify(body),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) {
    const detail = typeof data.detail === "string" ? data.detail : "";
    throw new Error(detail || ("Request failed (HTTP " + res.status + ")"));
  }
  return data;
}

function showLoading(container, message) {
  container.hidden = false;
  container.replaceChildren();
  const box = el("div", "loading");
  box.append(el("span", "spinner"), el("span", "", message));
  container.append(box);
}

function showError(container, title, err) {
  container.hidden = false;
  container.replaceChildren();
  const box = el("div", "error-card");
  box.append(
    el("strong", "", title),
    el("span", "", err && err.message ? err.message : "Please try again.")
  );
  container.append(box);
}

function cleanAnswerText(text) {
  // Citations get their own verified chips below the answer, so the prose
  // does not need the raw [file:start-end] markers repeated inline.
  return String(text || "")
    .replace(/\s*\[[^\]\s]+:\d+-\d+\]/g, "")
    .replace(/[ \t]+\n/g, "\n")
    .trim();
}

function renderAnswer(container, data) {
  container.hidden = false;
  container.replaceChildren();
  const card = el("article", "answer-card");

  const top = el("div", "answer-top");
  const verified = Boolean(data.verified);
  top.append(el(
    "span",
    verified ? "verified-badge" : "unverified-badge",
    verified ? "✓ Citations verified" : "⚠ Citations not fully verified"
  ));
  const metaBits = [];
  if (typeof data.retrieved === "number") metaBits.push(data.retrieved + " chunks retrieved");
  if (typeof data.elapsed_ms === "number") metaBits.push(Math.round(data.elapsed_ms) + " ms");
  if (data.cached) metaBits.push("cached");
  if (metaBits.length) top.append(el("span", "meta", metaBits.join(" · ")));
  card.append(top);

  const body = el("div", "answer-text");
  const cleaned = cleanAnswerText(data.text) || "No answer returned.";
  cleaned.split(/\n{2,}/).forEach((paragraph) => {
    body.append(el("p", "", paragraph));
  });
  card.append(body);

  const citations = Array.isArray(data.citations) ? data.citations : [];
  const checks = Array.isArray(data.checks) ? data.checks : [];
  if (citations.length) {
    const section = el("div", "citations");
    section.append(el("h3", "", "Sources checked by the Checker agent"));
    const list = el("ul", "citation-list");
    citations.forEach((citation) => {
      const check = checks.find((c) => c.citation === citation);
      const item = el("li");
      item.append(
        el("span", check && check.ok ? "check-ok" : "check-bad",
           check && check.ok ? "✓" : "⚠"),
        el("span", "", citation)
      );
      if (check && check.reason) item.title = check.reason;
      list.append(item);
    });
    section.append(list);
    card.append(section);
  }

  const provider = String(data.provider || "");
  const providerText = provider.startsWith("mock")
    ? "Provider: labelled extractive fallback (no LLM key configured) — citations still verified against the index."
    : "Provider: " + (provider || "unknown");
  card.append(el("p", "provider", providerText));
  container.append(card);
}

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

function renderReview(container, data) {
  container.hidden = false;
  container.replaceChildren();
  const findings = Array.isArray(data.findings) ? data.findings : [];

  const summary = el("div", "review-summary" + (findings.length ? "" : " no-findings"));
  summary.append(
    el("strong", "", findings.length
      ? findings.length + (findings.length === 1 ? " finding" : " findings")
      : "No findings — clean diff"),
    el("span", "", data.summary || "")
  );
  container.append(summary);

  if (!findings.length) return;
  const list = el("div", "findings");
  findings.forEach((finding) => {
    const severity = ["high", "medium", "low"].includes(finding.severity)
      ? finding.severity : "low";
    const card = el("article", "finding");
    const content = el("div");
    content.append(
      el("h3", "", RULE_TITLES[finding.rule] || finding.rule || "Finding"),
      el("p", "", finding.message || "")
    );
    if (finding.file) {
      content.append(el(
        "p", "location",
        finding.file + (finding.line ? ":" + finding.line : "")
      ));
    }
    card.append(el("span", "severity " + severity, severity), content);
    list.append(card);
  });
  container.append(list);
}

async function ask(question) {
  const result = $("askResult");
  const button = $("askBtn");
  button.disabled = true;
  button.textContent = "Asking…";
  showLoading(result, "Retrieving code and verifying citations…");
  try {
    const data = await postJson("/api/ask", { question });
    renderAnswer(result, data);
  } catch (err) {
    showError(result, "Could not answer that", err);
  } finally {
    button.disabled = false;
    button.textContent = "Ask";
  }
}

$("askForm").addEventListener("submit", (event) => {
  event.preventDefault();
  const question = $("question").value.trim();
  if (!question) {
    showError($("askResult"), "Ask a question first",
              new Error("Type a question or tap a sample question above."));
    return;
  }
  ask(question);
});

document.querySelectorAll(".chip[data-question]").forEach((chip) => {
  chip.addEventListener("click", () => {
    $("question").value = chip.dataset.question;
    ask(chip.dataset.question);
  });
});

$("reviewBtn").addEventListener("click", async () => {
  const result = $("reviewResult");
  const button = $("reviewBtn");
  const diff = $("diff").value.trim();
  if (!diff) {
    showError(result, "Paste a diff first",
              new Error("The Reviewer needs a unified diff to check."));
    return;
  }
  button.disabled = true;
  button.textContent = "Reviewing…";
  showLoading(result, "Running review rules over the diff…");
  try {
    renderReview(result, await postJson("/api/review", { diff }));
  } catch (err) {
    showError(result, "Could not review that diff", err);
  } finally {
    button.disabled = false;
    button.textContent = "Review sample diff";
  }
});

$("indexBtn").addEventListener("click", async () => {
  const status = $("indexStatus");
  status.textContent = "Indexing…";
  try {
    const data = await postJson("/api/index", { path: $("path").value.trim() });
    status.textContent =
      "Indexed " + data.path + ": " + data.files_scanned +
      " files, " + data.chunks + " chunks.";
    setRepoStatus("ready",
      "Indexed " + data.path + " · " + data.files_scanned +
      " files · " + data.chunks + " chunks");
  } catch (err) {
    status.textContent = "Index failed: " + err.message;
  }
});

function setRepoStatus(state, text) {
  const dot = document.querySelector("#repoStatus .status-dot");
  if (dot) dot.className = "status-dot " + state;
  $("repoStatusText").textContent = text;
}

// Boot: learn whether this is the public demo or a local install, then
// warm the sample index so the first question is fast and the status
// pill reports real numbers instead of a promise.
(async function boot() {
  let health = {};
  try {
    const res = await fetch("/api/health");
    health = await res.json();
  } catch (err) {
    setRepoStatus("error", "Backend unreachable — refresh to retry");
    return;
  }

  if (!health.public_demo) {
    // Local install: API key + arbitrary repo path live in collapsed
    // advanced settings. On the public demo they are removed entirely.
    $("advancedSettings").hidden = false;
    $("demoNote").textContent =
      "Local install — index any repo under INDEX_ROOT from Advanced settings.";
  }

  try {
    const data = await postJson("/api/index", { path: "sample_repo" });
    setRepoStatus("ready",
      "Sample repo ready · " + data.files_scanned +
      " files · " + data.chunks + " chunks");
  } catch (err) {
    // Ask auto-indexes the sample in public-demo mode, so this is not fatal.
    setRepoStatus("ready", "Sample repo indexes on your first question");
  }
})();
