"""Background job manager for async PR drift analysis.

Phase 3.1 - Worker layer.

Processes analysis requests asynchronously, tracking progress through stages:
  queued (0%) -> processing (20%) -> processing (50%) -> processing (80%) -> completed (100%)
"""

from __future__ import annotations

import asyncio
import logging
import os
import re
import time
import uuid
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple

from core.ast_extractor import ASTSymbolExtractor
from core.diff_parser import classify_file, parse_diff
from core.doc_parser import DocParser
from core.drift_verifier import detect_documentation_drift
from core.hybrid_matcher import HybridMatcher
from core.models import (
    ChangeType,
    CodeSymbolChange,
    DocSentence,
    DriftAnalysisReport,
    DriftFinding,
    DriftType,
    Severity,
)
from core.serverless import is_serverless
from api.database import get_db

logger = logging.getLogger(__name__)


@dataclass
class Job:
    """In-memory representation of an analysis job."""

    run_id: str
    repo_url: Optional[str] = None
    pr_number: Optional[int] = None
    github_token: Optional[str] = None
    diff_text: Optional[str] = None
    docs: List[dict] = field(default_factory=list)
    confidence_threshold: float = 0.75
    status: str = "queued"
    progress: int = 0
    current_step: Optional[str] = None
    created_at: str = field(
        default_factory=lambda: datetime.now(timezone.utc).isoformat()
    )
    completed_at: Optional[str] = None
    error_message: Optional[str] = None
    report: Optional[DriftAnalysisReport] = None


class JobManager:
    """In-memory job manager backed by SQLite persistence."""

    def __init__(self):
        self._jobs: Dict[str, Job] = {}
        self._lock = asyncio.Lock()
        self._tasks: Dict[str, asyncio.Task] = {}

    # ------------------------------------------------------------------ enqueue

    async def enqueue_pr_analysis(
        self,
        repo_url: str,
        pr_number: int,
        github_token: Optional[str] = None,
        confidence_threshold: float = 0.75,
    ) -> str:
        """Create a queued PR analysis job and start the background task."""
        from uuid import uuid4

        run_id = f"run_{uuid4().hex}"
        job = Job(
            run_id=run_id,
            repo_url=repo_url,
            pr_number=pr_number,
            github_token=github_token,
            confidence_threshold=confidence_threshold,
        )
        self._jobs[run_id] = job

        db = get_db()
        db.create_run(
            run_id=run_id,
            repo_name=repo_url,
            pr_number=pr_number,
            base_commit="",
            head_commit="",
        )

        task = asyncio.create_task(self._run_pr_analysis(run_id))
        self._tasks[run_id] = task
        logger.info("Enqueued PR analysis job %s for PR %s", run_id, pr_number)
        return run_id

    async def enqueue_diff_analysis(
        self,
        diff_text: str,
        docs: List[dict],
        confidence_threshold: float = 0.75,
    ) -> str:
        """Create a queued diff-analysis (playground) job and start the task."""
        from uuid import uuid4

        run_id = f"run_{uuid4().hex}"
        job = Job(
            run_id=run_id,
            diff_text=diff_text,
            docs=docs,
            confidence_threshold=confidence_threshold,
        )
        self._jobs[run_id] = job

        db = get_db()
        db.create_run(
            run_id=run_id,
            repo_name="playground",
            pr_number=None,
            base_commit="",
            head_commit="",
        )

        task = asyncio.create_task(self._run_diff_analysis(run_id))
        self._tasks[run_id] = task
        logger.info("Enqueued diff analysis job %s", run_id)
        return run_id

    # ------------------------------------------------------------------ synchronous execution (serverless-friendly)

    def run_pr_analysis_sync(
        self,
        repo_url: str,
        pr_number: int,
        github_token: Optional[str] = None,
        confidence_threshold: float = 0.75,
    ) -> str:
        """Run PR analysis synchronously (for serverless environments).

        Runs the full pipeline inline and returns the run_id once completed.
        """
        from uuid import uuid4

        run_id = f"run_{uuid4().hex}"
        job = Job(
            run_id=run_id,
            repo_url=repo_url,
            pr_number=pr_number,
            github_token=github_token,
            confidence_threshold=confidence_threshold,
        )
        self._jobs[run_id] = job

        db = get_db()
        db.create_run(
            run_id=run_id,
            repo_name=repo_url,
            pr_number=pr_number,
            base_commit="",
            head_commit="",
        )

        try:
            self._run_pr_analysis_sync_body(job, db)
            logger.info("PR analysis job %s completed synchronously", run_id)
        except Exception as exc:  # pragma: no cover - defensive
            logger.exception("Sync job %s failed: %s", run_id, exc)
            job.status = "failed"
            job.error_message = str(exc)
            db.update_run(run_id, status="failed", error_message=str(exc))
        return run_id

    def run_diff_analysis_sync(
        self,
        diff_text: str,
        docs: List[dict],
        confidence_threshold: float = 0.75,
    ) -> str:
        """Run diff analysis synchronously (for serverless environments)."""
        from uuid import uuid4

        run_id = f"run_{uuid4().hex}"
        job = Job(
            run_id=run_id,
            diff_text=diff_text,
            docs=docs,
            confidence_threshold=confidence_threshold,
        )
        self._jobs[run_id] = job

        db = get_db()
        db.create_run(
            run_id=run_id,
            repo_name="playground",
            pr_number=None,
            base_commit="",
            head_commit="",
        )

        try:
            self._run_diff_analysis_sync_body(job, db)
            logger.info("Diff analysis job %s completed synchronously", run_id)
        except Exception as exc:  # pragma: no cover - defensive
            logger.exception("Sync diff job %s failed: %s", run_id, exc)
            job.status = "failed"
            job.error_message = str(exc)
            db.update_run(run_id, status="failed", error_message=str(exc))
        return run_id

    def _run_pr_analysis_sync_body(self, job: Job, db) -> None:
        """Synchronous body for PR analysis (mirrors _run_pr_analysis)."""
        start_time = time.monotonic()

        # Stage 1: Parse diff (20%)
        self._update_sync(job, "processing", 20, "Fetching PR diff and parsing", db)
        diff_text, base_sha, head_sha = self._fetch_pr_data_sync(job)
        parser = parse_diff(diff_text)

        # Stage 2: Index documentation (50%)
        self._update_sync(job, "processing", 50, "Scanning documentation", db)
        docs = list(job.docs)
        if not docs:
            docs = self._fetch_repo_docs_sync(job, head_sha or base_sha or "HEAD")
        doc_parser = DocParser()
        for doc in docs:
            doc_parser.parse_text(doc["path"], doc["content"])

        # Stage 3: Extract code changes
        extractor = ASTSymbolExtractor()
        changes = extractor.extract_from_diff(parser.code_files)

        # Stage 4: Hybrid match (80%)
        self._update_sync(job, "processing", 80, "Verifying drift", db)
        matcher = HybridMatcher(top_k=10)
        all_sentences: List[Any] = []
        for doc in doc_parser.documents.values():
            all_sentences.extend(doc.sentences)
        matcher.index_documents(all_sentences)

        pairs: List[tuple] = []
        for change in changes:
            cands = matcher.retrieve_candidates(change, top_k=10)
            pairs.extend((change, doc) for doc, _ in cands)

        # Stage 5: Verify drift
        findings = detect_documentation_drift(
            pairs, llm_mode="auto", confidence_threshold=job.confidence_threshold
        )
        if not findings and not parser.doc_files and changes and all_sentences:
            findings = self._detect_unsynced_docs_drift(
                changes, all_sentences, job.confidence_threshold
            )

        # Stage 6: Persist report
        repo_name = job.repo_url or "playground"
        report = DriftAnalysisReport(
            repo_name=repo_name,
            pr_number=job.pr_number,
            base_commit=base_sha or getattr(parser, "base_commit", "") or "",
            head_commit=head_sha or getattr(parser, "head_commit", "") or "",
            timestamp=datetime.now(timezone.utc).isoformat(),
            total_files_analyzed=len(parser.files),
            total_symbols_changed=len(changes),
            total_doc_sentences_scanned=len(all_sentences),
            findings=findings,
            execution_time_seconds=round(time.monotonic() - start_time, 3),
        )

        self._update_sync(job, "completed", 100, None, db, report=report)
        db.save_report(job.run_id, report)

    def _run_diff_analysis_sync_body(self, job: Job, db) -> None:
        """Synchronous body for diff analysis (mirrors _run_diff_analysis)."""
        self._update_sync(job, "processing", 20, "Parsing diff and extracting symbols", db)
        parser = parse_diff(job.diff_text)

        self._update_sync(job, "processing", 50, "Indexing documentation", db)
        doc_parser = DocParser()
        for doc in job.docs:
            doc_parser.parse_text(doc["path"], doc["content"])

        extractor = ASTSymbolExtractor()
        changes = extractor.extract_from_diff(parser.code_files)

        self._update_sync(job, "processing", 80, "Matching & verifying drift", db)
        matcher = HybridMatcher(top_k=10)
        all_sentences: List[Any] = []
        for doc in doc_parser.documents.values():
            all_sentences.extend(doc.sentences)
        matcher.index_documents(all_sentences)

        pairs: List[tuple] = []
        for change in changes:
            cands = matcher.retrieve_candidates(change, top_k=10)
            pairs.extend((change, doc) for doc, _ in cands)

        findings = detect_documentation_drift(
            pairs, confidence_threshold=job.confidence_threshold
        )

        report = DriftAnalysisReport(
            repo_name="playground",
            pr_number=None,
            base_commit="",
            head_commit="",
            timestamp=datetime.now(timezone.utc).isoformat(),
            total_files_analyzed=len(parser.files),
            total_symbols_changed=len(changes),
            total_doc_sentences_scanned=len(all_sentences),
            findings=findings,
            execution_time_seconds=0.0,
        )

        self._update_sync(job, "completed", 100, None, db, report=report)
        db.save_report(job.run_id, report)

    def _update_sync(
        self,
        job: Job,
        status: str,
        progress: int,
        current_step: Optional[str],
        db,
        report: Optional[DriftAnalysisReport] = None,
        error_message: Optional[str] = None,
    ) -> None:
        """Update job in memory and persist to SQLite (synchronous)."""
        job.status = status
        job.progress = progress
        job.current_step = current_step
        if report is not None:
            job.report = report
        if error_message is not None:
            job.error_message = error_message
        if status == "completed":
            job.completed_at = datetime.now(timezone.utc).isoformat()

        db.update_run(
            run_id=job.run_id,
            status=status,
            progress=progress,
            current_step=current_step,
            total_findings=len(report.findings) if report else None,
            report_json=report.model_dump_json(indent=2) if report else None,
            error_message=error_message,
            completed=(status == "completed"),
        )

    # ------------------------------------------------------------------ query

    def get_job(self, run_id: str) -> Optional[Job]:
        return self._jobs.get(run_id)

    def get_all_jobs(self) -> List[Job]:
        return sorted(
            self._jobs.values(), key=lambda j: j.created_at, reverse=True
        )

    # ------------------------------------------------------------------ background tasks

    async def _run_pr_analysis(self, run_id: str) -> None:
        """Full PR analysis pipeline: fetch diff, index docs, extract, match, verify."""
        job = self._jobs.get(run_id)
        if not job:
            return
        db = get_db()

        try:
            start_time = time.monotonic()

            # --- Stage 1: Parse diff (20%)
            await self._update(job, "processing", 20, "Fetching PR diff and parsing")
            diff_text, base_sha, head_sha = await self._fetch_pr_data(job)
            parser = parse_diff(diff_text)

            # --- Stage 2: Index documentation (50%)
            await self._update(job, "processing", 50, "Scanning documentation & computing embeddings")
            docs = list(job.docs)
            if not docs:
                docs = await self._fetch_repo_docs(job, head_sha or base_sha or "HEAD")
            doc_parser = DocParser()
            for doc in docs:
                doc_parser.parse_text(doc["path"], doc["content"])

            # --- Stage 3: Extract code changes
            extractor = ASTSymbolExtractor()
            changes = extractor.extract_from_diff(parser.code_files)

            # --- Stage 4: Hybrid match (80%)
            await self._update(job, "processing", 80, "Verifying drift with Ollama gemma4:e4b")
            matcher = HybridMatcher(top_k=10)
            all_sentences: List[Any] = []
            for doc in doc_parser.documents.values():
                all_sentences.extend(doc.sentences)
            matcher.index_documents(all_sentences)

            pairs: List[tuple] = []
            for change in changes:
                cands = matcher.retrieve_candidates(change, top_k=10)
                pairs.extend((change, doc) for doc, _ in cands)

            # --- Stage 5: Verify drift
            findings = detect_documentation_drift(
                pairs, llm_mode="auto", confidence_threshold=job.confidence_threshold
            )
            if not findings and not parser.doc_files and changes and all_sentences:
                findings = self._detect_unsynced_docs_drift(
                    changes, all_sentences, job.confidence_threshold
                )

            # --- Stage 6: Persist report
            repo_name = job.repo_url or "playground"
            report = DriftAnalysisReport(
                repo_name=repo_name,
                pr_number=job.pr_number,
                base_commit=base_sha or getattr(parser, "base_commit", "") or "",
                head_commit=head_sha or getattr(parser, "head_commit", "") or "",
                timestamp=datetime.now(timezone.utc).isoformat(),
                total_files_analyzed=len(parser.files),
                total_symbols_changed=len(changes),
                total_doc_sentences_scanned=len(all_sentences),
                findings=findings,
                execution_time_seconds=round(time.monotonic() - start_time, 3),
            )

            await self._update(
                job,
                "completed",
                100,
                None,
                report=report,
            )
            db.save_report(run_id, report)
            logger.info("PR analysis job %s completed with %d findings", run_id, len(findings))

        except Exception as exc:  # pragma: no cover - defensive
            logger.exception("Job %s failed: %s", run_id, exc)
            await self._update(
                job,
                "failed",
                job.progress,
                job.current_step,
                error_message=str(exc),
            )
            db = get_db()
            db.update_run(run_id, status="failed", error_message=str(exc))

    async def _run_diff_analysis(self, run_id: str) -> None:
        """Playground diff analysis pipeline (synchronous-style but async-wrapped)."""
        job = self._jobs.get(run_id)
        if not job:
            return
        db = get_db()

        try:
            await self._update(job, "processing", 20, "Parsing diff and extracting symbols")
            parser = parse_diff(job.diff_text)

            await self._update(job, "processing", 50, "Indexing documentation")
            doc_parser = DocParser()
            for doc in job.docs:
                doc_parser.parse_text(doc["path"], doc["content"])

            extractor = ASTSymbolExtractor()
            changes = extractor.extract_from_diff(parser.code_files)

            await self._update(job, "processing", 80, "Matching & verifying drift")
            matcher = HybridMatcher(top_k=10)
            all_sentences: List[Any] = []
            for doc in doc_parser.documents.values():
                all_sentences.extend(doc.sentences)
            matcher.index_documents(all_sentences)

            pairs: List[tuple] = []
            for change in changes:
                cands = matcher.retrieve_candidates(change, top_k=10)
                pairs.extend((change, doc) for doc, _ in cands)

            findings = detect_documentation_drift(
                pairs, confidence_threshold=job.confidence_threshold
            )

            report = DriftAnalysisReport(
                repo_name="playground",
                pr_number=None,
                base_commit="",
                head_commit="",
                timestamp=datetime.now(timezone.utc).isoformat(),
                total_files_analyzed=len(parser.files),
                total_symbols_changed=len(changes),
                total_doc_sentences_scanned=len(all_sentences),
                findings=findings,
                execution_time_seconds=0.0,
            )

            await self._update(
                job,
                "completed",
                100,
                None,
                report=report,
            )
            db.save_report(run_id, report)
            logger.info("Diff analysis job %s completed with %d findings", run_id, len(findings))

        except Exception as exc:  # pragma: no cover - defensive
            logger.exception("Job %s failed: %s", run_id, exc)
            await self._update(
                job,
                "failed",
                job.progress,
                job.current_step,
                error_message=str(exc),
            )
            db.update_run(run_id, status="failed", error_message=str(exc))

    # ------------------------------------------------------------------ helpers

    async def _update(
        self,
        job: Job,
        status: str,
        progress: int,
        current_step: Optional[str],
        report: Optional[DriftAnalysisReport] = None,
        error_message: Optional[str] = None,
    ) -> None:
        """Update job in memory and persist to SQLite."""
        job.status = status
        job.progress = progress
        job.current_step = current_step
        if report is not None:
            job.report = report
        if error_message is not None:
            job.error_message = error_message
        if status == "completed":
            job.completed_at = datetime.now(timezone.utc).isoformat()

        db = get_db()
        db.update_run(
            run_id=job.run_id,
            status=status,
            progress=progress,
            current_step=current_step,
            total_findings=len(report.findings) if report else None,
            report_json=report.model_dump_json(indent=2) if report else None,
            error_message=error_message,
            completed=(status == "completed"),
        )

    @staticmethod
    def _parse_github_owner_repo(repo_url: str) -> Tuple[str, str]:
        """Extract (owner, repo) from a GitHub URL."""
        cleaned = str(repo_url).strip().rstrip("/")
        if cleaned.endswith(".git"):
            cleaned = cleaned[:-4]
        match = re.search(r"github\.com[:/]([^/]+)/([^/]+)", cleaned)
        if match:
            return match.group(1), match.group(2)
        parts = [p for p in cleaned.split("/") if p]
        if len(parts) >= 2:
            return parts[0], parts[1]
        raise ValueError(f"Invalid GitHub repository URL: {repo_url}")

    @staticmethod
    def _github_headers(job: Job, accept: str) -> Dict[str, str]:
        headers = {
            "Accept": accept,
            "User-Agent": "docs-drive-drift-engine",
        }
        token = job.github_token or os.environ.get("GITHUB_TOKEN")
        if token:
            headers["Authorization"] = f"token {token}"
        return headers

    @staticmethod
    def _select_doc_paths(tree_entries: List[dict], max_files: int = 25) -> List[str]:
        """Select and prioritize documentation files from a GitHub git tree."""
        candidates: List[str] = []
        for entry in tree_entries:
            if entry.get("type") != "blob":
                continue
            path = entry.get("path", "")
            size = entry.get("size", 0)
            if not path or (isinstance(size, int) and size > 200_000):
                continue
            if classify_file(path) == "doc":
                candidates.append(path)

        def _priority(p: str) -> Tuple[int, str]:
            lower = p.lower()
            if lower in ("readme.md", "readme.mdx", "readme.rst", "readme"):
                return (0, p)
            if lower.startswith("readme"):
                return (1, p)
            if lower.startswith("docs/"):
                return (2, p)
            return (3, p)

        candidates.sort(key=_priority)
        return candidates[:max_files]

    @staticmethod
    def _detect_unsynced_docs_drift(
        changes: List[CodeSymbolChange],
        all_sentences: List[DocSentence],
        confidence_threshold: float,
    ) -> List[DriftFinding]:
        """Detect when a PR introduces/modifies public code symbols not documented anywhere."""
        doc_corpus = "\n".join(s.sentence_text.lower() for s in all_sentences)
        undocumented: List[CodeSymbolChange] = []
        seen_names: set = set()
        for change in changes:
            name = change.symbol_name
            if not name or name.startswith("_") or name in seen_names:
                continue
            seen_names.add(name)
            normalized = name.replace("-", "_").replace(".", "_").lower()
            if name.lower() not in doc_corpus and normalized not in doc_corpus:
                undocumented.append(change)

        if not undocumented:
            return []

        # Anchor to the primary documentation file (prefer README*)
        anchor = next(
            (s for s in all_sentences if "readme" in s.doc_path.lower()),
            all_sentences[0],
        )
        confidence = max(0.82, confidence_threshold)
        symbol_list = ", ".join(c.symbol_name for c in undocumented[:8])
        if len(undocumented) > 8:
            symbol_list += f" (+{len(undocumented) - 8} more)"
        files_list = sorted({c.file_path for c in undocumented})
        files_preview = ", ".join(files_list[:5])
        if len(files_list) > 5:
            files_preview += f" (+{len(files_list) - 5} more)"

        primary = undocumented[0]
        return [
            DriftFinding(
                id=f"unsynced-{uuid.uuid4().hex[:8]}",
                doc_path=anchor.doc_path,
                doc_line_number=anchor.line_number,
                affected_sentence=anchor.sentence_text,
                code_file_path=primary.file_path,
                code_line_start=primary.line_start,
                code_line_end=primary.line_end,
                code_diff_snippet=primary.diff_hunk,
                drift_type=DriftType.BEHAVIORAL_DISCREPANCY,
                severity=Severity.MEDIUM,
                confidence=confidence,
                explanation=(
                    f"Codebase and documentation are out of sync: this PR introduces or modifies "
                    f"{len(undocumented)} symbol(s) across {files_preview} ({symbol_list}) "
                    f"with no matching documentation updates in {anchor.doc_path}."
                ),
                suggested_fix=(
                    f"Update {anchor.doc_path} to document the new/changed functionality: {symbol_list}."
                ),
            )
        ]

    async def _fetch_pr_data(self, job: Job) -> Tuple[str, str, str]:
        """Fetch PR diff and (base_sha, head_sha) from GitHub API."""
        import httpx

        owner, repo = self._parse_github_owner_repo(str(job.repo_url))
        pr_url = f"https://api.github.com/repos/{owner}/{repo}/pulls/{job.pr_number}"

        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
            diff_resp = await client.get(
                pr_url,
                headers=self._github_headers(job, "application/vnd.github.v3.diff"),
            )
            diff_resp.raise_for_status()

            base_sha = ""
            head_sha = ""
            try:
                meta_resp = await client.get(
                    pr_url,
                    headers=self._github_headers(job, "application/vnd.github.v3+json"),
                )
                if meta_resp.status_code == 200:
                    meta = meta_resp.json()
                    base_sha = (meta.get("base") or {}).get("sha", "") or ""
                    head_sha = (meta.get("head") or {}).get("sha", "") or ""
            except Exception as exc:
                logger.warning("Failed to fetch PR metadata for %s/%s#%s: %s", owner, repo, job.pr_number, exc)

            return diff_resp.text, base_sha, head_sha

    def _fetch_pr_data_sync(self, job: Job) -> Tuple[str, str, str]:
        """Fetch PR diff and (base_sha, head_sha) synchronously."""
        import httpx

        owner, repo = self._parse_github_owner_repo(str(job.repo_url))
        pr_url = f"https://api.github.com/repos/{owner}/{repo}/pulls/{job.pr_number}"

        with httpx.Client(timeout=30.0, follow_redirects=True) as client:
            diff_resp = client.get(
                pr_url,
                headers=self._github_headers(job, "application/vnd.github.v3.diff"),
            )
            diff_resp.raise_for_status()

            base_sha = ""
            head_sha = ""
            try:
                meta_resp = client.get(
                    pr_url,
                    headers=self._github_headers(job, "application/vnd.github.v3+json"),
                )
                if meta_resp.status_code == 200:
                    meta = meta_resp.json()
                    base_sha = (meta.get("base") or {}).get("sha", "") or ""
                    head_sha = (meta.get("head") or {}).get("sha", "") or ""
            except Exception as exc:
                logger.warning("Failed to fetch PR metadata for %s/%s#%s: %s", owner, repo, job.pr_number, exc)

            return diff_resp.text, base_sha, head_sha

    async def _fetch_repo_docs(self, job: Job, ref: str) -> List[dict]:
        """Fetch markdown/documentation files from the GitHub repository."""
        import httpx

        owner, repo = self._parse_github_owner_repo(str(job.repo_url))
        token = job.github_token or os.environ.get("GITHUB_TOKEN")
        docs: List[dict] = []

        async with httpx.AsyncClient(timeout=30.0, follow_redirects=True) as client:
            doc_paths: List[str] = []
            try:
                tree_url = f"https://api.github.com/repos/{owner}/{repo}/git/trees/{ref}?recursive=1"
                tree_resp = await client.get(
                    tree_url,
                    headers=self._github_headers(job, "application/vnd.github.v3+json"),
                )
                if tree_resp.status_code == 200:
                    doc_paths = self._select_doc_paths(tree_resp.json().get("tree", []))
            except Exception as exc:
                logger.warning("Failed to fetch git tree for %s/%s@%s: %s", owner, repo, ref, exc)

            if not doc_paths:
                doc_paths = ["README.md"]

            for path in doc_paths:
                try:
                    if token:
                        url = f"https://api.github.com/repos/{owner}/{repo}/contents/{path}?ref={ref}"
                        resp = await client.get(
                            url, headers=self._github_headers(job, "application/vnd.github.raw")
                        )
                    else:
                        url = f"https://raw.githubusercontent.com/{owner}/{repo}/{ref}/{path}"
                        resp = await client.get(url)
                    if resp.status_code == 200 and resp.text.strip():
                        docs.append({"path": path, "content": resp.text})
                except Exception as exc:
                    logger.debug("Skipping doc %s: %s", path, exc)

        return docs

    def _fetch_repo_docs_sync(self, job: Job, ref: str) -> List[dict]:
        """Synchronously fetch markdown/documentation files from the GitHub repository."""
        import httpx

        owner, repo = self._parse_github_owner_repo(str(job.repo_url))
        token = job.github_token or os.environ.get("GITHUB_TOKEN")
        docs: List[dict] = []

        with httpx.Client(timeout=30.0, follow_redirects=True) as client:
            doc_paths: List[str] = []
            try:
                tree_url = f"https://api.github.com/repos/{owner}/{repo}/git/trees/{ref}?recursive=1"
                tree_resp = client.get(
                    tree_url,
                    headers=self._github_headers(job, "application/vnd.github.v3+json"),
                )
                if tree_resp.status_code == 200:
                    doc_paths = self._select_doc_paths(tree_resp.json().get("tree", []))
            except Exception as exc:
                logger.warning("Failed to fetch git tree for %s/%s@%s: %s", owner, repo, ref, exc)

            if not doc_paths:
                doc_paths = ["README.md"]

            for path in doc_paths:
                try:
                    if token:
                        url = f"https://api.github.com/repos/{owner}/{repo}/contents/{path}?ref={ref}"
                        resp = client.get(
                            url, headers=self._github_headers(job, "application/vnd.github.raw")
                        )
                    else:
                        url = f"https://raw.githubusercontent.com/{owner}/{repo}/{ref}/{path}"
                        resp = client.get(url)
                    if resp.status_code == 200 and resp.text.strip():
                        docs.append({"path": path, "content": resp.text})
                except Exception as exc:
                    logger.debug("Skipping doc %s: %s", path, exc)

        return docs

    async def _fetch_pr_diff(self, job: Job) -> str:
        """Fetch PR diff from GitHub API."""
        diff_text, _, _ = await self._fetch_pr_data(job)
        return diff_text

    def _fetch_pr_diff_sync(self, job: Job) -> str:
        """Fetch PR diff from GitHub API synchronously (for serverless)."""
        diff_text, _, _ = self._fetch_pr_data_sync(job)
        return diff_text


# ---------------------------------------------------------------------------
# Module-level singleton
# ---------------------------------------------------------------------------

job_manager: Optional[JobManager] = None


def get_job_manager() -> JobManager:
    global job_manager
    if job_manager is None:
        job_manager = JobManager()
    return job_manager
