"""Dashboard pages for the knowledge subsystem (src/cua/knowledge/): upload
files, watch ingest status, ask RAG questions over what's been indexed.

A deliberate, additive convention upgrade over cua.app.server's single-file,
no-blueprint style (see CLAUDE.md) -- registered into create_app() there via
``app.register_blueprint(knowledge_bp)`` rather than growing that file
further. Reuses its exact inline-HTML-plus-_escape() style, just in its own
module, for its own feature area.
"""

from __future__ import annotations

import threading

from flask import Blueprint, jsonify, request

from cua.app.server import BASE_CSS, _escape
from cua.knowledge import extract, ingest, storage, store

knowledge_bp = Blueprint("knowledge", __name__)


@knowledge_bp.route("/knowledge")
def knowledge_page():
    docs = store.list_documents()
    rows = "".join(
        f"<tr><td>{_escape(d['filename'])}</td><td>{_status_badge(d['status'])}</td>"
        f"<td>{d['chunk_count']}</td>"
        f'<td><button class="secondary" onclick="deleteDoc(\'{d["doc_id"]}\')">Delete</button></td></tr>'
        for d in docs
    )
    html = KNOWLEDGE_PAGE.replace("__CSS__", BASE_CSS).replace(
        "__ROWS__", rows or '<tr><td colspan="4"><span class="empty">No documents yet.</span></td></tr>'
    )
    return html


@knowledge_bp.route("/knowledge/upload", methods=["POST"])
def upload():
    file = request.files.get("file")
    if file is None or not file.filename:
        return jsonify(error="No file given"), 400
    if not extract.is_supported(file.filename):
        return jsonify(error=f"Unsupported file type; allowed: {sorted(extract.ALLOWED_EXTENSIONS)}"), 400

    data = file.read()
    doc_id, is_new = storage.put_file(data, file.filename, source={"uploaded_by": "dashboard"})
    if is_new:
        threading.Thread(target=ingest.run_pipeline, args=(doc_id, data, file.filename, "default"), daemon=True).start()
    return jsonify(doc_id=doc_id, is_new=is_new)


@knowledge_bp.route("/knowledge/status")
def status():
    return jsonify(documents=store.list_documents())


@knowledge_bp.route("/knowledge/delete/<doc_id>", methods=["POST"])
def delete(doc_id):
    storage.delete_file(doc_id)
    return jsonify(ok=True)


@knowledge_bp.route("/knowledge/ask", methods=["POST"])
def ask():
    from cua.knowledge.query import answer_question  # local: keeps the anthropic import off this blueprint's cold path

    data = request.get_json(force=True) or {}
    question = (data.get("question") or "").strip()
    if not question:
        return jsonify(error="question is required"), 400
    result = answer_question(question)
    return jsonify(
        answer=result.answer,
        citations=[{"filename": c.source_filename, "chunk_index": c.chunk_index, "snippet": c.snippet} for c in result.citations],
    )


def _status_badge(status: str) -> str:
    cls = {"indexed": "status-success", "failed": "status-error", "empty": "status-stuck"}.get(status, "status-running")
    return f'<span class="badge {cls}">{_escape(status)}</span>'


KNOWLEDGE_PAGE = """<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>Knowledge base</title>
<style>
__CSS__
#answer { display: none; margin-top: 14px; background: #fff; border: 1.5px solid var(--fg); border-radius: var(--radius); padding: 14px 16px; font-size: 13px; }
.citation { color: var(--muted); font-size: 11px; margin-top: 4px; }
</style>
</head>
<body>
<header class="topbar">
  <div class="topbar-inner">
    <a href="/" class="brand"><span class="mark"></span>task-forge</a>
    <nav><a href="/">&larr; Runs</a></nav>
  </div>
</header>
<main class="page">
  <h1>Knowledge base</h1>
  <p class="lede">Upload documents, or let discovery runs push downloaded files here, then ask questions over everything ingested.</p>
  <div class="panel">
    <h3>Upload a document</h3>
    <input type="file" id="file-input" accept=".pdf,.docx,.txt,.md">
    <button onclick="upload()" style="margin-top:12px;">Upload</button>
    <div id="upload-status" style="margin-top:10px; font-size:12px; color:var(--muted);"></div>
  </div>
  <div class="panel">
    <h3>Documents</h3>
    <table id="doc-table">
      <thead><tr><th>Filename</th><th>Status</th><th>Chunks</th><th></th></tr></thead>
      <tbody>__ROWS__</tbody>
    </table>
  </div>
  <div class="panel">
    <h3>Ask a question</h3>
    <textarea id="question" placeholder="What does the SOC 2 report say about access control?"></textarea>
    <button onclick="ask()">Ask</button>
    <div id="answer"></div>
  </div>
</main>
<script>
async function upload() {
  const input = document.getElementById('file-input');
  if (!input.files.length) return;
  const fd = new FormData();
  fd.append('file', input.files[0]);
  document.getElementById('upload-status').textContent = 'Uploading...';
  const res = await fetch('/knowledge/upload', {method: 'POST', body: fd});
  const data = await res.json();
  if (!res.ok) {
    document.getElementById('upload-status').textContent = 'Error: ' + data.error;
    return;
  }
  document.getElementById('upload-status').textContent = data.is_new ? 'Uploaded, indexing...' : 'Already indexed (duplicate content).';
  pollStatus();
}

async function deleteDoc(docId) {
  await fetch(`/knowledge/delete/${docId}`, {method: 'POST'});
  pollStatus();
}

async function pollStatus() {
  const res = await fetch('/knowledge/status');
  const data = await res.json();
  const table = document.getElementById('doc-table').querySelector('tbody');
  if (!data.documents.length) {
    table.innerHTML = '<tr><td colspan="4"><span class="empty">No documents yet.</span></td></tr>';
    return;
  }
  const classes = {indexed: 'status-success', failed: 'status-error', empty: 'status-stuck'};
  table.innerHTML = data.documents.map(d => {
    const cls = classes[d.status] || 'status-running';
    return `<tr><td>${escapeHtml(d.filename)}</td>` +
      `<td><span class="badge ${cls}">${escapeHtml(d.status)}</span></td>` +
      `<td>${d.chunk_count}</td>` +
      `<td><button class="secondary" onclick="deleteDoc('${d.doc_id}')">Delete</button></td></tr>`;
  }).join('');
}

async function ask() {
  const question = document.getElementById('question').value.trim();
  if (!question) return;
  const answerEl = document.getElementById('answer');
  answerEl.style.display = 'block';
  answerEl.textContent = 'Thinking...';
  const res = await fetch('/knowledge/ask', {
    method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify({question})
  });
  const data = await res.json();
  if (!res.ok) { answerEl.textContent = 'Error: ' + data.error; return; }
  let html = `<div>${escapeHtml(data.answer)}</div>`;
  if (data.citations.length) {
    html += data.citations.map(c => `<div class="citation">source: ${escapeHtml(c.filename)}, chunk ${c.chunk_index}</div>`).join('');
  }
  answerEl.innerHTML = html;
}

function escapeHtml(s) {
  const d = document.createElement('div');
  d.textContent = s;
  return d.innerHTML;
}

setInterval(pollStatus, 2000);
</script>
</body>
</html>
"""
