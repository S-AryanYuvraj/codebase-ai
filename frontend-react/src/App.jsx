import { useState } from "react";

// Same /api contract as the static frontend in ../frontend.
async function post(url, body, apiKey) {
  const headers = { "Content-Type": "application/json" };
  if (apiKey.trim()) headers["X-API-Key"] = apiKey.trim();
  const res = await fetch(url, {
    method: "POST",
    headers,
    body: JSON.stringify(body),
  });
  const data = await res.json().catch(() => ({}));
  if (!res.ok) throw new Error(`HTTP ${res.status}: ${JSON.stringify(data)}`);
  return data;
}

export default function App() {
  const [path, setPath] = useState("sample_repo");
  const [question, setQuestion] = useState(
    "How does apply_discount handle the SAVE10 coupon?");
  const [diff, setDiff] = useState(
    '+++ b/shop/pay.py\n@@ -1,2 +1,4 @@\n import os\n' +
    '+API_KEY = "demo-secret-value"\n+print("debug")');
  const [apiKey, setApiKey] = useState("");
  const [out, setOut] = useState("");
  const [busy, setBusy] = useState(false);

  async function run(url, body) {
    setBusy(true);
    setOut("Working...");
    try {
      setOut(JSON.stringify(await post(url, body, apiKey), null, 2));
    } catch (err) {
      setOut("Request failed: " + err.message);
    } finally {
      setBusy(false);
    }
  }

  return (
    <main style={{ fontFamily: "system-ui", maxWidth: 760, margin: "2rem auto" }}>
      <h1>Codebase AI</h1>
      <p>Indexer &rarr; Retriever &rarr; Answer &rarr; Checker, plus a PR Reviewer.</p>
      <section>
        <input type="password" value={apiKey} autoComplete="off"
               placeholder="API key (only if server sets APP_API_KEY)"
               onChange={(e) => setApiKey(e.target.value)} />
      </section>
      <section>
        <input value={path} onChange={(e) => setPath(e.target.value)} />
        <button disabled={busy}
                onClick={() => run("/api/index", { path })}>Index</button>
      </section>
      <section>
        <input value={question} style={{ width: "72%" }}
               onChange={(e) => setQuestion(e.target.value)} />
        <button disabled={busy}
                onClick={() => run("/api/ask", { question })}>Ask</button>
      </section>
      <section>
        <textarea value={diff} rows={7} style={{ width: "100%" }}
                  onChange={(e) => setDiff(e.target.value)} />
        <button disabled={busy}
                onClick={() => run("/api/review", { diff })}>Review</button>
      </section>
      <pre>{out}</pre>
    </main>
  );
}
