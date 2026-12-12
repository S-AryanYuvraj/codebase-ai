import { useState } from "react";

// Same /api contract as the static frontend in ../frontend.
async function post(url, body) {
  const res = await fetch(url, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify(body),
  });
  return res.json();
}

export default function App() {
  const [path, setPath] = useState("sample_repo");
  const [question, setQuestion] = useState(
    "How does apply_discount handle the SAVE10 coupon?");
  const [out, setOut] = useState("");

  return (
    <main style={{ fontFamily: "system-ui", maxWidth: 760, margin: "2rem auto" }}>
      <h1>Codebase AI</h1>
      <p>Indexer &rarr; Retriever &rarr; Answer &rarr; Checker, plus a PR Reviewer.</p>
      <section>
        <input value={path} onChange={(e) => setPath(e.target.value)} />
        <button onClick={async () =>
          setOut(JSON.stringify(await post("/api/index", { path }), null, 2))}>
          Index</button>
      </section>
      <section>
        <input value={question} style={{ width: "72%" }}
               onChange={(e) => setQuestion(e.target.value)} />
        <button onClick={async () =>
          setOut(JSON.stringify(await post("/api/ask", { question }), null, 2))}>
          Ask</button>
      </section>
      <pre>{out}</pre>
    </main>
  );
}
