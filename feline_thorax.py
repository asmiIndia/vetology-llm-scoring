"""Score the feline thorax Gold Standard workbook with local Ollama."""

from canine_abdomen import main


if __name__ == "__main__":
    main(expected_dataset="feline_thorax")
