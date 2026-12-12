// Static frontend (no build step, works offline). The React version lives in
// frontend-react/ and talks to the same /api contract. Output is written
// with textContent, so answer/diff text cannot inject markup.
async function post(url, body, outId) {
  const out = document.getElementById(outId);
  out.textContent = "Working...";
  const headers = { "Content-Type": "application/json" };
  const apiKey = document.getElementById("apiKey").value.trim();
  if (apiKey) headers["X-API-Key"] = apiKey;
  try {
    const res = await fetch(url, {
      method: "POST",
      headers,
      body: JSON.stringify(body),
    });
    const data = await res.json().catch(() => ({}));
    out.textContent =
      (res.ok ? "" : "HTTP " + res.status + "\n") +
      JSON.stringify(data, null, 2);
  } catch (err) {
    out.textContent = "Request failed: " + err.message;
  }
}

document.getElementById("indexBtn").onclick = () =>
  post("/api/index", { path: document.getElementById("path").value }, "indexOut");
document.getElementById("askBtn").onclick = () =>
  post("/api/ask", { question: document.getElementById("question").value }, "askOut");
document.getElementById("reviewBtn").onclick = () =>
  post("/api/review", { diff: document.getElementById("diff").value }, "reviewOut");

// On the hosted public demo, say plainly what is indexed and what answers.
fetch("/api/health").then((r) => r.json()).then((h) => {
  if (h.public_demo) {
    const note = document.getElementById("demoNote");
    note.hidden = false;
    note.textContent =
      "Public demo: indexing is limited to the bundled sample_repo. " +
      "No LLM API key is configured here, so answers come from the " +
      "labelled local extractive fallback (provider field says so), " +
      "with citations checked against the index.";
  }
}).catch(() => {});
