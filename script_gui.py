"""Select and save entries for the shared translation runner."""
from __future__ import annotations

import argparse
from collections import Counter, defaultdict
import os
from pathlib import Path
import sys
import tempfile

from PyQt6 import QtCore, QtWidgets

import script


SCRIPT = Path(__file__).resolve().with_name("script.py")
PROJECT = script.absolute(script.PROJECT_DIR, SCRIPT.parent)
BASE = script.absolute(script.BASE_FILE, PROJECT)
UNCHECKED = QtCore.Qt.CheckState.Unchecked
CHECKED = QtCore.Qt.CheckState.Checked


def selection_target(op: script.Operation):
    return op.group, op.action, script.relative_path(op.source), op.entry, op.path_id, op.file_id


def selection_key(op: script.Operation):
    path = op.input_path or op.replacement
    return selection_target(op), bool(op.input_path), script.relative_path(path) if path else None


def payload_key(op: script.Operation):
    return selection_target(op), script.relative_path(op.replacement).name


def restore_selection(operations, saved):
    keys = Counter()
    legacy_payloads = Counter()
    for line, group, section, raw in saved:
        try:
            op = script.decode_entry(raw, line, group, section)
        except (SyntaxError, ValueError):
            continue
        keys[selection_key(op)] += 1
        if op.path_id and op.replacement and not op.input_path:
            legacy_payloads[payload_key(op)] += 1

    # Migrate older generated rows on a unique match of target and payload filename.
    current_payloads = Counter(payload_key(op) for op in operations if op.path_id and op.replacement)
    checked = []
    for op in operations:
        key = selection_key(op)
        if keys[key] > 0:
            keys[key] -= 1
            checked.append(True)
        elif op.input_path and op.path_id:
            payload = payload_key(op)
            checked.append(legacy_payloads[payload] == current_payloads[payload] == 1)
        else:
            checked.append(False)
    return checked


def save_manifest(path, operations):
    rows = []
    group, section = None, ""
    for op in operations:
        if op.group != group:
            rows.append(f"@ROOT: {op.group}")
            group, section = op.group, ""
        if op.section != section:
            rows.append(f"# {op.section}")
            section = op.section
        rows.append(op.raw)
    with tempfile.TemporaryDirectory(dir=path.parent) as directory:
        staged = Path(directory) / path.name
        staged.write_text("\n".join(rows) + "\n", encoding="utf-8")
        os.replace(staged, path)


class MainWindow(QtWidgets.QMainWindow):
    def __init__(self, *, base=None, selection_output=None):
        super().__init__()
        self.base = base or BASE
        self.selection_output = selection_output
        self.setWindowTitle("Config GUI")
        self.resize(1000, 700)

        central = QtWidgets.QWidget()
        self.setCentralWidget(central)
        layout = QtWidgets.QVBoxLayout(central)
        self.tree = QtWidgets.QTreeWidget()
        self.tree.setHeaderLabels(["Sections / Files"])
        layout.addWidget(self.tree)
        buttons = QtWidgets.QHBoxLayout()
        layout.addLayout(buttons)
        self.add_button(buttons, "Reload TXT", self.reload_txt)
        self.add_button(buttons, "Enable All", lambda: self.set_all(CHECKED))
        self.add_button(buttons, "Disable All", lambda: self.set_all(UNCHECKED))
        title = "Save and close" if selection_output is not None else "Generate script.py"
        self.add_button(buttons, title, self.generate_script)

        self.entries: list[tuple[QtWidgets.QTreeWidgetItem, script.Operation]] = []
        self.saved = list(script.SELECTION)
        self.reload_txt()

    def add_button(self, layout, title, action):
        button = QtWidgets.QPushButton(title)
        button.clicked.connect(action)
        layout.addWidget(button)
        return button

    def add_branch(self, parent, label):
        item = QtWidgets.QTreeWidgetItem(parent, [label])
        item.setFlags(item.flags() | QtCore.Qt.ItemFlag.ItemIsAutoTristate)
        item.setCheckState(0, UNCHECKED)
        return item

    def reload_txt(self):
        self.tree.clear()
        self.entries.clear()
        self.remap_rules = []
        try:
            operations = script.read_manifest(self.base)
        except (OSError, ValueError) as error:
            self.show_error(str(error))
            return

        roots, sections = {}, {}
        self.remap_rules = [op for op in operations if op.action == "remap-font-links"]
        for op, checked in zip(operations, restore_selection(operations, self.saved)):
            if op.action == "remap-font-links":
                continue
            if op.group not in roots:
                roots[op.group] = self.add_branch(self.tree, op.group)
            parent = roots[op.group]
            if op.section:
                key = (op.group, op.section)
                if key not in sections:
                    sections[key] = self.add_branch(parent, op.section)
                parent = sections[key]

            label = op.input_path or op.replacement or script.relative_path(op.source).name
            file_id = f", FID: {op.file_id}" if op.file_id else ""
            item = QtWidgets.QTreeWidgetItem(parent, [f"{label}  (PID: {op.path_id or '-'}{file_id})"])
            item.setToolTip(0, op.raw)
            item.setCheckState(0, CHECKED if checked else UNCHECKED)
            self.entries.append((item, op))
        self.restore_paired_imports()
        self.tree.collapseAll()

    def restore_paired_imports(self):
        targets = defaultdict(list)
        pending = []
        for item, op in self.entries:
            if op.action != "import":
                continue
            source = script.relative_path(op.source)
            targets[(source, op.entry, op.path_id)].append((item, op))
            if op.requires and item.checkState(0) == CHECKED:
                pending.append((source, op))

        while pending:
            source, op = pending.pop()
            for pid in op.requires:
                matches = targets.get((source, op.entry, pid), ())
                if len(matches) != 1:
                    continue
                item, other = matches[0]
                if op.path_id in other.requires and item.checkState(0) != CHECKED:
                    item.setCheckState(0, CHECKED)
                    pending.append((source, other))

    def set_all(self, state):
        for index in range(self.tree.topLevelItemCount()):
            self.tree.topLevelItem(index).setCheckState(0, state)

    def selection(self):
        return [op for item, op in self.entries if item.checkState(0) == CHECKED]

    def generate_script(self):
        operations = self.selection()
        if self.selection_output is not None and not operations:
            self.show_error("Seleziona almeno una voce prima di salvare.")
            return
        rows = [*operations, *self.remap_rules] if operations else []
        try:
            script.validate_import_dependencies(self.base, operations)
            script.save_selection(SCRIPT, rows)
            if self.selection_output is not None:
                save_manifest(self.selection_output, rows)
        except (OSError, ValueError) as error:
            self.show_error(str(error))
            return
        self.saved = [(op.line, op.group, op.section, op.raw) for op in rows]
        if self.selection_output is not None:
            self.close()
            return
        QtWidgets.QMessageBox.information(self, "OK", f"script.py aggiornato. Voci selezionate: {len(operations)}.")

    def show_error(self, message):
        QtWidgets.QMessageBox.critical(self, "Errore", message)


def main():
    parser = argparse.ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--base", type=Path)
    parser.add_argument("--selection-output", type=Path)
    args, qt_args = parser.parse_known_args()
    app = QtWidgets.QApplication([sys.argv[0], *qt_args])
    window = MainWindow(base=args.base, selection_output=args.selection_output)
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
