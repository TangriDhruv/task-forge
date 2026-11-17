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

from cua.app.server import _escape
from cua.knowledge import extract, ingest, storage, store

knowledge_bp = Blueprint("knowledge", __name__)


@knowledge_bp.route("/knowledge")
def knowledge_page():
    docs = store.list_documents()
    rows = "".join(
        f"<tr><td>{_escape(d['filename'])}</td><td>{_status_badge(d['status'])}</td>"
        f"<td>{d['chunk_count']}</td>"
        f'<td><button onclick="deleteDoc(\'{d["doc_id"]}\')">Delete</button></td></tr>'
        for d in docs
    )
    return KNOWLEDGE_PAGE.format(rows=rows or "<tr><td colspan=4><i>No documents yet.</i></td></tr>")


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
    color = {
        "indexed": "#2e5d34", "failed": "#6b3b2e", "empty": "#555",
    }.get(status, "#3b5f8a")
    return f'<span style="background:{color}; color:#fff; padding:2px 8px; border-radius:3px; font-size:11px;">{_escape(status)}</span>'


KNOWLEDGE_PAGE = """<!doctype html>
<html>
<head>
<meta charset="utf-8">
<title>Knowledge base</title>
<style>
  body {{ font-family: -apple-system, Helvetica, Arial, sans-serif; margin: 0; background: #1e1e1e; color: #ddd; }}
  header {{ padding: 14px 20px; background: #252526; border-bottom: 1px solid #3a3a3a; }}
  header h1 {{ font-size: 16px; margin: 0; color: #fff; }}
  main {{ max-width: 760px; margin: 24px auto; padding: 0 16px; }}
  .panel {{ background: #252526; border: 1px solid #3a3a3a; border-radius: 6px; padding: 16px; margin-bottom: 24px; }}
  input, textarea {{ width: 100%; box-sizing: border-box; background: #1e1e1e; color: #eee; border: 1px solid #444; border-radius: 4px; padding: 7px 9px; font-size: 13px; }}
  button {{ margin-top: 10px; background: #3b5f8a; color: #fff; border: none; border-radius: 4px; padding: 9px 16px; font-size: 13px; cursor: pointer; }}
  button:hover {{ background: #4a74a8; }}
  table {{ width: 100%; border-collapse: collapse; font-size: 13px; }}
  td {{ padding: 6px 8px; border-bottom: 1px solid #333; }}
  a {{ color: #7fc8ff; }}
  #answer {{ display:none; margin-top: 12px; background: #1f2a1f; border: 1px solid #2e5d34; border-radius: 6px; padding: 10px 14px; font-size: 13px; }}
  .citation {{ color: #9a9a9a; font-size: 11px; margin-top: 2px; }}
</style>
</head>
<body>
<header><h1>Knowledge base</h1></header>
<main>
  <p><a href="/">&larr; back to runs</a></p>
  <div class="panel">
    <h3 style="margin-top:0">Upload a document</h3>
    <input type="file" id="file-input" accept=".pdf,.docx,.txt,.md">
    <button onclick="upload()">Upload</button>
    <div id="upload-status" style="margin-top:8px; font-size:12px; color:#9a9a9a;"></div>
  </div>
  <div class="panel">
    <h3 style="margin-top:0">Documents</h3>
    <table id="doc-table">{rows}</table>
  </div>
  <div class="panel">
    <h3 style="margin-top:0">Ask a question</h3>
    <textarea id="question" placeholder="What does the SOC 2 report say about access control?"></textarea>
    <button onclick="ask()">Ask</button>
    <div id="answer"></div>
  </div>
</main>
<script>
async function upload() {{
  const input = document.getElementById('file-input');
  if (!input.files.length) return;
  const fd = new FormData();
  fd.append('file', input.files[0]);
  document.getElementById('upload-status').textContent = 'Uploading...';
  const res = await fetch('/knowledge/upload', {{method: 'POST', body: fd}});
  const data = await res.json();
  if (!res.ok) {{
    document.getElementById('upload-status').textContent = 'Error: ' + data.error;
    return;
  }}
  document.getElementById('upload-status').textContent = data.is_new ? 'Uploaded, indexing...' : 'Already indexed (duplicate content).';
  pollStatus();
}}

async function deleteDoc(docId) {{
  await fetch(`/knowledge/delete/${{docId}}`, {{method: 'POST'}});
  pollStatus();
}}

async function pollStatus() {{
  const res = await fetch('/knowledge/status');
  const data = await res.json();
  const table = document.getElementById('doc-table');
  if (!data.documents.length) {{
    table.innerHTML = '<tr><td colspan=4><i>No documents yet.</i></td></tr>';
    return;
  }}
  table.innerHTML = data.documents.map(d => {{
    const colors = {{indexed: '#2e5d34', failed: '#6b3b2e', empty: '#555'}};
    const color = colors[d.status] || '#3b5f8a';
    return `<tr><td>${{escapeHtml(d.filename)}}</td>` +
      `<td><span style="background:${{color}}; color:#fff; padding:2px 8px; border-radius:3px; font-size:11px;">${{d.status}}</span></td>` +
      `<td>${{d.chunk_count}}</td>` +
      `<td><button onclick="deleteDoc('${{d.doc_id}}')">Delete</button></td></tr>`;
  }}).join('');
}}

async function ask() {{
  const question = document.getElementById('question').value.trim();
  if (!question) return;
  const answerEl = document.getElementById('answer');
  answerEl.style.display = 'block';
  answerEl.textContent = 'Thinking...';
  const res = await fetch('/knowledge/ask', {{
    method: 'POST', headers: {{'Content-Type': 'application/json'}}, body: JSON.stringify({{question}})
  }});
  const data = await res.json();
  if (!res.ok) {{ answerEl.textContent = 'Error: ' + data.error; return; }}
  let html = `<div>${{escapeHtml(data.answer)}}</div>`;
  if (data.citations.length) {{
    html += data.citations.map(c => `<div class="citation">source: ${{escapeHtml(c.filename)}}, chunk ${{c.chunk_index}}</div>`).join('');
  }}
  answerEl.innerHTML = html;
}}

function escapeHtml(s) {{
  const d = document.createElement('div');
  d.textContent = s;
  return d.innerHTML;
}}

setInterval(pollStatus, 2000);
</script>
</body>
</html>
"""
