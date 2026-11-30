"""Generate the standalone Colab notebook from the reviewed Python sources."""

import argparse
import json
from pathlib import Path
import re

ROOT = Path(__file__).resolve().parent
OUTPUT = ROOT / "stage_3_inventory_agent.ipynb"

def build_notebook():
    cells = []

    def markdown(cell_id, text):
        cells.append({
            "cell_type": "markdown", "id": cell_id, "metadata": {},
            "source": text.strip().splitlines(keepends=True),
        })

    def code(cell_id, source):
        source = source.strip() + "\n"
        compile(source, f"<{cell_id}>", "exec")
        cells.append({
            "cell_type": "code", "id": cell_id, "metadata": {},
            "execution_count": None, "outputs": [], "source": source.splitlines(keepends=True),
        })

    markdown("overview", """
# Inventory replenishment agent

This exercise uses the Stage 1 Supabase inventory database and the Stage 2 Python tools.
It simulates orders entirely inside the inventory demo. Configure the five notebook secrets
listed in the connection cell. For the database URI, copy your project's **Session pooler**
connection from the Supabase Connect panel. It uses SSL on port 5432.

Run setup and authentication, then select one scenario. Enable only the action cells
you intend to run. Reset replaces the active demo run and creates a fresh thread ID.
To continue after a restart, paste the saved ID in the selection cell and use the follow-up cell.
Use one notebook per Supabase project at a time.
""")
    lock = (ROOT / "requirements-stage-4-lock.txt").read_text(encoding="utf-8")
    pins = [line for line in lock.splitlines() if line and not line.startswith("#")]
    code("setup", "import subprocess\nimport sys\n\n"
         "subprocess.run([sys.executable, '-m', 'pip', 'install', '--quiet',\n"
         + "".join(f"    {pin!r},\n" for pin in pins)
         + "], check=True)")

    service = (ROOT / "inventory_service.py").read_text(encoding="utf-8")
    preamble, service_body = service.split("\nclass InventoryService:", 1)
    class_body, utility_body = service_body.split("\ndef _positive_rate", 1)
    rate, tools = utility_body.split("\ndef reset_scenario", 1)
    markdown("deterministic-heading", "## Types and deterministic inventory arithmetic")
    code("inventory-types", preamble + "\n\ndef _positive_rate" + rate)
    markdown("service-heading", "## Inventory service and tool definitions")
    code("inventory-service", "class InventoryService:" + class_body)
    code("inventory-tools", "def reset_scenario" + tools)

    agent = (ROOT / "inventory_agent.py").read_text(encoding="utf-8")
    agent = re.sub(r"(?m)^from inventory_service import [^\n]+\n", "", agent)
    graph, persistence = agent.split("\ndef verify_checkpoint_ledger", 1)
    markdown("graph-heading", "## Agent instructions and explicit graph")
    code("agent-graph", graph)
    markdown("persistence-heading", "## Checkpoint connection, thread identity, and message display")
    code("agent-persistence", "def verify_checkpoint_ledger" + persistence)

    source = (ROOT / "inventory_notebook_cells.py").read_text(encoding="utf-8")
    sections = re.split(r"(?m)^# %% ([a-z_]+) \| (.+)\n", source)
    if sections[0] or (len(sections) - 1) % 3:
        raise ValueError("Invalid notebook cell source markers.")
    for position in range(1, len(sections), 3):
        cell_id, title, body = sections[position:position + 3]
        markdown(cell_id + "-heading", "## " + title)
        code(cell_id, body)
    markdown("widgets-heading", """## Optional interactive inventory panel

Run the connection cell first and leave the session open. The original controls above
remain available. The panel's report includes new panel runs and the previously reported
passes. Save the report before restarting the runtime.
""")
    code("widgets-setup", "subprocess.run([sys.executable, '-m', 'pip', 'install', '--quiet', 'ipywidgets==8.1.8'], check=True)")
    code("widgets-panel", (ROOT / "inventory_widget_panel.py").read_text(encoding="utf-8"))
    return {
        "cells": cells, "metadata": {
            "colab": {"name": OUTPUT.name},
            "kernelspec": {"display_name": "Python 3", "language": "python", "name": "python3"},
            "language_info": {"name": "python", "version": "3.12"},
        },
        "nbformat": 4, "nbformat_minor": 5,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="Check the committed notebook against its sources.")
    args = parser.parse_args()
    serialized = json.dumps(build_notebook(), indent=2, ensure_ascii=False) + "\n"
    if args.check:
        if OUTPUT.read_text(encoding="utf-8") != serialized:
            parser.exit(1, "Notebook differs from its Python sources. Regenerate it.\n")
    else:
        OUTPUT.write_text(serialized, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    main()
