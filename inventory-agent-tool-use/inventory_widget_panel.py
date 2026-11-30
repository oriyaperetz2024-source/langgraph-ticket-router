"""Optional Colab controls. The existing notebook cells remain available."""

from html import escape
from pathlib import Path
from tempfile import NamedTemporaryFile

import ipywidgets as widgets
from google.colab import files, output as colab_output
from IPython.display import display


def inventory_panel(db, service, graph, archive, download, initial_thread="", initial_scenario="disruption"):
    names = {
        "disruption": "Supplier Disruption",
        "anomaly": "Demand Anomaly",
        "consolidation": "Order Consolidation",
        "budget": "Budget Constraint",
        "injection": "Prompt Injection",
    }
    picker = widgets.Dropdown(options=[(label, key) for key, label in names.items()], description="Scenario",
                              value=initial_scenario if initial_scenario in names else "disruption")
    prompt_view = widgets.HTML()
    confirmation = widgets.Checkbox(description="Confirm reset of the active demo run", indent=False)
    status = widgets.HTML("<p>Select a scenario, then reset or restore a thread.</p>")
    summary = widgets.HTML()
    checks_view = widgets.HTML("<p>Acceptance checks appear here after a run.</p>")
    trace = widgets.Output(layout=widgets.Layout(max_height="500px", overflow="auto", border="1px solid #cbd5e1"))
    chat_view = widgets.HTML()
    chat_status = widgets.HTML()
    date_view = widgets.HTML()
    date_status = widgets.HTML()
    receipt_status = widgets.HTML()
    receipt_view = widgets.HTML()
    thread_field = widgets.Text(description="Thread ID", value=initial_thread or "",
                                layout=widgets.Layout(width="min(100%, 680px)"))
    followup = widgets.Textarea(placeholder="Enter a follow-up question", layout=widgets.Layout(width="100%"))
    mode = widgets.Dropdown(options=[("Analysis only", "analysis"), ("Replenishment", "replenishment")],
                            description="Mode")
    clock = widgets.DatePicker(description="New date")
    session = {"thread": None, "busy": False}
    chat_history = {}

    def make_button(label, style=""):
        return widgets.Button(description=label, button_style=style, layout=widgets.Layout(width="auto"))

    reset_button = make_button("Reset Scenario", "warning")
    run_button = make_button("Run Scenario", "primary")
    download_button = make_button("Download Report")
    restore_button = make_button("Restore Conversation")
    follow_button = make_button("Send Follow-up")
    advance_button = make_button("Advance Date")
    receipt_button = make_button("Receive Due Orders")
    controls = [picker, confirmation, thread_field, followup, mode, clock, reset_button, run_button,
                download_button, restore_button, follow_button, advance_button, receipt_button]

    def say(message, target=status, *, error=False):
        role = "alert" if error else "status"
        target.value = f"<p role='{role}'>{escape(message)}</p>"

    def show_chat():
        turns = chat_history.get(session["thread"], [])
        if not turns:
            chat_view.value = "<p>Conversation messages appear here after a run or restore.</p>"
            return
        bubbles = []
        for speaker, message in turns:
            alignment = "margin-left:auto" if speaker == "User" else "margin-right:auto"
            color = "#dbeafe" if speaker == "User" else "#f1f5f9"
            bubbles.append(
                f"<div style='max-width:85%;width:fit-content;{alignment};background:{color};"
                "color:#172033;padding:10px 14px;border-radius:12px;margin-bottom:8px'>"
                f"<strong>{speaker}</strong><div style='white-space:pre-wrap;overflow-wrap:anywhere'>"
                f"{escape(message)}</div></div>"
            )
        chat_view.value = (
            "<div role='log' aria-label='Conversation history' style='padding:10px 0'>"
            + "".join(bubbles) + "</div>"
        )

    def emit(line):
        speaker, separator, message = line.partition(": ")
        if separator and speaker in {"User", "Agent"}:
            chat_history.setdefault(session["thread"], []).append((speaker, message))
            show_chat()
        else:
            trace.append_stdout(line + "\n")

    def show_date(value):
        date_view.value = f"<p><strong>Current simulated date</strong> {escape(str(value))}</p>"

    def refresh_date():
        try:
            show_date(service.list_inventory()["state"]["clock_date"])
        except InventoryError:
            date_view.value = "<p><strong>Current simulated date</strong> Unavailable</p>"

    def table_rows():
        for key, label in names.items():
            runs = [entry for entry in archive if entry["scenario"] == key and entry["kind"] == "scenario"]
            yield label, len(runs), runs[-1]["status"] if runs else "No panel run"

    def refresh_summary():
        rows = "".join(
            f"<tr><th scope='row' style='text-align:left'>{escape(label)}</th>"
            f"<td>Passed (user reported)</td><td>{count}</td><td>{escape(result)}</td></tr>"
            for label, count, result in table_rows()
        )
        summary.value = (
            "<h3>Scenario summary</h3><table><thead><tr><th>Scenario</th><th>Prior Colab result</th>"
            f"<th>Panel runs</th><th>Latest panel result</th></tr></thead><tbody>{rows}</tbody></table>"
        )

    def show_checks(checks):
        if checks:
            items = "".join(
                f"<li><strong>{'PASS' if passed else 'CHECK'}</strong> — {escape(name)}</li>"
                for name, passed in checks.items()
            )
            checks_view.value = f"<h3>Acceptance checks</h3><ul>{items}</ul>"
        else:
            checks_view.value = "<p>No acceptance checks recorded for this panel run.</p>"

    def select_scenario(_=None):
        _, original = SCENARIO_PROMPTS[picker.value]
        prompt_view.value = (
            "<h3>Original scenario prompt</h3>"
            f"<p style='white-space:pre-wrap;margin-top:0'>{escape(original)}</p>"
        )
        confirmation.value = False
        session["thread"] = None
        show_chat()
        chat_status.value = ""
        show_checks({})
        say("Reset or restore a thread for the selected scenario.")

    def bind(button, action, target=status):
        def clicked(_):
            if session["busy"]:
                return
            session["busy"] = True
            for control in controls:
                control.disabled = True
            try:
                action()
            except InventoryError as error:
                say(str(error), target, error=True)
            except Exception:
                say("The operation stopped. If it could write data, inspect the current inventory before retrying.",
                    target, error=True)
            finally:
                session["busy"] = False
                for control in controls:
                    control.disabled = False
                refresh_summary()

        button.on_click(clicked)

    def active_state():
        state = service.list_inventory()["state"]
        show_date(state["clock_date"])
        if state["scenario"] != picker.value:
            raise InventoryError("The selected scenario differs from the active run. Select the active scenario or explicitly reset.")
        return state

    def current_thread():
        if not session["thread"]:
            raise InventoryError("Reset the selected scenario or restore a saved conversation first.")
        thread_config(session["thread"], active_state()["run_id"])
        return session["thread"]

    def reset():
        if not confirmation.value:
            raise InventoryError("Check the reset confirmation first. Reset replaces the active demo run.")
        confirmation.value = False
        session["thread"] = None
        try:
            with db.transaction():
                row = db.execute("SELECT inventory.reset_demo(%s) AS run_id", (picker.value,)).fetchone()
        except Exception:
            raise InventoryError("Reset may have completed. Inspect the current inventory before retrying.") from None
        session["thread"] = new_thread_id(row["run_id"])
        thread_field.value = session["thread"]
        trace.outputs = ()
        show_chat()
        chat_status.value = ""
        refresh_date()
        show_checks({})
        say("Scenario reset. A fresh thread is ready. Save its ID if you plan to reconnect.")

    def restore():
        active = active_state()
        identifier = thread_field.value.strip()
        thread_config(identifier, active["run_id"])
        messages = restored_messages(graph, service, identifier)
        if not messages:
            raise InventoryError("No conversation was found for that thread ID.")
        session["thread"] = identifier
        chat_history[identifier] = []
        trace.outputs = ()
        for message in messages:
            show_message(message, emit)
        prior = next((entry for entry in reversed(archive)
                      if entry["thread_id"] == identifier and entry.get("checks")), None)
        show_checks(prior["checks"] if prior else {})
        say(f"Restored {len(messages)} conversation messages.", chat_status)

    def execute_turn(is_followup=False):
        identifier = current_thread()
        selected_mode, question = (mode.value, followup.value.strip()) if is_followup else SCENARIO_PROMPTS[picker.value]
        if not question:
            raise InventoryError("Enter a follow-up question.")
        if not is_followup and restored_messages(graph, service, identifier):
            raise InventoryError("Run Scenario requires a fresh thread. Use follow-up to continue this conversation.")
        target = chat_status if is_followup else status
        say("Agent is working… Keep the notebook connected.", target)
        if not is_followup:
            trace.outputs = ()
            show_checks({})
        log = []

        def display_step(line):
            log.append(line)
            emit(line)

        entry = {"scenario": picker.value, "thread_id": identifier,
                 "kind": "follow-up" if is_followup else "scenario", "trace": log, "checks": {}}
        try:
            state = run_turn(graph, service, identifier, question, mode=selected_mode, emit=display_step)
            if is_followup:
                entry["status"] = "Completed"
            else:
                entry["checks"] = scenario_checks(service, picker.value, state.values["messages"])
                show_checks(entry["checks"])
                entry["status"] = "Pass" if entry["checks"] and all(entry["checks"].values()) else "Review checks"
        except Exception:
            entry["status"] = "Interrupted — review trace and existing orders"
            raise
        finally:
            archive.append(entry)
        if is_followup:
            followup.value = ""
        say(f"{'Follow-up' if is_followup else 'Scenario'} result — {entry['status']}.", target)

    def advance():
        state = active_state()
        chosen = clock.value
        if chosen is None or chosen <= date.fromisoformat(state["clock_date"]):
            raise InventoryError("Choose a date later than the current simulated date.")
        try:
            with db.transaction():
                row = db.execute("SELECT inventory.advance_clock(%s, %s) AS clock_date",
                                 (state["run_id"], chosen)).fetchone()
        except Exception:
            raise InventoryError("Clock update may have completed. Inspect the current inventory before retrying.") from None
        show_date(row["clock_date"])
        say(f"Simulated date advanced to {row['clock_date']}.", date_status)

    def receive():
        before = service.list_inventory()
        state = before["state"]
        show_date(state["clock_date"])
        if state["scenario"] != picker.value:
            raise InventoryError("Select the active scenario before receiving orders.")
        try:
            received = receive_due(service)
        except InventoryError:
            raise InventoryError("Receipt may have partly completed. Inspect current orders before retrying.") from None
        emit("Received orders: " + json.dumps(received, indent=2))
        if not received:
            say("No due orders to receive.", receipt_status)
            return
        try:
            after = service.list_inventory()
        except InventoryError:
            raise InventoryError("Receipt completed, but the updated stock could not be loaded.") from None
        if after["state"]["run_id"] != state["run_id"]:
            raise InventoryError("Receipt completed, but the active run changed before stock could be compared.")
        show_date(after["state"]["clock_date"])
        before_stock = {row["sku"]: row for row in before["products"]}
        after_stock = {row["sku"]: row for row in after["products"]}
        received_orders = {order["id"]: order for order in received}
        totals = {}
        for order in after["orders"]:
            if order["id"] not in received_orders:
                continue
            for line in order["lines"]:
                quantity, statuses = totals.setdefault(line["sku"], (0, set()))
                totals[line["sku"]] = (quantity + line["quantity"], statuses | {order["status"]})
        rows = []
        for sku, (quantity, statuses) in sorted(totals.items()):
            product = after_stock[sku]
            cells = (product["name"], quantity, before_stock[sku]["on_hand"],
                     product["on_hand"], ", ".join(sorted(statuses)))
            rows.append("<tr>" + "".join(f"<td>{escape(str(cell))}</td>" for cell in cells) + "</tr>")
        if not rows:
            raise InventoryError("Receipt completed, but the received order lines could not be loaded.")
        receipt_view.value = (
            "<h4>Received stock</h4><table><thead><tr><th>Product</th><th>Quantity received</th>"
            "<th>Stock before</th><th>Stock after</th><th>Order status</th></tr></thead>"
            "<tbody>" + "".join(rows) + "</tbody></table>"
        )
        say(f"Received {len(received)} due simulated orders.", receipt_status)

    def export():
        report = ["Inventory exercise report", "", "Scenario | Prior Colab result | Panel runs | Latest panel result"]
        report.extend(f"{label} | Passed (user reported) | {count} | {result}"
                      for label, count, result in table_rows())
        for entry in archive:
            report.extend(["", f"{names[entry['scenario']]} — {entry['kind']} — {entry['status']}",
                           f"Thread: {entry['thread_id']}"])
            report.extend(f"{'PASS' if passed else 'CHECK'} — {label}" for label, passed in entry["checks"].items())
            report.extend(entry["trace"])
        with NamedTemporaryFile(prefix="inventory-report-", suffix=".txt", mode="w",
                                encoding="utf-8", delete=False) as handle:
            handle.write("\n".join(report) + "\n")
        download(str(Path(handle.name)))
        say("Report prepared. Panel runs are recorded separately from previously reported passes.")

    picker.observe(select_scenario, names="value")
    bind(reset_button, reset)
    bind(run_button, execute_turn)
    bind(download_button, export)
    bind(restore_button, restore, chat_status)
    bind(follow_button, lambda: execute_turn(is_followup=True), chat_status)
    bind(advance_button, advance, date_status)
    bind(receipt_button, receive, receipt_status)
    select_scenario()
    refresh_summary()
    refresh_date()

    def row(*items):
        return widgets.HBox(items, layout=widgets.Layout(flex_flow="row wrap"))

    return widgets.VBox([
        picker, date_view, prompt_view, confirmation, row(reset_button, run_button, download_button), status,
        summary, checks_view,
        widgets.HTML("<h3>Restore or continue a conversation</h3>"), row(thread_field, restore_button),
        followup, row(mode, follow_button), chat_status, chat_view,
        widgets.HTML("<h3>Tool calls and results</h3>"), trace,
        widgets.HTML("<h3>Simulated date and receipts</h3>"), row(clock, advance_button), date_status,
        receipt_button, receipt_status, receipt_view,
    ], layout=widgets.Layout(width="100%"))


colab_output.enable_custom_widget_manager()
if "inventory_widget_panel" in globals():
    inventory_widget_panel.close()
if "inventory_widget_archive" not in globals():
    inventory_widget_archive = []
inventory_widget_panel = inventory_panel(
    db, service, graph, inventory_widget_archive, files.download, globals().get("thread_id"),
    globals().get("SCENARIO", "disruption"),
)
display(inventory_widget_panel)
