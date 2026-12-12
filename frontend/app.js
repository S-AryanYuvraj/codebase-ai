// Static frontend (no build step, works offline). The React version lives in
// frontend-react/ and talks to the same /api contract.
async function post(url, body, outId) {
  const out = document.getElementById(outId);
  out.textContent = "Working...";
  try {
    const res = await fetch(url, {
      method: "POST",
      headers: { "Content-Type": "application/json" },
      body: JSON.stringify(body),
    });
    out.textContent = JSON.stringify(await res.json(), null, 2);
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
