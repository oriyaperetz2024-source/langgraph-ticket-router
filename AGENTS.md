# Repository Guidelines

## Output Scope

This project generates only Python code for Google Colab. Write generated examples as Python cells that users can paste into a Colab notebook and run in order. Put setup before imports, then define and run the example.

## Project Structure & Module Organization

Keep LangGraph examples small and self-contained. Use descriptive `snake_case` names such as `conditional_routing`. If an example needs fixtures or other assets, group them with the example and explain how to make them available in Colab. Put contributor-side automated tests in `tests/`.

## Running Examples in Colab

Document each example's dependencies and required secrets. Include any dependency setup in the first cell and use paths that work in the notebook runtime. Verify the example by selecting **Runtime → Run all** in a fresh Colab runtime.

## Coding Style & Naming Conventions

Use four spaces for indentation, `snake_case` for modules and functions, and `PascalCase` for classes. Give graph nodes names that describe what they do. Keep graph definitions separate from the cell that supplies sample inputs and invokes the graph. Use the project's formatter and linter if those tools are added.

## Testing Guidelines

Check that each new or changed example produces the expected output in Colab. Use Python's `unittest` for contributor-side checks and name test files `test_<example>.py`. Once `tests/` exists, run `python -m unittest discover -s tests`. Cover the main graph path and any changed routing branches. Stub external model calls to keep tests deterministic and runnable without API credentials.

## Commit & Pull Request Guidelines

Use short, imperative commit subjects, such as `Add conditional routing example`. In a pull request, explain what changed, name the example affected, and include the Colab verification results. Link a related issue when one exists.

## Configuration & Secrets

Read API keys from Colab Secrets and document the required secret names. Keep credentials out of source cells, cell output, and version control.
