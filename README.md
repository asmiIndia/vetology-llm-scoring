# Vetology LLM Scoring

This project contains local Ollama runners for canine thorax, feline thorax,
and canine abdomen report cohorts. Each runner reads a locally supplied
workbook and creates scored labels, run metadata, and two comparison matrices:

- **Matrix 1:** Model labels from the radiologist report versus labels from
  the existing AI report. This measures directional agreement, not accuracy.
- **Matrix 2:** Model labels from the radiologist report versus the
  peer-agreed Gold Standard.

## Cohort runners and prompts

| Cohort | Runner | Prompt file |
|---|---|---|
| Canine thorax | [`main.py`](./main.py) | [`prompts.json`](./prompts.json) |
| Feline thorax | [`feline_thorax.py`](./feline_thorax.py) | [`prompts_feline_thorax.json`](./prompts_feline_thorax.json) |
| Canine abdomen | [`canine_abdomen.py`](./canine_abdomen.py) | [`prompt_abodomen.json`](./prompt_abodomen.json) |

The feline and canine-abdomen runners use shared instructions from
[`prompts_additional_shared.json`](./prompts_additional_shared.json).
`canine_abdomen.py` contains the shared scoring workflow; `feline_thorax.py`
selects the feline profile. The filename `prompt_abodomen.json` is intentional
for compatibility with the runner.

## Modular canine-thorax rebuild

[`rebuild/main.py`](./rebuild/main.py) is a standalone implementation of the
canine-thorax runner, with its prompt file at
[`rebuild/prompts.json`](./rebuild/prompts.json). It is an alternative; it
does not replace [`main.py`](./main.py). Run it from the repository root:

```powershell
python .\rebuild\main.py --file "<local canine thorax workbook>" --cases 2
```

All three local runners use Ollama's local API and default to `qwen3:4b` at
`http://localhost:11434`. Keep Ollama running during scoring. No hosted-model
API key is needed for these local runs.

## Setup and run

Install the Python dependencies:

```powershell
python -m pip install -r .\requirements.txt
```

Provide the relevant approved workbook locally and start with a small
validation run:

```powershell
python .\main.py --file "<local canine thorax workbook>" --cases 2
python .\feline_thorax.py --file "<local feline thorax workbook>" --cases 2
python .\canine_abdomen.py --file "<local canine abdomen workbook>" --cases 2
```

After reviewing the validation output, use `--cases 100` to score 100 cases.
The model and endpoint can optionally be overridden with `OLLAMA_MODEL` and
`OLLAMA_BASE_URL` in the process environment or a local `.env` file. Do not
commit `.env` or credentials.

Long runs save local checkpoints. Resume using the checkpoint path printed
when a run stops, with the same runner, input, model, and endpoint:

```powershell
python .\main.py --file "<local workbook>" --resume "<checkpoint path>"
```

Checkpoints and generated workbooks may contain case IDs, Gold Standard and
model labels, matrices, and run metadata. Keep all source workbooks,
checkpoints, and generated workbooks local; do not publish them.

## Other documentation

- [`prompts.md`](./prompts.md) describes prompt rules and evaluation.
- [`prompt_changelog.md`](./prompt_changelog.md) records prompt changes.
- [`PROJECT_ROADMAP.md`](./PROJECT_ROADMAP.md) tracks project activities.
- [`main_new.py`](./main_new.py) is a separate hosted Gemini/OpenAI runner;
  it was not used for the completed local Ollama cohort runs.


