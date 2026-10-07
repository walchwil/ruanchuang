"""The gateway's durable stores; routes and recovery workers share the same instances."""
import os
from pathlib import Path
from run.services.pdf_jobs import PdfJobStore
from run.services.pdf_derivatives import PdfDerivativeStore
from run.services.pdf_workflows import PdfWorkflowStore
from run.services.knowledge_questions import KnowledgeQuestionStore

PROJECT_ROOT = Path(__file__).resolve().parents[2]
PDF_JOBS = PdfJobStore(PROJECT_ROOT / "data/pdf_jobs")
PDF_WORKFLOWS = PdfWorkflowStore(PDF_JOBS)
PDF_DERIVATIVES = PdfDerivativeStore(PROJECT_ROOT / "data")
QUESTION_JOBS = KnowledgeQuestionStore(os.getenv("KNOWLEDGE_QUESTION_DIR") or PROJECT_ROOT / "data/knowledge_questions")
