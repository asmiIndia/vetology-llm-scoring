"""Standalone canine-thorax scoring runner using local Ollama.

Usage: python main.py --file <gold_standard.xlsx> [--cases N] [--resume <checkpoint.xlsx>]
Install dependencies from the repository root requirements.txt.
"""

import argparse
import hashlib
import json
import os
import re
import tempfile
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import NamedTuple
from urllib import request as urllib_request

import dotenv
import openpyxl
import pandas as pd
from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
from openpyxl.utils import get_column_letter



# --- config ---




DEFAULT_OLLAMA_MODEL = "qwen3:4b"
DEFAULT_OLLAMA_BASE_URL = "http://localhost:11434"

# Bump this when the runtime prompt or scoring interpretation changes.
# 2026-11-04.1: requests set num_ctx so the model receives the full prompt;
# earlier runs on a 4096-token default context saw a truncated prompt.
# 2026-11-05.1: condition-named JSON object output replaces the positional
# array; labels are validated and mapped to workbook columns by name.
PROMPT_VERSION = "2026-11-05.1"

# Default to a small validation run; request the full cohort explicitly only
# after reviewing the test output.
TEST_CASE_LIMIT = 2

# The Gold Standard condition columns occupy zero-based positions 8 through
# 27 in the approved workbook layout.
GOLD_STANDARD_COLUMNS_START = 8
GOLD_STANDARD_COLUMNS_END = 28
EXPECTED_CONDITION_COUNT = 20

CASE_ID_COLUMN = "CaseID"
ORIGINAL_REPORT_COLUMNS = (
    "Findings (original radiologist report)",
    "Conclusions (original radiologist report)",
)
EXISTING_AI_REPORT_COLUMNS = (
    "Findings (AI report)",
    "Conclusions (AI report)",
)
REPORT_SECTIONS_LABEL = "Findings; Conclusions"

PROVIDER_NAME = "ollama"
PROVIDER_LABEL = "Ollama"
RADIOLOGIST_PREFIX = f"{PROVIDER_LABEL}_Radiologist_"
AI_REPORT_PREFIX = f"{PROVIDER_LABEL}_AI_"

OUTPUT_PREFIX = "confusion_metrics_canine_thorax"
SCORED_SHEET = "Scored_Data_Rows"
MATRIX_1_SHEET = "Matrix_1_Radiologist"
MATRIX_2_SHEET = "Matrix_2_Your_LLM"

STATUS_PENDING = "pending"
STATUS_COMPLETE = "complete"

# Model request parameters.
TEMPERATURE = 0.0
# Condition-named output repeats all 20 names (~250 tokens); 150 would cut
# the JSON object short.
MAX_OUTPUT_TOKENS = 512
THINKING_LEVEL = "N/A"
REQUEST_TIMEOUT_SECONDS = 600
MAX_ATTEMPTS = 5
INITIAL_BACKOFF_SECONDS = 2.0
INTER_CASE_PAUSE_SECONDS = 0.4

# Context window requested from Ollama. Without it, Ollama falls back to a
# server default (4096 tokens on a CPU-only host), which silently truncates
# the ~4,500-token prompt.
DEFAULT_NUM_CTX = 8192

# Lower bound on tokens in any complete prompt. On Ollama 0.40.14, qwen3:4b
# reported prompt_eval_count 4,601 for the prompt with this SHA-256 and a
# one-character report (chat template + system prompt + user preamble); the
# floor keeps a small margin. A prompt truncated at num_ctx 8192 keeps at
# most 4,098 tokens, so it falls below. Re-measure both values whenever
# prompts.json, the master text, or the output contract changes.
PROMPT_TOKEN_FLOOR = 4530
PROMPT_TOKEN_FLOOR_SHA256 = (
    "2e5f7dc5f87978ab29a8f004c191e6b72df76db218b7283332a65993a5bcb1d2"
)
MIN_NUM_CTX = PROMPT_TOKEN_FLOOR + MAX_OUTPUT_TOKENS


def parse_num_ctx(value):
    """Validate a context-window size; blank or None means the default."""
    if value is None or str(value).strip() == "":
        return DEFAULT_NUM_CTX
    text = str(value).strip()
    if isinstance(value, bool) or not re.fullmatch(r"\d+", text):
        raise ValueError(
            f"OLLAMA_NUM_CTX must be a whole number of tokens; got {value!r}."
        )
    num_ctx = int(text)
    if num_ctx < MIN_NUM_CTX:
        raise ValueError(
            f"OLLAMA_NUM_CTX must be at least {MIN_NUM_CTX} tokens to fit the "
            f"prompt and output; got {num_ctx}."
        )
    return num_ctx


@dataclass(frozen=True)
class Settings:
    """Model selection supplied by the environment or a .env file."""

    model: str
    base_url: str
    num_ctx: int = DEFAULT_NUM_CTX


def load_settings(environ=None):
    """Read OLLAMA_MODEL, OLLAMA_BASE_URL and OLLAMA_NUM_CTX."""
    environ = os.environ if environ is None else environ
    return Settings(
        model=environ.get("OLLAMA_MODEL", DEFAULT_OLLAMA_MODEL),
        base_url=environ.get("OLLAMA_BASE_URL", DEFAULT_OLLAMA_BASE_URL),
        num_ctx=parse_num_ctx(environ.get("OLLAMA_NUM_CTX")),
    )


def prediction_columns(conditions):
    """Radiologist-report columns first, then existing-AI-report columns."""
    return [
        f"{prefix}{condition}"
        for prefix in (RADIOLOGIST_PREFIX, AI_REPORT_PREFIX)
        for condition in conditions
    ]


# --- labels ---





POSITIVE = "Positive"
NEGATIVE = "Negative"
VALID_LABELS = frozenset({POSITIVE, NEGATIVE})

_POSITIVE_ALIASES = frozenset({"POSITIVE", "ABNORMAL", "1", "TRUE", "POS"})
_NEGATIVE_ALIASES = frozenset({"NEGATIVE", "NORMAL", "0", "FALSE", "NEG"})

GENERALIZED_CARDIOMEGALY = "cardiomegaly"
LEFT_SIDED_CARDIOMEGALY = "left_sided_cardiomegaly"
RIGHT_SIDED_CARDIOMEGALY = "right_sided_cardiomegaly"


def normalize_label(value):
    """Map supported manual/model encodings to labels; unknowns return None.

    Returning None lets the matrix calculation exclude invalid pairs and
    report their counts instead of treating them as negative.
    """
    if pd.isna(value):
        return None

    text = str(value).strip().upper()
    # Numeric values exported as text, such as "1.0" and "0.0".
    text = re.sub(r"\.0$", "", text)

    if text in _POSITIVE_ALIASES:
        return POSITIVE
    if text in _NEGATIVE_ALIASES:
        return NEGATIVE
    return None


def condition_label_errors(labels, conditions):
    """Problems with a condition-name -> label mapping; empty when valid.

    A valid mapping has exactly one strict Positive/Negative label for every
    expected condition and no other keys. Messages name only expected
    conditions; unexpected keys are counted, not echoed, because they are
    model output that could contain report text.
    """
    if not isinstance(labels, dict):
        return ["Expected a JSON object keyed by condition name."]

    expected = list(conditions)
    errors = []
    missing = [c for c in expected if c not in labels]
    if missing:
        errors.append("Missing condition(s): " + ", ".join(missing) + ".")
    unexpected = [key for key in labels if key not in expected]
    if unexpected:
        errors.append(f"{len(unexpected)} unexpected condition key(s).")
    invalid = [
        c for c in expected
        if c in labels
        and not (isinstance(labels[c], str) and labels[c] in VALID_LABELS)
    ]
    if invalid:
        errors.append(
            "Invalid label (not Positive/Negative) for condition(s): "
            + ", ".join(invalid) + "."
        )
    return errors


def validate_condition_labels(labels, conditions):
    """Raise ValueError unless labels maps every condition to a strict label."""
    errors = condition_label_errors(labels, conditions)
    if errors:
        raise ValueError(" ".join(errors))
    return {condition: labels[condition] for condition in conditions}


def enforce_generalized_cardiomegaly_consistency(labels, conditions):
    """Propagate positive generalized cardiomegaly to both sided labels.

    `labels` maps condition name -> label. This enforces the study's master
    rule after the model returns labels. Side-specific positives do not, on
    their own, change generalized cardiomegaly. Returns a new dict; the input
    is not modified.
    """
    required = (
        GENERALIZED_CARDIOMEGALY,
        LEFT_SIDED_CARDIOMEGALY,
        RIGHT_SIDED_CARDIOMEGALY,
    )
    missing = [condition for condition in required if condition not in conditions]
    if missing:
        raise ValueError(
            "Cannot enforce cardiomegaly consistency; missing condition(s): "
            + ", ".join(missing)
        )

    consistent = validate_condition_labels(labels, conditions)
    if consistent[GENERALIZED_CARDIOMEGALY] == POSITIVE:
        consistent[LEFT_SIDED_CARDIOMEGALY] = POSITIVE
        consistent[RIGHT_SIDED_CARDIOMEGALY] = POSITIVE
    return consistent


# --- reports ---




def combine_report_sections(report_row, columns):
    """Combine only the explicitly supplied report sections for a model call.

    Callers pass the radiologist or existing-AI Findings/Conclusions columns;
    Recommendations and all other workbook fields are intentionally omitted.
    Each non-blank section is rendered as "<Section>:\\n<text>", where the
    section name is the column name up to " (".
    """
    sections = []
    for column in columns:
        value = report_row[column]
        if pd.isna(value):
            continue
        text = str(value).strip()
        if text:
            section_name = column.split(" (", maxsplit=1)[0]
            sections.append(f"{section_name}:\n{text}")
    return "\n\n".join(sections)


# --- prompts ---




_TASK_PATTERN = re.compile(
    r"\[TASK\]\s*(.*?)\s*\[CLINICAL GROUNDING RULES\]", re.DOTALL
)
_RULES_PATTERN = re.compile(
    r"\[CLINICAL GROUNDING RULES\]\s*(.*?)\s*\[OUTPUT FORMAT\]", re.DOTALL
)

# Study-wide rules that take precedence over individual condition prompts.
# The text is part of the prompt hash recorded in every run, so any edit
# here must be accompanied by a PROMPT_VERSION bump in py.
MASTER_INSTRUCTIONS = (
    "You are an expert veterinary data scientist and radiologist "
    "scorer.\n\n"
    "Evaluate the supplied Findings and Conclusions text against each "
    "condition below. Any condition prompt that refers to 'findings' "
    "means all supplied report sections. "
    "Follow the "
    "condition-specific task and rules, subject to these master rules:\n"
    "1. Label an abnormality Positive when the report describes the "
    "target finding or a clear equivalent, even if it does not use the "
    "exact name. For this assignment, alternatives explicitly linked by "
    "'versus' are included possibilities and count as Positive. A "
    "diagnosis "
    "given lesser consideration also counts as Positive when the report "
    "still presents it as a possible explanation. Do not infer findings "
    "from clinical history or a test recommendation alone.\n"
    "2. Label a finding Negative when it is explicitly absent, normal, or "
    "resolved, or when the report explicitly excludes it. Do not turn an "
    "affirmed finding Negative solely because its cause is uncertain. "
    "Follow the advisor's condition-specific guidance for equivocal or "
    "suspected cardiomegaly below.\n"
    "3. Apply age exclusion only when the report explicitly characterizes "
    "the specific target finding as a normal/benign age-related variant. "
    "The patient's age alone, or age-related change listed as one "
    "possible "
    "cause among alternatives, is not sufficient to exclude an otherwise "
    "affirmed abnormal finding. This rule takes precedence over broader "
    "age wording in an individual condition prompt.\n"
    "4. Cardiomegaly means generalized or unspecified enlargement of the "
    "heart. A specifically left- or right-sided enlargement is scored in "
    "its corresponding side-specific condition, not by itself as "
    "generalized cardiomegaly. An equivocal left-sided cardiomegaly "
    "description is Negative for generalized cardiomegaly, Positive for "
    "left-sided cardiomegaly, and Negative for right-sided cardiomegaly. "
    "A suspected right-sided enlargement is Positive for right-sided "
    "cardiomegaly. If generalized cardiomegaly is Positive, both "
    "left-sided and right-sided cardiomegaly must be Positive, unless the "
    "finding was excluded as a normal age-related variant.\n"
    "5. Condition-specific advisor clarifications: diseased_lungs "
    "includes "
    "bronchitis, diffuse bronchial pattern, and viral or allergic lung "
    "disease; pulmonary_nodules includes a pulmonary mass or soft-tissue "
    "mass but not an osteoma; redundant tracheal membrane includes a "
    "slightly undulant, well-defined dorsal tracheal margin but does not "
    "include tracheal collapse or tracheomalacia; thoracic "
    "lymphadenopathy "
    "includes thoracic lymphadenomegaly or thoracic lymph-node/mass "
    "findings, but not findings outside the thorax; focal caudodorsal "
    "lung "
    "includes a focal caudal lung finding, and focal findings may be "
    "multifocal.\n"
    "Return exactly one label for each condition, keyed by its exact "
    "condition name.\n\n"
)


def load_prompt_templates(path):
    """Load the condition-name -> prompt-text mapping from prompts.json."""
    with open(path, "r", encoding="utf-8") as prompt_file:
        templates = json.load(prompt_file)
    if not isinstance(templates, dict):
        raise ValueError("prompts.json must contain a JSON object.")
    return templates


def extract_prompt_sections(condition, prompt_text):
    """Return (task, clinical_rules) from one condition prompt.

    The prompt's own [OUTPUT FORMAT] and [DATA TO ANALYZE] sections are
    dropped; the assembled prompt uses one shared output contract instead.
    """
    task_match = _TASK_PATTERN.search(prompt_text)
    rules_match = _RULES_PATTERN.search(prompt_text)
    if not task_match or not rules_match:
        raise ValueError(
            "Prompt format must contain [TASK], "
            "[CLINICAL GROUNDING RULES], and [OUTPUT FORMAT] "
            f"for condition: {condition}"
        )
    return task_match.group(1).strip(), rules_match.group(1).strip()


def build_system_prompt(templates, conditions):
    """Build one ordered system prompt covering every condition.

    Condition order follows `conditions` (the workbook column order), not
    the order of keys in prompts.json.
    """
    condition_blocks = []
    for condition in conditions:
        if condition not in templates:
            raise ValueError(f"Missing prompt for condition: {condition}")
        task, rules = extract_prompt_sections(condition, templates[condition])
        condition_blocks.append(
            f"CONDITION: {condition}\n"
            f"TASK:\n{task}\n"
            f"CLINICAL GROUNDING RULES:\n{rules}"
        )

    output_contract = (
        "\n\n[OUTPUT FORMAT]\n"
        f"Return a JSON object with exactly {len(conditions)} keys, one for "
        "each condition name below, each used once: "
        + ", ".join(conditions)
        + ". Each value must be Positive or Negative. Do not include "
        "explanations, other keys, or any text outside the JSON object."
    )
    return MASTER_INSTRUCTIONS + "\n\n".join(condition_blocks) + output_contract


def prompt_sha256(system_prompt):
    """Hash of the exact prompt text, recorded in run metadata."""
    return hashlib.sha256(system_prompt.encode("utf-8")).hexdigest()


# --- llm ---






class ScoringError(RuntimeError):
    """Raised when every attempt to score a report has failed."""


class PromptTruncationError(ScoringError):
    """The model did not provably receive the full prompt.

    Truncation is deterministic for a given prompt and context size, so
    this is never retried.
    """


class ScoreResult(NamedTuple):
    labels: dict
    model: str
    prompt_tokens: int


def build_label_schema(conditions):
    """JSON schema: an object with one strict label per condition name."""
    label = {"type": "string", "enum": [POSITIVE, NEGATIVE]}
    return {
        "type": "object",
        "properties": {condition: label for condition in conditions},
        "required": list(conditions),
        "additionalProperties": False,
    }


def build_chat_payload(
    model, system_prompt, report_text, conditions, num_ctx=DEFAULT_NUM_CTX
):
    """Request body for Ollama's /api/chat endpoint."""
    return {
        "model": model,
        "messages": [
            {"role": "system", "content": system_prompt},
            {
                "role": "user",
                "content": f"Radiology report text to evaluate:\n{report_text}",
            },
        ],
        "stream": False,
        "think": False,
        "format": build_label_schema(conditions),
        "options": {
            "temperature": TEMPERATURE,
            "num_predict": MAX_OUTPUT_TOKENS,
            "num_ctx": num_ctx,
        },
    }


def ollama_truncation_limit(num_ctx):
    """Prompt length Ollama truncates to when a prompt exceeds num_ctx.

    Observed on Ollama 0.40.14 with --keep 4: num_ctx 4096 logged
    "truncating input prompt limit=2050 keep=4 new=2050".
    """
    return num_ctx // 2 + 2


def detect_prompt_truncation(prompt_tokens, num_ctx):
    """Return why the prompt was (or cannot be shown not to be) truncated.

    Returns None when the reported prompt_eval_count is consistent with a
    complete prompt.
    """
    if isinstance(prompt_tokens, bool) or not isinstance(prompt_tokens, int):
        return (
            "Ollama did not report prompt_eval_count, so full-prompt "
            "processing cannot be verified."
        )
    if prompt_tokens < PROMPT_TOKEN_FLOOR:
        return (
            f"Ollama processed {prompt_tokens} prompt tokens, fewer than the "
            f"fixed prompt alone (at least {PROMPT_TOKEN_FLOOR})."
        )
    if prompt_tokens == ollama_truncation_limit(num_ctx):
        return (
            f"Ollama processed exactly {prompt_tokens} prompt tokens, its "
            f"truncation length for a {num_ctx}-token context."
        )
    if prompt_tokens + MAX_OUTPUT_TOKENS > num_ctx:
        return (
            f"{prompt_tokens} prompt tokens plus {MAX_OUTPUT_TOKENS} "
            f"output tokens exceed the {num_ctx}-token context."
        )
    return None


class _DuplicateKeys(ValueError):
    def __init__(self, keys):
        super().__init__("duplicate keys")
        self.keys = keys


def _reject_duplicate_keys(pairs):
    """json object_pairs_hook: plain json.loads would keep the last value."""
    seen, duplicates = set(), []
    for key, _ in pairs:
        if key in seen and key not in duplicates:
            duplicates.append(key)
        seen.add(key)
    if duplicates:
        raise _DuplicateKeys(duplicates)
    return dict(pairs)


def parse_labels(response_text, conditions):
    """Return (labels_by_condition, None) or (None, error_message).

    The response must be a JSON object with exactly one Positive/Negative
    label for each condition name. Arrays are rejected: labels are never
    mapped by position.
    """
    conditions = list(conditions)
    try:
        labels = json.loads(
            response_text.strip(), object_pairs_hook=_reject_duplicate_keys
        )
    except _DuplicateKeys as duplicate:
        named = [key for key in duplicate.keys if key in conditions]
        others = len(duplicate.keys) - len(named)
        detail = ", ".join(named)
        if others:
            detail = ", ".join(filter(None, [detail, f"{others} unexpected key(s)"]))
        return None, f"Duplicate condition entries: {detail}."
    except json.JSONDecodeError:
        return None, "Ollama did not return valid JSON labels."

    errors = condition_label_errors(labels, conditions)
    if errors:
        return None, " ".join(errors)
    return {condition: labels[condition] for condition in conditions}, None


def _clean_report_text(report_text):
    if report_text is None or (
        not isinstance(report_text, str) and pd.isna(report_text)
    ):
        return ""
    return str(report_text).strip()


class OllamaClient:
    """Score reports with a local Ollama server, retrying with backoff."""

    def __init__(
        self,
        model,
        base_url,
        *,
        num_ctx=DEFAULT_NUM_CTX,
        max_attempts=MAX_ATTEMPTS,
        initial_backoff=INITIAL_BACKOFF_SECONDS,
        timeout=REQUEST_TIMEOUT_SECONDS,
        urlopen=None,
        sleep=time.sleep,
        log=print,
    ):
        self.model = model
        self.base_url = base_url
        self.num_ctx = parse_num_ctx(num_ctx)
        self.max_attempts = max_attempts
        self.initial_backoff = initial_backoff
        self.timeout = timeout
        self._urlopen = urlopen
        self._sleep = sleep
        self._log = log

    @property
    def chat_url(self):
        return f"{self.base_url.rstrip('/')}/api/chat"

    def _post(self, payload):
        """Send one request; return (content, resolved model, prompt tokens)."""
        urlopen = self._urlopen or urllib_request.urlopen
        http_request = urllib_request.Request(
            self.chat_url,
            data=json.dumps(payload).encode("utf-8"),
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        with urlopen(http_request, timeout=self.timeout) as response:
            response_payload = json.load(response)
        return (
            response_payload.get("message", {}).get("content"),
            response_payload.get("model"),
            response_payload.get("prompt_eval_count"),
        )

    def score(self, system_prompt, report_text, conditions):
        """Score one report and return a ScoreResult keyed by condition."""
        conditions = list(conditions)
        report_text = _clean_report_text(report_text)
        if not report_text:
            raise ValueError("The report text is empty; cannot score this report.")

        payload = build_chat_payload(
            self.model, system_prompt, report_text, conditions, self.num_ctx
        )
        last_error = "The model returned an invalid response."

        for attempt in range(1, self.max_attempts + 1):
            try:
                response_text, resolved_model, prompt_tokens = self._post(payload)
                # Labels from a truncated prompt are invalid even when
                # well-formed, so check this before parsing them.
                reason = detect_prompt_truncation(prompt_tokens, self.num_ctx)
                if reason:
                    raise PromptTruncationError(
                        f"{reason} The case was not scored; increase "
                        f"OLLAMA_NUM_CTX (currently {self.num_ctx})."
                    )
                if not response_text:
                    raise ValueError("The model returned an empty response.")
                labels, error = parse_labels(response_text, conditions)
                if error is None:
                    return ScoreResult(
                        labels, resolved_model or self.model, prompt_tokens
                    )
                last_error = error
            except PromptTruncationError:
                raise
            except Exception as error:
                last_error = str(error)

            if attempt < self.max_attempts:
                delay = self.initial_backoff * (2 ** (attempt - 1))
                self._log(
                    f"Model request failed; retrying in {delay} seconds "
                    f"({attempt + 1}/{self.max_attempts})."
                )
                self._sleep(delay)

        raise ScoringError(
            f"Scoring failed after {self.max_attempts} attempt(s). "
            f"Last error: {last_error}"
        )


# --- workbook_io ---






def read_gold_standard(path):
    """Read the manually reviewed Gold Standard workbook."""
    return pd.read_excel(path, engine="openpyxl")


def validate_gold_standard(dataframe):
    """Check the approved layout and return the ordered condition names.

    The workbook schema defines the authoritative condition order; prompt
    order, prediction columns, and matrix rows all follow this slice.
    """
    required = {
        CASE_ID_COLUMN,
        *ORIGINAL_REPORT_COLUMNS,
        *EXISTING_AI_REPORT_COLUMNS,
    }
    missing = required - set(dataframe.columns)
    if missing:
        raise ValueError(
            "Input workbook is missing required columns: "
            + ", ".join(sorted(missing))
        )

    case_ids = dataframe[CASE_ID_COLUMN]
    # Defect fix: a blank CaseID cannot be matched back to its checkpoint
    # row, so reject it before any data is sent to the model.
    if case_ids.isna().any():
        raise ValueError("Blank CaseID values were found in the input workbook.")
    if case_ids.duplicated().any():
        raise ValueError("Duplicate CaseID values were found in the input workbook.")

    if len(dataframe.columns) < GOLD_STANDARD_COLUMNS_END:
        raise ValueError(
            "Expected 20 Gold Standard condition columns at positions 8–27."
        )

    conditions = dataframe.columns[
        GOLD_STANDARD_COLUMNS_START:GOLD_STANDARD_COLUMNS_END
    ].tolist()
    if len(conditions) != EXPECTED_CONDITION_COUNT:
        raise ValueError(
            f"Expected {EXPECTED_CONDITION_COUNT} conditions, "
            f"but found {len(conditions)}."
        )
    return conditions


def select_lowest_case_ids(dataframe, case_count):
    """Return the `case_count` rows with the lowest CaseIDs, sorted."""
    selected = (
        dataframe.sort_values(CASE_ID_COLUMN).head(case_count).copy()
    )
    if len(selected) != case_count:
        raise ValueError(
            f"Requested {case_count} cases, but only "
            f"{len(selected)} are available."
        )
    return selected


def file_sha256(path):
    """Hash the input workbook so a resume cannot silently use changed data."""
    digest = hashlib.sha256()
    with open(path, "rb") as source:
        for chunk in iter(lambda: source.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def create_unique_output_path(folder, provider_label, model, case_count, now=None):
    """Choose a timestamped output filename and refuse to overwrite a run."""
    timestamp = (now or datetime.now()).strftime("%Y%m%d_%H%M%S")
    safe_model = re.sub(r"[^A-Za-z0-9._-]", "_", model)
    output_path = Path(folder) / (
        f"{OUTPUT_PREFIX}_{provider_label}_{safe_model}_"
        f"{case_count}cases_{timestamp}.xlsx"
    )
    if output_path.exists():
        raise FileExistsError(
            f"Output file already exists; refusing to overwrite: {output_path}"
        )
    return output_path


def _replace_atomically(output_path, write_to):
    """Write via `write_to(temp_path)` in the same folder, then swap in."""
    output_path = Path(output_path)
    temporary_path = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=output_path.parent,
            prefix=f".{output_path.stem}_",
            suffix=".xlsx",
            delete=False,
        ) as temporary_file:
            temporary_path = Path(temporary_file.name)
        write_to(temporary_path)
        os.replace(temporary_path, output_path)
    finally:
        if temporary_path and temporary_path.exists():
            temporary_path.unlink()


def save_scored_rows(scored_rows, output_path):
    """Atomically save labels and metadata; report text is never included."""

    def write(path):
        with pd.ExcelWriter(path, engine="openpyxl") as writer:
            scored_rows.to_excel(writer, sheet_name=SCORED_SHEET, index=False)

    _replace_atomically(output_path, write)


def save_workbook(workbook, output_path):
    """Atomically save a finalized openpyxl workbook over its checkpoint."""
    _replace_atomically(output_path, workbook.save)


# --- checkpoint ---





RUN_COLUMNS = (
    "LLM_Resolved_Model",
    "LLM_Cases_Requested",
    "LLM_Run_Timestamp_UTC",
)


def build_run_metadata(settings, provider, prompt_hash, source_hash):
    """Values that must be identical for a checkpoint to be resumable."""
    return {
        "LLM_Provider": provider,
        "LLM_Model": settings.model,
        "LLM_Endpoint": settings.base_url,
        "LLM_Prompt_Version": PROMPT_VERSION,
        "LLM_Prompt_SHA256": prompt_hash,
        "LLM_Temperature": TEMPERATURE,
        "LLM_Max_Output_Tokens": MAX_OUTPUT_TOKENS,
        "LLM_Context_Window": settings.num_ctx,
        "LLM_Thinking_Level": THINKING_LEVEL,
        "LLM_Report_Sections": REPORT_SECTIONS_LABEL,
        "LLM_Source_SHA256": source_hash,
    }


def new_scored_rows(selected_cases, conditions, metadata, case_count, now=None):
    """Start a checkpoint: IDs, Gold Standard labels, empty predictions.

    Report content is deliberately not copied.
    """
    scored_rows = selected_cases[[CASE_ID_COLUMN, *conditions]].copy()
    for column in prediction_columns(conditions):
        scored_rows[column] = None
    scored_rows["Scoring_Status"] = STATUS_PENDING
    # Largest prompt_eval_count of the case's two model calls.
    scored_rows["LLM_Prompt_Tokens"] = None
    for column, value in metadata.items():
        scored_rows[column] = value
    scored_rows["LLM_Resolved_Model"] = ""
    scored_rows["LLM_Cases_Requested"] = case_count
    scored_rows["LLM_Run_Timestamp_UTC"] = (
        now or datetime.now(timezone.utc)
    ).isoformat(timespec="seconds")
    return scored_rows


def _is_full_prompt_count(value):
    try:
        return int(value) >= PROMPT_TOKEN_FLOOR
    except (TypeError, ValueError):
        return False


def _ensure_not_finalized(checkpoint_path):
    workbook = openpyxl.load_workbook(checkpoint_path, read_only=True)
    try:
        sheets = set(workbook.sheetnames)
    finally:
        workbook.close()
    if {MATRIX_1_SHEET, MATRIX_2_SHEET} & sheets:
        raise ValueError("This workbook is already finalized and cannot be resumed.")
    if SCORED_SHEET not in sheets:
        raise ValueError(f"Checkpoint is missing the {SCORED_SHEET} sheet.")


def load_checkpoint(
    checkpoint_path, gold_standard, conditions, metadata, requested_cases
):
    """Validate a checkpoint against this run.

    Returns (scored_rows, selected_cases, case_count, resolved_model_names).
    """
    _ensure_not_finalized(checkpoint_path)
    scored_rows = pd.read_excel(
        checkpoint_path,
        sheet_name=SCORED_SHEET,
        engine="openpyxl",
        keep_default_na=False,
    )

    # Checkpoints written before num_ctx was set were scored on a possibly
    # truncated prompt; never mix their labels with a complete-prompt run.
    if "LLM_Context_Window" not in scored_rows.columns:
        raise ValueError(
            "Checkpoint has no LLM_Context_Window metadata; it predates the "
            "context-window fix and cannot be resumed. Start a new run."
        )

    expected_prediction_columns = prediction_columns(conditions)
    expected_columns = {
        CASE_ID_COLUMN,
        *conditions,
        *expected_prediction_columns,
        *metadata,
        *RUN_COLUMNS,
        "Scoring_Status",
        "LLM_Prompt_Tokens",
    }
    missing = expected_columns - set(scored_rows.columns)
    if missing:
        raise ValueError(
            "Checkpoint is missing required columns: " + ", ".join(sorted(missing))
        )

    saved_case_count = int(scored_rows["LLM_Cases_Requested"].iloc[0])
    if requested_cases is not None and requested_cases != saved_case_count:
        raise ValueError(
            "The --cases value must match the checkpoint cohort size "
            f"({saved_case_count})."
        )

    for column, expected in metadata.items():
        if scored_rows[column].isna().any():
            raise ValueError(f"Checkpoint metadata is incomplete: {column}.")
        if not scored_rows[column].eq(expected).all():
            raise ValueError(f"Checkpoint {column} does not match this run.")

    if scored_rows[CASE_ID_COLUMN].duplicated().any():
        raise ValueError("Checkpoint contains duplicate CaseIDs.")
    statuses = {STATUS_PENDING, STATUS_COMPLETE}
    if not scored_rows["Scoring_Status"].isin(statuses).all():
        raise ValueError("Checkpoint contains an invalid scoring status.")

    checkpoint_ids = scored_rows[CASE_ID_COLUMN].tolist()
    selected_cases = (
        gold_standard[gold_standard[CASE_ID_COLUMN].isin(checkpoint_ids)]
        .sort_values(CASE_ID_COLUMN)
        .copy()
    )
    if selected_cases[CASE_ID_COLUMN].tolist() != checkpoint_ids:
        raise ValueError(
            "Checkpoint CaseIDs do not match the selected source workbook."
        )

    completed = scored_rows[scored_rows["Scoring_Status"] == STATUS_COMPLETE]
    for _, row in completed.iterrows():
        if any(
            normalize_label(row[column]) is None
            for column in expected_prediction_columns
        ):
            raise ValueError("A completed checkpoint case has invalid predictions.")
        if not _is_full_prompt_count(row["LLM_Prompt_Tokens"]):
            raise ValueError(
                "A completed checkpoint case has a missing or truncated "
                "LLM_Prompt_Tokens value."
            )

    resolved_model_names = {
        name
        for value in scored_rows["LLM_Resolved_Model"].dropna()
        for name in str(value).split("; ")
        if name
    }
    return scored_rows, selected_cases, saved_case_count, resolved_model_names


# --- metrics ---





@dataclass(frozen=True)
class ConditionMetrics:
    condition: str
    tp: int
    fn: int
    tn: int
    fp: int
    positive_reference: int
    negative_reference: int
    invalid_reference: int
    invalid_prediction: int
    matched_cases: int

    @property
    def sensitivity(self):
        """TP / (TP + FN); None when there are no positive references."""
        denominator = self.tp + self.fn
        return self.tp / denominator if denominator else None

    @property
    def specificity(self):
        """TN / (TN + FP); None when there are no negative references."""
        denominator = self.tn + self.fp
        return self.tn / denominator if denominator else None

    @property
    def check(self):
        """Number of cases included in the confusion matrix."""
        return self.tp + self.fn + self.tn + self.fp

    @property
    def reference_check(self):
        """Valid positive plus valid negative reference labels."""
        return self.positive_reference + self.negative_reference


def _index_by_case_id(dataframe, role):
    if CASE_ID_COLUMN not in dataframe.columns:
        raise ValueError(f"{role} dataframe is missing CaseID.")
    # Fail rather than silently discard duplicate records.
    if dataframe[CASE_ID_COLUMN].duplicated().any():
        raise ValueError(f"{role} dataframe contains duplicate CaseIDs.")
    return dataframe.set_index(CASE_ID_COLUMN)


def compute_confusion_metrics(reference, predictions, conditions, prediction_prefix):
    """Compare reference labels to `<prefix><condition>` predictions by CaseID.

    Rows are aligned by CaseID, not by row order. Pairs where either label
    is invalid are excluded from TP/FN/TN/FP but counted separately.
    """
    reference_by_case = _index_by_case_id(reference, "Reference")
    predictions_by_case = _index_by_case_id(predictions, "Prediction")

    common_ids = reference_by_case.index.intersection(predictions_by_case.index)
    if len(common_ids) == 0:
        raise ValueError("No matching CaseIDs found for the comparison.")

    results = []
    for condition in conditions:
        prediction_column = f"{prediction_prefix}{condition}"
        if condition not in reference_by_case.columns:
            raise ValueError(f"Reference column is missing: {condition}")
        if prediction_column not in predictions_by_case.columns:
            raise ValueError(f"Prediction column is missing: {prediction_column}")

        counts = {
            "tp": 0, "fn": 0, "tn": 0, "fp": 0,
            "positive_reference": 0, "negative_reference": 0,
            "invalid_reference": 0, "invalid_prediction": 0,
        }
        for case_id in common_ids:
            truth = normalize_label(reference_by_case.at[case_id, condition])
            prediction = normalize_label(
                predictions_by_case.at[case_id, prediction_column]
            )

            # Reference counts are independent of prediction validity.
            if truth == POSITIVE:
                counts["positive_reference"] += 1
            elif truth == NEGATIVE:
                counts["negative_reference"] += 1
            else:
                counts["invalid_reference"] += 1
            if prediction is None:
                counts["invalid_prediction"] += 1
            if truth is None or prediction is None:
                continue

            if truth == POSITIVE:
                counts["tp" if prediction == POSITIVE else "fn"] += 1
            else:
                counts["tn" if prediction == NEGATIVE else "fp"] += 1

        results.append(
            ConditionMetrics(
                condition=condition, matched_cases=len(common_ids), **counts
            )
        )
    return results


def invalid_label_warnings(metrics):
    """Console warnings for conditions with excluded invalid labels."""
    return [
        f"WARNING: {m.condition} | "
        f"invalid reference labels={m.invalid_reference}, "
        f"invalid prediction labels={m.invalid_prediction}, "
        f"matched cases={m.matched_cases}, "
        f"scored cases={m.check}"
        for m in metrics
        if m.invalid_reference or m.invalid_prediction
    ]


# --- excel_render ---




HEADER_FILL_COLOR = "2EA3F2"
PERCENT_COLUMNS = (6, 7)  # Sensitivity, Specificity

_THIN = Side(style="thin", color="000000")
_BORDER = Border(left=_THIN, right=_THIN, top=_THIN, bottom=_THIN)
_HEADER_FONT = Font(name="Calibri", size=10, bold=True, color="FFFFFF")
_HEADER_FILL = PatternFill(
    start_color=HEADER_FILL_COLOR, end_color=HEADER_FILL_COLOR, fill_type="solid"
)


def matrix_headers(reference_is_gold_standard):
    if reference_is_gold_standard:
        reference_headers = [
            "Positive Ground Truth",
            "Negative Ground Truth",
            "Ground Truth Check",
        ]
    else:
        reference_headers = [
            "Positive LLM Reference",
            "Negative LLM Reference",
            "LLM Reference Check",
        ]
    return [
        "condition",
        "True Positive",
        "False Negative",
        "True Negative",
        "False Positive",
        "Sensitivity",
        "Specificity",
        "Check",
        *reference_headers,
    ]


def write_matrix_sheet(worksheet, metrics, reference_is_gold_standard):
    """Render one row per condition beneath a styled header."""
    worksheet.append(matrix_headers(reference_is_gold_standard))
    for cell in worksheet[1]:
        cell.font = _HEADER_FONT
        cell.fill = _HEADER_FILL
        cell.alignment = Alignment(
            horizontal="center", vertical="center", wrap_text=True
        )
        cell.border = _BORDER

    for m in metrics:
        worksheet.append([
            m.condition, m.tp, m.fn, m.tn, m.fp,
            m.sensitivity, m.specificity, m.check,
            m.positive_reference, m.negative_reference, m.reference_check,
        ])
        row_number = worksheet.max_row
        for cell in worksheet[row_number]:
            cell.border = _BORDER
            cell.alignment = Alignment(
                horizontal="left" if cell.column == 1 else "center",
                vertical="center",
            )
        for column_number in PERCENT_COLUMNS:
            worksheet.cell(row=row_number, column=column_number).number_format = "0.00%"

    worksheet.freeze_panes = "A2"
    worksheet.auto_filter.ref = worksheet.dimensions
    worksheet.row_dimensions[1].height = 34
    for column_cells in worksheet.columns:
        letter = get_column_letter(column_cells[0].column)
        widest = max(len(str(cell.value or "")) for cell in column_cells)
        worksheet.column_dimensions[letter].width = min(max(widest + 2, 12), 30)


# --- runner ---






@dataclass(frozen=True)
class RunRequest:
    input_path: Path
    prompts_path: Path
    output_folder: Path
    cases: int = None
    resume_path: Path = None
    provider: str = PROVIDER_NAME


def _load_prompts(prompts_path):
    if not prompts_path.is_file():
        raise FileNotFoundError(f"Prompt file not found: {prompts_path}")
    templates = load_prompt_templates(prompts_path)
    if len(templates) != EXPECTED_CONDITION_COUNT:
        raise ValueError(
            f"Expected {EXPECTED_CONDITION_COUNT} condition prompts in "
            f"prompts.json; found {len(templates)}."
        )
    return templates


def _score_case(client, system_prompt, case, conditions, log):
    """Return (radiologist labels, AI labels, resolved models, prompt tokens).

    Labels are dicts keyed by condition name. Prompt tokens is the larger
    prompt_eval_count of the two calls.
    """
    case_id = case[CASE_ID_COLUMN]
    sources = (
        ("original radiologist report", ORIGINAL_REPORT_COLUMNS),
        ("existing AI report", EXISTING_AI_REPORT_COLUMNS),
    )
    labels_by_source = []
    models = set()
    prompt_tokens = []
    for description, columns in sources:
        log(f"Scoring {description} for CaseID {case_id}...")
        labels, model, tokens = client.score(
            system_prompt,
            combine_report_sections(case, columns),
            conditions,
        )
        # Validates the condition-name mapping again (any client may drive
        # a run) before applying the cardiomegaly rule by name.
        labels_by_source.append(
            enforce_generalized_cardiomegaly_consistency(labels, conditions)
        )
        models.add(model)
        prompt_tokens.append(tokens)
    return labels_by_source[0], labels_by_source[1], models, max(prompt_tokens)


def _finalize(output_path, scored_rows, selected_cases, conditions, log):
    """Append both matrix sheets to the checkpoint workbook."""
    radiologist_reference = scored_rows[
        [CASE_ID_COLUMN]
        + [f"{RADIOLOGIST_PREFIX}{c}" for c in conditions]
    ].rename(columns={f"{RADIOLOGIST_PREFIX}{c}": c for c in conditions})

    matrices = (
        # Matrix 1: reference = LLM labels from the radiologist report;
        # prediction = LLM labels from the existing AI report (agreement).
        (MATRIX_1_SHEET, radiologist_reference, AI_REPORT_PREFIX, False),
        # Matrix 2: reference = Gold Standard; prediction = LLM labels from
        # the original radiologist report (accuracy).
        (MATRIX_2_SHEET, selected_cases, RADIOLOGIST_PREFIX, True),
    )

    workbook = openpyxl.load_workbook(output_path)
    try:
        for sheet_name, reference, prefix, is_gold in matrices:
            metrics = compute_confusion_metrics(
                reference, scored_rows, conditions, prefix
            )
            for warning in invalid_label_warnings(metrics):
                log(warning)
            write_matrix_sheet(workbook.create_sheet(sheet_name), metrics, is_gold)
        save_workbook(workbook, output_path)
    finally:
        workbook.close()


def run_scoring(request, settings, client, *, log=print, pause=time.sleep):
    """Score the selected cases and write the finalized workbook.

    Returns the output workbook path.
    """
    parse_num_ctx(settings.num_ctx)
    input_path = Path(request.input_path).expanduser().resolve()
    if not input_path.is_file():
        raise FileNotFoundError(f"Input workbook not found: {input_path}")

    templates = _load_prompts(Path(request.prompts_path))
    log(f"Loaded {len(templates)} condition prompts.")
    log(f"Context window: {settings.num_ctx} tokens.")
    log(f"Reading Gold Standard workbook: {input_path}")

    gold_standard = read_gold_standard(input_path)
    conditions = validate_gold_standard(gold_standard)
    log("Excel columns with positions:")
    for position, name in enumerate(gold_standard.columns, start=1):
        log(f"{position} {name!r}")
    log("\nSelected condition columns:")
    for condition in conditions:
        log(repr(condition))

    system_prompt = build_system_prompt(templates, conditions)
    metadata = build_run_metadata(
        settings, request.provider, prompt_sha256(system_prompt), file_sha256(input_path)
    )

    if request.resume_path:
        output_path = Path(request.resume_path).expanduser().resolve()
        if output_path == input_path:
            raise ValueError("Checkpoint path must not be the input workbook.")
        if not output_path.is_file():
            raise FileNotFoundError(f"Checkpoint workbook not found: {output_path}")
        scored_rows, selected_cases, case_count, resolved_models = load_checkpoint(
            output_path, gold_standard, conditions, metadata, request.cases
        )
        log(f"Resuming checkpoint: {output_path.name}")
    else:
        case_count = request.cases or TEST_CASE_LIMIT
        selected_cases = select_lowest_case_ids(gold_standard, case_count)
        scored_rows = new_scored_rows(selected_cases, conditions, metadata, case_count)
        resolved_models = set()
        output_path = create_unique_output_path(
            request.output_folder, PROVIDER_LABEL, settings.model, case_count
        )
        save_scored_rows(scored_rows, output_path)
        log(f"Created local checkpoint: {output_path.name}")

    status = scored_rows["Scoring_Status"]
    completed_count = int((status == STATUS_COMPLETE).sum())
    log(f"Scoring {len(selected_cases)} cases; {completed_count} already complete.")

    # Save after every case so an interrupted run can resume without
    # repeating successful model calls.
    for _, case in selected_cases.iterrows():
        case_id = case[CASE_ID_COLUMN]
        row_index = scored_rows.index[
            scored_rows[CASE_ID_COLUMN] == case_id
        ][0]
        if scored_rows.at[row_index, "Scoring_Status"] == STATUS_COMPLETE:
            continue

        try:
            radiologist_labels, ai_labels, models, prompt_tokens = _score_case(
                client, system_prompt, case, conditions, log
            )
        except Exception as error:
            save_scored_rows(scored_rows, output_path)
            raise RuntimeError(
                "Scoring stopped. Completed cases are saved in the local "
                f"checkpoint: {output_path}. Resume with --resume "
                f"\"{output_path}\"."
            ) from error

        for prefix, labels in (
            (RADIOLOGIST_PREFIX, radiologist_labels),
            (AI_REPORT_PREFIX, ai_labels),
        ):
            # Map by condition name to the workbook's condition columns.
            for condition in conditions:
                scored_rows.at[row_index, f"{prefix}{condition}"] = labels[condition]

        scored_rows.at[row_index, "LLM_Prompt_Tokens"] = prompt_tokens
        resolved_models.update(models)
        scored_rows["LLM_Resolved_Model"] = "; ".join(sorted(resolved_models))
        scored_rows.at[row_index, "Scoring_Status"] = STATUS_COMPLETE
        save_scored_rows(scored_rows, output_path)
        completed_count += 1
        log(
            f"Checkpoint saved ({completed_count}/{len(selected_cases)} "
            "cases complete)."
        )
        pause(INTER_CASE_PAUSE_SECONDS)

    scored_rows["LLM_Resolved_Model"] = "; ".join(sorted(resolved_models))
    save_scored_rows(scored_rows, output_path)
    log(f"All case labels are complete. Finalizing: {output_path.name}")

    _finalize(output_path, scored_rows, selected_cases, conditions, log)

    log("\nTest completed successfully.")
    log(f"Workbook: {output_path}")
    log(f"Cases scored: {len(selected_cases)}")
    log(
        "Matrix 1 compares AI-scored LLM labels from the radiologist report "
        "against AI-scored LLM labels from the AI report."
    )
    log(
        "Matrix 2 compares this model's radiologist-report labels "
        "against the Gold Standard."
    )
    return output_path


# --- cli ---





PROJECT_FOLDER = Path(__file__).resolve().parent


def build_parser():
    parser = argparse.ArgumentParser(
        description=(
            "Score Vetology canine thorax reports against the manual "
            "Gold Standard."
        )
    )
    parser.add_argument(
        "--file",
        type=str,
        required=True,
        help="Path to the local manually reviewed Gold Standard workbook.",
    )
    parser.add_argument(
        "--cases",
        type=int,
        default=None,
        help=(
            "Number of lowest CaseIDs to score (default: 2 for a new run; "
            "a resumed run uses its saved cohort size)."
        ),
    )
    parser.add_argument(
        "--resume",
        type=str,
        help=(
            "Resume an interrupted run from its local checkpoint workbook. "
            "The input workbook, provider, model, and prompts must match."
        ),
    )
    parser.add_argument(
        "--provider",
        choices=(PROVIDER_NAME,),
        default=PROVIDER_NAME,
        help="Use the local Ollama server (default: ollama).",
    )
    return parser


def main(argv=None):
    parser = build_parser()
    args = parser.parse_args(argv)
    # Validate local inputs before reading or sending data.
    if args.cases is not None and args.cases < 1:
        parser.error("--cases must be at least 1.")

    dotenv.load_dotenv()
    try:
        settings = load_settings()
    except ValueError as error:
        parser.error(str(error))
    request = RunRequest(
        input_path=Path(args.file),
        prompts_path=PROJECT_FOLDER / "prompts.json",
        output_folder=PROJECT_FOLDER,
        cases=args.cases,
        resume_path=Path(args.resume) if args.resume else None,
        provider=args.provider,
    )
    return run_scoring(
        request,
        settings,
        OllamaClient(settings.model, settings.base_url, num_ctx=settings.num_ctx),
    )


if __name__ == "__main__":
    main()
