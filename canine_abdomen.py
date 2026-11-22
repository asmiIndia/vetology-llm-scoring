"""Score the feline-thorax and canine-abdomen workbooks with local Ollama."""

import argparse
import hashlib
import json
import re
from datetime import datetime, timezone
from pathlib import Path

import openpyxl
import pandas as pd

import main as scoring


VERSION = "2026-11-13-condition-keyed-output-v1"
CONDITIONS_START = 8
FELINE = (
    "pulmonary_nodules", "esophagitis", "pneumonia", "bronchitis",
    "interstitial", "diseased_lungs", "hypo_plastic_trachea", "cardiomegaly",
    "pleural_effusion", "perihilar_infiltrate", "rtm",
    "focal_caudodorsal_lung", "right_sided_cardiomegaly", "focal_perihilar",
    "left_sided_cardiomegaly", "bronchiectasis",
    "pulmonary_vessel_enlargement", "thoracic_lymphadenopathy",
    "pulmonary_hypoinflation", "pericardial_effusion", "Fe_Alveolar",
)
ABDOMEN = {
    "gastritis", "ascites", "colitis", "liver_mass", "pancreatitis",
    "microhepatia", "small_intestinal_obstruction", "splenic_mass",
    "splenomegaly", "hepatomegaly",
}
SOURCES = {
    "Ollama_Radiologist_": scoring.ORIGINAL_REPORT_COLUMNS,
    "Ollama_AI_": scoring.EXISTING_AI_REPORT_COLUMNS,
}


def read_json(path):
    with path.open(encoding="utf-8") as file:
        value = json.load(file)
    if not isinstance(value, dict) or not all(
        isinstance(key, str) and isinstance(prompt, str)
        for key, prompt in value.items()
    ):
        raise ValueError(f"Expected a JSON string map in {path.name}.")
    return value


def load_prompts(folder, conditions):
    if tuple(conditions) == FELINE:
        profile = read_json(folder / "prompts_feline_thorax.json")
        dataset = "feline_thorax"
    elif set(conditions) == ABDOMEN:
        profile = read_json(folder / "prompt_abodomen.json")
        dataset = "canine_abdomen"
    else:
        raise ValueError(
            "Workbook condition columns do not match feline thorax or "
            "canine abdomen."
        )

    shared = read_json(folder / "prompts_additional_shared.json")
    if not {"instructions", "output_contract"}.issubset(shared):
        raise ValueError("Shared prompt profile is missing required fields.")
    missing = [condition for condition in conditions if condition not in profile]
    if missing:
        raise ValueError("Prompt profile missing: " + ", ".join(missing))

    sections = []
    for condition in conditions:
        prompt = profile[condition]
        if dataset == "canine_abdomen":
            task = re.search(
                r"\[TASK\]\s*(.*?)\s*\[CLINICAL GROUNDING RULES\]",
                prompt, re.DOTALL,
            )
            rules = re.search(
                r"\[CLINICAL GROUNDING RULES\]\s*(.*?)\s*\[OUTPUT FORMAT\]",
                prompt, re.DOTALL,
            )
            if not task or not rules:
                raise ValueError(f"Invalid abdominal prompt for {condition}.")
            prompt = f"{task.group(1).strip()}\n{rules.group(1).strip()}"
        sections.append(f"{condition}:\n{prompt}")

    output_contract = shared["output_contract"].replace(
        "one string per condition", f"one key-value pair per condition"
    )
    system_prompt = (
        f"{shared['instructions']}\n\n"
        + "\n\n".join(sections)
        + "\n\n[OUTPUT CONDITION NAMES]\n"
        + ", ".join(conditions)
        + f"\n\n{output_contract}"
    )
    return dataset, system_prompt


def case_id(value):
    if pd.isna(value):
        return ""
    text = str(value).strip()
    try:
        numeric = float(text)
        if numeric.is_integer():
            return str(int(numeric))
    except ValueError:
        pass
    return text


def clean_cell(value):
    if pd.isna(value):
        return None
    if isinstance(value, str):
        return " ".join(value.replace("_x000D_", " ").split())
    return value


def validate_cases(data):
    ids = data["CaseID"].map(case_id)
    if ids.eq("").any():
        raise ValueError("Input workbook contains a blank CaseID.")
    duplicates = ids[ids.duplicated(keep=False)].unique()
    drop = []
    for key in duplicates:
        group = data.loc[ids == key]
        rows = [tuple(clean_cell(v) for v in row)
                for row in group.itertuples(index=False, name=None)]
        if any(row != rows[0] for row in rows[1:]):
            raise ValueError(f"Conflicting rows share CaseID {key}.")
        drop.extend(group.index[1:])
    if drop:
        print(f"Counting {len(drop)} formatting-equivalent duplicate row(s) once.")
        data = data.drop(index=drop).reset_index(drop=True)
    return data


def sort_cases(data):
    def key(value):
        text = case_id(value)
        try:
            return (0, float(text))
        except ValueError:
            return (1, text.casefold())

    return data.assign(_sort=data["CaseID"].map(key)).sort_values(
        "_sort", kind="stable"
    ).drop(columns="_sort")


def output_path(folder, dataset, cases):
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    model = re.sub(r"[^A-Za-z0-9._-]", "_", scoring.OLLAMA_MODEL_NAME)
    results_folder = folder / "results"
    results_folder.mkdir(exist_ok=True)
    path = results_folder / (
        f"confusion_metrics_{dataset}_Ollama_{model}_"
        f"{cases}cases_{stamp}.xlsx"
    )
    if path.exists():
        raise FileExistsError(f"Refusing to overwrite {path}.")
    return path


def validate_output_path(value, source):
    path = Path(value).expanduser().resolve()
    if path == source:
        raise ValueError("Output path must not be the input workbook.")
    if path.suffix.lower() != ".xlsx":
        raise ValueError("Output path must have an .xlsx extension.")
    if not path.parent.is_dir():
        raise FileNotFoundError(f"Output directory does not exist: {path.parent}")
    if path.exists():
        raise FileExistsError(f"Refusing to overwrite existing file: {path}")
    return path


def render_metrics(worksheet, *args, **kwargs):
    """Render matrix metrics using the original runner's undefined-rate behavior."""
    scoring.compute_metrics_and_render_tab(worksheet, *args, **kwargs)


def main(expected_dataset=None):
    parser = argparse.ArgumentParser(
        description="Score feline-thorax or canine-abdomen cases using Ollama."
    )
    parser.add_argument("--file", required=True, help="Local Gold Standard workbook.")
    parser.add_argument("--cases", type=int, help="Cases to score (default: 2).")
    parser.add_argument(
        "--output",
        help="Output workbook path; defaults to a timestamped file in results/.",
    )
    parser.add_argument("--resume", help="Resume a local scoring checkpoint.")
    args = parser.parse_args()
    if args.cases is not None and args.cases < 1:
        parser.error("--cases must be at least 1.")
    if args.resume and args.output:
        parser.error("--output cannot be used together with --resume.")

    source = Path(args.file).expanduser().resolve()
    if not source.is_file():
        raise FileNotFoundError(f"Input workbook not found: {source}")
    folder = Path(__file__).resolve().parent
    data = pd.read_excel(source, engine="openpyxl")
    required = {
        "CaseID", *scoring.ORIGINAL_REPORT_COLUMNS,
        *scoring.EXISTING_AI_REPORT_COLUMNS,
    }
    missing = required - set(data.columns)
    if missing:
        raise ValueError("Missing workbook columns: " + ", ".join(sorted(missing)))
    data = validate_cases(data)
    if len(data.columns) <= CONDITIONS_START:
        raise ValueError("No condition columns found after the first 8 columns.")
    conditions = [str(c).strip() for c in data.columns[CONDITIONS_START:]]
    if any(not c for c in conditions) or len(set(conditions)) != len(conditions):
        raise ValueError("Condition column names must be non-empty and unique.")

    dataset, prompt = load_prompts(folder, conditions)
    if expected_dataset is not None and dataset != expected_dataset:
        raise ValueError(
            f"This runner expects {expected_dataset}, but the workbook "
            f"contains {dataset} conditions."
        )
    prompt_hash = hashlib.sha256(prompt.encode("utf-8")).hexdigest()
    source_hash = scoring.calculate_file_sha256(source)
    model = scoring.OLLAMA_MODEL_NAME
    meta = {
        "LLM_Provider": "ollama",
        "LLM_Model": model,
        "LLM_Endpoint": scoring.OLLAMA_BASE_URL,
        "LLM_Prompt_Version": VERSION,
        "LLM_Prompt_SHA256": prompt_hash,
        "LLM_Source_SHA256": source_hash,
        "LLM_Report_Sections": "Findings; Conclusions",
        "LLM_Temperature": 0.0,
        "LLM_Max_Output_Tokens": 512,
        "LLM_Thinking_Level": "N/A",
    }
    prefixes = list(SOURCES)
    predictions = [f"{p}{c}" for p in prefixes for c in conditions]
    ordered = sort_cases(data)
    if args.resume:
        path = Path(args.resume).expanduser().resolve()
        if path == source or not path.is_file():
            raise ValueError("Resume must reference an existing checkpoint.")
        book = openpyxl.load_workbook(path, read_only=True)
        try:
            if {"Matrix_1_Radiologist", "Matrix_2_Your_LLM"} & set(book.sheetnames):
                raise ValueError("Checkpoint is already finalized.")
            if "Scored_Data_Rows" not in book.sheetnames:
                raise ValueError("Checkpoint is missing Scored_Data_Rows.")
        finally:
            book.close()
        scored = pd.read_excel(path, sheet_name="Scored_Data_Rows",
                               keep_default_na=False)
        required_checkpoint = {
            "CaseID", *conditions, *predictions, *meta,
            "LLM_Resolved_Model", "LLM_Cases_Requested",
            "LLM_Run_Timestamp_UTC", "Scoring_Status",
        }
        missing = required_checkpoint - set(scored.columns)
        if missing:
            raise ValueError("Checkpoint missing: " + ", ".join(sorted(missing)))
        n = int(scored["LLM_Cases_Requested"].iloc[0])
        if args.cases is not None and args.cases != n:
            raise ValueError(f"--cases must match checkpoint size ({n}).")
        for col, value in meta.items():
            if scored[col].isna().any() or not scored[col].eq(value).all():
                raise ValueError(f"Checkpoint {col} does not match this run.")
        if scored["CaseID"].map(case_id).duplicated().any():
            raise ValueError("Checkpoint contains duplicate CaseIDs.")
        if not scored["Scoring_Status"].isin({"pending", "complete"}).all():
            raise ValueError("Checkpoint has invalid scoring status.")
        ids = scored["CaseID"].map(case_id).tolist()
        indexed = ordered.assign(_id=ordered["CaseID"].map(case_id))
        cases = indexed[indexed["_id"].isin(ids)].drop(columns="_id")
        cases = sort_cases(cases)
        if cases["CaseID"].map(case_id).tolist() != ids:
            raise ValueError("Checkpoint CaseIDs do not match the input.")
        for _, row in scored[scored["Scoring_Status"] == "complete"].iterrows():
            if any(scoring.normalize_label(row[p]) is None for p in predictions):
                raise ValueError("Completed checkpoint case has invalid labels.")
    else:
        n = args.cases or scoring.TEST_CASE_LIMIT
        cases = ordered.head(n).copy()
        if len(cases) != n:
            raise ValueError(f"Requested {n} cases; found {len(cases)}.")
        scored = cases[["CaseID", *conditions]].copy()
        for column in predictions:
            scored[column] = None
        scored["Scoring_Status"] = "pending"
        for column, value in meta.items():
            scored[column] = value
        scored["LLM_Resolved_Model"] = ""
        scored["LLM_Cases_Requested"] = n
        scored["LLM_Run_Timestamp_UTC"] = datetime.now(
            timezone.utc
        ).isoformat(timespec="seconds")
        path = (
            validate_output_path(args.output, source)
            if args.output
            else output_path(folder, dataset, n)
        )
        scoring.save_scored_checkpoint(scored, path)

    resolved = {
        name for values in scored["LLM_Resolved_Model"].dropna()
        for name in str(values).split("; ") if name
    }
    row_by_id = {
        case_id(value): index for index, value in scored["CaseID"].items()
    }
    for _, case in cases.iterrows():
        row = row_by_id[case_id(case["CaseID"])]
        if scored.at[row, "Scoring_Status"] == "complete":
            continue
        try:
            for prefix, report_columns in SOURCES.items():
                labels, model_used = scoring.execute_clinical_evaluation_loop(
                    model, prompt,
                    scoring.combine_report_sections(case, report_columns),
                    expected_label_count=len(conditions),
                    expected_conditions=conditions,
                )
                if "cardiomegaly" in conditions:
                    labels = scoring.enforce_generalized_cardiomegaly_consistency(
                        labels, conditions
                    )
                for condition, label in zip(conditions, labels):
                    scored.at[row, f"{prefix}{condition}"] = label
                resolved.add(model_used)
        except Exception as error:
            scoring.save_scored_checkpoint(scored, path)
            raise RuntimeError(
                f"Scoring stopped. Resume with --file \"{source}\" "
                f"--resume \"{path}\"."
            ) from error
        scored["LLM_Resolved_Model"] = "; ".join(sorted(resolved))
        scored.at[row, "Scoring_Status"] = "complete"
        scoring.save_scored_checkpoint(scored, path)

    book = openpyxl.load_workbook(path)
    human_cols = [f"{prefixes[0]}{c}" for c in conditions]
    reference = scored[["CaseID", *human_cols]].rename(
        columns=dict(zip(human_cols, conditions))
    )
    render_metrics(
        book.create_sheet("Matrix_1_Radiologist"), reference, scored,
        conditions, prefixes[1], reference_is_gold_standard=False,
    )
    render_metrics(
        book.create_sheet("Matrix_2_Your_LLM"), cases, scored,
        conditions, prefixes[0], reference_is_gold_standard=True,
    )
    book.save(path)
    book.close()
    print(f"Completed {len(cases)} case(s): {path}")


if __name__ == "__main__":
    main()
