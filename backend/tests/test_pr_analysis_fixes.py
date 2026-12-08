"""Regression tests for PR analysis, TS/JS AST extraction, HybridMatcher, and unsynced README drift."""

import sys
import tempfile
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

BACKEND_DIR = Path(__file__).parent.parent
sys.path.insert(0, str(BACKEND_DIR))

from api import database as db_mod
from api.worker import JobManager
from core.ast_extractor import ASTSymbolExtractor
from core.diff_parser import parse_diff
from core.doc_parser import DocParser
from core.hybrid_matcher import EmbeddingMode, HybridMatcher


SAMPLE_TINYDB_LIKE_PR = """diff --git a/src/components/TopBar.tsx b/src/components/TopBar.tsx
new file mode 100644
index 0000000..1111111
--- /dev/null
+++ b/src/components/TopBar.tsx
@@ -0,0 +1,10 @@
+export interface TopBarProps {
+  host: string;
+  port: number;
+}
+
+export function TopBar({ host, port }: TopBarProps) {
+  return null;
+}
diff --git a/src/utils/presets.ts b/src/utils/presets.ts
new file mode 100644
index 0000000..2222222
--- /dev/null
+++ b/src/utils/presets.ts
@@ -0,0 +1,5 @@
+export const parseTargetString = (raw: string) => {
+  return raw.trim();
+};
"""


def test_ts_new_files_extract_symbols():
    """New TS/TSX components, interfaces, and arrow functions are extracted (not 0)."""
    parser = parse_diff(SAMPLE_TINYDB_LIKE_PR)
    extractor = ASTSymbolExtractor()
    changes = extractor.extract_from_diff(parser.code_files)
    names = {c.symbol_name for c in changes}
    assert len(changes) >= 3
    assert "TopBarProps" in names
    assert "TopBar" in names
    assert "parseTargetString" in names


def test_hybrid_matcher_retrieves_matching_sentence_not_last_sentence():
    """HybridMatcher indexes per sentence so earlier sentences in README.md are retrieved."""
    readme = (
        "# TinyDB\n\n"
        "The `TopBar` component manages target host and port configuration.\n\n"
        "Installation takes one command.\n\n"
        "License is MIT.\n"
    )
    doc_parser = DocParser()
    doc_parser.parse_text("README.md", readme)
    sentences = []
    for doc in doc_parser.documents.values():
        sentences.extend(doc.sentences)

    matcher = HybridMatcher(mode=EmbeddingMode.OFFLINE, top_k=2)
    matcher.index_documents(sentences)

    parser = parse_diff(SAMPLE_TINYDB_LIKE_PR)
    changes = ASTSymbolExtractor().extract_from_diff(parser.code_files)
    topbar_change = next(c for c in changes if c.symbol_name == "TopBar")

    candidates = matcher.retrieve_candidates(topbar_change, top_k=2)
    assert len(candidates) >= 1
    assert any("TopBar" in doc.sentence_text for doc, _ in candidates)


def test_pr_analysis_fetches_docs_and_flags_unsynced_readme():
    """PR analysis fetches repo README and reports drift when README is unsynced with new code."""
    tmp_db = Path(tempfile.mkdtemp()) / "test_pr_worker.db"
    orig_db_path = db_mod.DEFAULT_DB_PATH
    db_mod.DEFAULT_DB_PATH = tmp_db
    db_mod.db = None

    try:
        def fake_get(url, headers=None, **kwargs):
            resp = MagicMock()
            if url.endswith("/pulls/1") and headers and "diff" in headers.get("Accept", ""):
                resp.status_code = 200
                resp.text = SAMPLE_TINYDB_LIKE_PR
            elif url.endswith("/pulls/1"):
                resp.status_code = 200
                resp.json.return_value = {
                    "base": {"sha": "base123"},
                    "head": {"sha": "head456"},
                }
            elif "/git/trees/" in url:
                resp.status_code = 200
                resp.json.return_value = {
                    "tree": [
                        {"type": "blob", "path": "README.md", "size": 120},
                        {"type": "blob", "path": "src/components/TopBar.tsx", "size": 300},
                    ]
                }
            elif "README.md" in url:
                resp.status_code = 200
                resp.text = (
                    "# TinyDB\n\n"
                    "This is a Next.js project bootstrapped with create-next-app.\n"
                )
            else:
                resp.status_code = 404
                resp.text = ""
            resp.raise_for_status = MagicMock()
            return resp

        with patch("httpx.Client") as mock_client:
            mock_client.return_value.__enter__.return_value.get.side_effect = fake_get
            manager = JobManager()
            run_id = manager.run_pr_analysis_sync(
                repo_url="https://github.com/DakshSingh-GitHub/TinyDB",
                pr_number=1,
            )
            job = manager.get_job(run_id)
            assert job is not None
            assert job.status == "completed"
            assert job.report is not None
            assert job.report.total_files_analyzed == 2
            assert job.report.total_symbols_changed >= 3
            assert job.report.total_doc_sentences_scanned >= 1
            assert len(job.report.findings) >= 1
            assert "TopBar" in job.report.findings[0].explanation
    finally:
        db_mod.DEFAULT_DB_PATH = orig_db_path
        db_mod.db = None
        tmp_db.unlink(missing_ok=True)
