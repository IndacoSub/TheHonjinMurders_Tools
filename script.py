"""Build a translation from script_base.txt using NewerUAFGJ. Requires Python 3.10+."""
from __future__ import annotations

import argparse
import ast
import filecmp
import json
import math
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from collections import Counter
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath

try:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
except AttributeError:
    pass

# Paths are relative to this project. GAME_DIR is the Unity *_Data directory
# or the root of an extracted copy with the same relative paths.
PROJECT_DIR = "."
BASE_FILE = "script_base.txt"
RUN_ALL_BY_DEFAULT = False
GAME_DIR = "F:\SteamLibrary\steamapps\common\game-g15\game-g15\game-g15_Data"
NEWERUAFGJ = "C:/Users/Volca/Documents/GitHub/NewUAFGJ/NewUAFGJ/bin/Release/net10.0/NewUAFGJ.exe"  # .exe, published Linux executable, or .dll via dotnet
CLASSDATA_TPK = "classdata.tpk"

INSTALL_TO_GAME = True
ENABLE_COMPRESSION = True
NEEDS_DLL_PATCHES = False
NEEDS_FRH = False
SAME_SOURCE_DELAY_SECONDS = 0.0
MAX_WORKERS = 1

DLL_TO_PATCH = "Managed/Assembly-CSharp.dll"
DLL_OG_BACKUP = "Managed/Assembly-CSharp.dll.ORIGINAL"
PATCHED_DLL = "Managed/Assembly-CSharp.ENGLISHONLY.dll"
FONT_REMAPPER = "C:/Users/Volca/Documents/GitHub/FontReplacementHunter/bin/Release/net10.0/FontReplacementHunter.exe"
BUNDLE_COMPRESSOR = "C:/Users/Volca/Documents/GitHub/UnityBundleCompressor/UnityBundleCompressor/bin/Release/net8.0/UnityBundleCompressor.exe"
DLL_PATCHER = "C:/Users/Volca/Documents/GitHub/UnityDLLPatcher/DllPatcher/bin/Release/net10.0/DllPatcher.exe"
GUI_RUNNER_ENV = "NEWUAFGJ_GUI_RUNNER"

# === AUTOGEN START ===
SELECTION = (

)
# === AUTOGEN END ===

OPTIONS = {
    "raw": "--raw",
    "downscale": "--downscale",
    "resize-atlas": "--resize-atlas",
    "sync-atlas-materials": "--sync-atlas-materials",
}

PAYLOAD_SUFFIXES = {"txt": ".txt", "png": ".png", "mov": ".mp4", "fn": ""}
ROW_TAGS = {"ga", "pid", "fid", "kind", "tree", "opts", "frh", "entry", "requires", "input", *PAYLOAD_SUFFIXES}
GROUP_ALIASES = {
    "lua files": "text", "in-engine": "layouts", "monobehaviours": "layouts",
    "menu": "layouts", "graphics": "images", "font": "fonts", "font textures": "fonts",
    "video": "videos", "video - for testing purposes only": "videos",
    "font links": "font-links",
}


@dataclass(frozen=True)
class Operation:
    line: int
    group: str
    section: str
    source: str
    replacement: str
    path_id: str
    action: str
    options: tuple[str, ...]
    type_tree: str
    file_id: str = ""
    raw: str = ""
    entry: str = ""
    requires: tuple[str, ...] = ()
    input_path: str = ""


@dataclass(frozen=True)
class Settings:
    base: Path
    project: Path
    game: Path | None
    tool: Path
    output: Path
    install: bool
    dry_run: bool
    source: str | None
    only_group: str | None
    max_workers: int = MAX_WORKERS
    same_source_delay: float = SAME_SOURCE_DELAY_SECONDS
    type_tree_roots: tuple[Path, ...] = ()
    profile: bool = False


def relative_path(value: str) -> Path:
    parts = PureWindowsPath(value)
    if not value or parts.anchor or ".." in parts.parts or ":" in value or not parts.parts:
        raise ValueError(f"Percorso relativo non valido: {value!r}")
    return Path(*parts.parts)


def under(root: Path, value: str) -> Path:
    path = root / relative_path(value)
    if not path.resolve().is_relative_to(root.resolve()):
        raise ValueError(f"Il percorso esce da {root}: {value}")
    return path


def decode_entry(raw: str, line: int, group: str, section: str) -> Operation:
    expression = ast.parse(raw.strip().removesuffix(","), mode="eval").body
    if not isinstance(expression, ast.List):
        raise ValueError("La riga deve essere una lista [ga(...), ...].")
    tags = {}
    for call in expression.elts:
        if (not isinstance(call, ast.Call) or not isinstance(call.func, ast.Name)
                or len(call.args) != 1 or call.keywords or not isinstance(call.args[0], ast.Constant)):
            raise ValueError('Ogni campo deve avere un solo valore letterale, ad esempio pid("123").')
        name, value = call.func.id, call.args[0].value
        if (name not in ROW_TAGS or name in tags
                or not (isinstance(value, str) or (name in {"pid", "fid"} and type(value) is int))):
            raise ValueError(f"Campo sconosciuto, duplicato o non valido: {name}.")
        tags[name] = str(value)

    source = tags.get("ga", "")
    relative_path(source)
    file_id = tags.get("fid", "").strip()
    if file_id not in ("-", "0", ""):
        raise ValueError(f"FileID {file_id!r} non supportato. NewerUAFGJ accetta 0 oppure -.")

    # Operazione speciale: la DLL viene elaborata dal programma DllPatcher,
    # non da NewerUAFGJ. Deve contenere esclusivamente ga(...) e kind(...).
    if tags.get("kind") == "DLL_PATCH":
        if set(tags) != {"ga", "kind"}:
            raise ValueError("DLL_PATCH richiede soltanto ga(\"Managed/Assembly-CSharp.dll\") e kind(\"DLL_PATCH\").")
        if relative_path(source) != relative_path(DLL_TO_PATCH):
            raise ValueError(f"DLL_PATCH può agire soltanto su {DLL_TO_PATCH}.")
        return Operation(line, group, section, source, "", "", "dll-patch", (), "", "", raw)

    key = [name for name in PAYLOAD_SUFFIXES if name in tags]
    path_id = tags.get("pid", "").strip()
    path_id = "" if path_id == "-" else path_id
    opts = tuple(tags.get("opts", "").split())
    tree = tags.get("tree", "")
    entry = tags.get("entry", "")
    input_path = tags.get("input", "")
    replacement = ""
    if "frh" in tags:
        action = "remap-font-links"
        path_id = tags["frh"]
        if not path_id.split() or key or tags.get("pid") or file_id or tree or opts or entry:
            raise ValueError("frh richiede soltanto ga e i PathID delle importazioni associate.")
    else:
        action = "import"
        if len(key) != 1 or not tags[key[0]]:
            raise ValueError(f"Indica un solo file di ricambio con txt, png, fn oppure mov: {key}.")
        name = key[0]
        replacement = tags[name]
        suffix = PAYLOAD_SUFFIXES[name]
        if suffix and not replacement.lower().endswith(suffix):
            replacement += suffix
        relative_path(replacement)
        if name == "fn" and not opts:
            opts = ("raw",)
        if len(path_id.split()) > 1:
            raise ValueError("Ogni importazione accetta un solo PathID.")

    if "input" in tags:
        if action != "import":
            raise ValueError("input è disponibile per le importazioni.")
        relative_path(input_path)

    ids = [int(number) for number in path_id.split()]
    requires = [int(number) for number in tags.get("requires", "").split()]
    if any(not (-(2**63) <= value < 2**63) for value in (*ids, *requires)):
        raise ValueError("PathID fuori dall'intervallo a 64 bit.")
    if "requires" in tags:
        if action != "import" or not ids or not requires:
            raise ValueError("requires richiede un'importazione con PathID esplicito e almeno un PathID associato.")
        if len(set(requires)) != len(requires) or ids[0] in requires:
            raise ValueError("I PathID in requires devono essere distinti tra loro e dal PathID dell'importazione.")
    if tree and tree != "@classdata":
        relative_path(tree.removeprefix("@game/"))
    if any(flag not in OPTIONS for flag in opts) or len(set(opts)) != len(opts):
        raise ValueError("Opzioni sconosciute o duplicate.")
    if "sync-atlas-materials" in opts and "resize-atlas" not in opts:
        raise ValueError("sync-atlas-materials richiede resize-atlas.")
    if "downscale" in opts and "resize-atlas" in opts:
        raise ValueError("downscale e resize-atlas sono incompatibili.")
    if "raw" in opts and (len(opts) > 1 or tree):
        raise ValueError("raw richiede un'importazione senza altre opzioni o TypeTree.")

    return Operation(line, group, section, source, replacement,
                     " ".join(str(value) for value in ids), action, opts, tree, file_id, raw, entry,
                     tuple(str(value) for value in requires), input_path)


def read_manifest(path: Path) -> list[Operation]:
    operations = []
    group, section = "Default", ""
    pending = []
    for number, raw in enumerate(path.read_text(encoding="utf-8-sig").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("//"):
            continue
        if not pending:
            if line.startswith("@ROOT:"):
                group, section = line.removeprefix("@ROOT:").strip(), ""
                continue
            if line.startswith("#"):
                section = line[1:].strip()
                continue
            if line.startswith(("_", "-")):
                continue
            start = number
        pending.append(line)
        entry = "\n".join(pending)
        try:
            operations.append(decode_entry(entry, start, group, section))
        except SyntaxError as error:
            if error.msg.startswith(("'[' was never closed", "'(' was never closed")):
                continue
            raise ValueError(f"{path}:{start}: {error.msg}") from error
        except ValueError as error:
            raise ValueError(f"{path}:{start}: {error}") from error
        pending.clear()
    if pending:
        raise ValueError(f"{path}:{start}: Riga incompleta.")
    return operations


def save_selection(path: Path, operations: list[Operation]):
    with path.open(encoding="utf-8", newline="") as stream:
        content = stream.read()
    newline = "\r\n" if "\r\n" in content else "\n"
    start, end = ("# === AUTOGEN START ===", "# === AUTOGEN END ===")
    lines = content.splitlines(keepends=True)
    starts = [index for index, line in enumerate(lines) if line.rstrip("\r\n") == start]
    ends = [index for index, line in enumerate(lines) if line.rstrip("\r\n") == end]
    if len(starts) != 1 or len(ends) != 1 or starts[0] >= ends[0]:
        raise ValueError(f"Marcatori AUTOGEN mancanti o non validi in {path}.")
    selection = ["SELECTION = (", *(f"    {(op.line, op.group, op.section, op.raw)!r},"
                                  for op in operations), ")", ""]
    updated = "".join(lines[:starts[0] + 1]) + newline.join(selection) + "".join(lines[ends[0]:])
    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        staged = Path(tmp) / path.name
        with staged.open("w", encoding="utf-8", newline="") as stream:
            stream.write(updated)
        shutil.copymode(path, staged)
        os.replace(staged, path)


def generated_operations() -> list[Operation]:
    if not SELECTION:
        raise ValueError("Seleziona le voci nella GUI e premi Generate script.py, oppure usa --all.")
    return [decode_entry(raw, line, group, section) for line, group, section, raw in SELECTION]


def absolute(path: str, root: Path) -> Path:
    return (root / Path(path).expanduser()).resolve()


def settings(args: list[str] | None = None) -> tuple[Settings, bool]:
    root = Path(__file__).resolve().parent
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--base", default=BASE_FILE)
    all_by_default = RUN_ALL_BY_DEFAULT and not os.environ.get(GUI_RUNNER_ENV)
    parser.add_argument("--all", action="store_true", default=all_by_default,
                        help="Usa tutte le righe attive del manifest configurato.")
    parser.add_argument("--project-dir", default=PROJECT_DIR)
    parser.add_argument("--game-dir", default=GAME_DIR)
    parser.add_argument("--tool", default=NEWERUAFGJ)
    parser.add_argument("--output-dir", help="Directory che conterrà before e after.")
    parser.add_argument("--install", action=argparse.BooleanOptionalAction, default=INSTALL_TO_GAME)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--only-source", help="Esegui solo le righe per questo percorso di gioco.")
    parser.add_argument("--only-group", help="Esegui solo le righe di questa sezione @ROOT.")
    parser.add_argument("--max-workers", type=int, default=MAX_WORKERS,
                        help="Numero massimo di sorgenti indipendenti elaborate insieme.")
    parser.add_argument("--same-source-delay", type=float, default=SAME_SOURCE_DELAY_SECONDS,
                        help="Pausa in secondi tra operazioni sullo stesso file.")
    parser.add_argument("--typetree-root", action="append", default=[],
                        help="Aggiungi una directory in cui cercare TypeTree compatibili.")
    parser.add_argument("--profile", action="store_true", help="Mostra le misure e i dettagli per sorgente.")
    args = parser.parse_args(args)
    if args.max_workers < 1:
        parser.error("--max-workers deve essere almeno 1.")
    if not math.isfinite(args.same_source_delay) or not 0 <= args.same_source_delay <= 3600:
        parser.error("--same-source-delay deve essere tra 0 e 3600 secondi.")
    project = absolute(args.project_dir, root)
    config = Settings(absolute(args.base, project), project,
                      absolute(args.game_dir, project) if args.game_dir else None,
                      absolute(args.tool, project), absolute(args.output_dir or ".", project),
                      args.install, args.dry_run, args.only_source, args.only_group,
                      args.max_workers, args.same_source_delay,
                      tuple(absolute(root, project) for root in args.typetree_root), args.profile)
    return config, args.all


def selected(config: Settings, operations: list[Operation]) -> list[Operation]:
    source = relative_path(config.source) if config.source else None
    group = config.only_group.casefold() if config.only_group else None
    return [op for op in operations
            if (group is None or group in (op.group.casefold(), GROUP_ALIASES.get(op.group.casefold())))
            and (source is None or source == relative_path(op.source))]


def command(path: Path) -> list[str]:
    if not path.is_file():
        raise FileNotFoundError(f"Programma non trovato: {path}")
    if path.suffix.lower() == ".dll":
        dotnet = shutil.which("dotnet")
        if not dotnet:
            raise FileNotFoundError("dotnet non trovato nel PATH.")
        return [dotnet, str(path)]
    return [str(path)]


def run(args: list[str], log, *, cwd: Path | None = None,
        required_output: tuple[str, ...] = ()):
    # Argument lists preserve spaces and special characters in Windows paths.
    with subprocess.Popen(args, cwd=cwd, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                          text=True, encoding="utf-8", errors="replace") as process:
        fatal = []
        captured = []
        for line in process.stdout:
            message = line.rstrip()
            captured.append(message)
            if message.startswith("[FATAL] "):
                fatal.append(message)
            else:
                log(message)
        if process.wait():
            status = f"{Path(args[0]).name} ha restituito codice {process.returncode}."
            raise RuntimeError("\n".join([*fatal, status]))
        for message in fatal:
            log(message)

    # Alcuni tool, incluso il DllPatcher fornito, intercettano le eccezioni
    # senza restituire un exit code diverso da zero. Verifichiamo quindi
    # anche i messaggi che certificano il completamento effettivo.
    missing = [marker for marker in required_output
               if not any(marker in message for message in captured)]
    if missing:
        raise RuntimeError(
            f"{Path(args[0]).name} non ha confermato il completamento. "
            f"Messaggi mancanti: {', '.join(missing)}"
        )


def recompress(path: Path, compressor: list[str], log):
    expected = {
        "FULL VALIDATION: PASSED",
        "Byte-for-byte comparison: EXACT MATCH",
        "SHA-256: MATCH",
    }

    def report(line):
        log(line)
        plain = re.sub(r"\x1b\[[0-9;]*m", "", line)
        expected.difference_update({marker for marker in expected if marker in plain})

    with tempfile.TemporaryDirectory(dir=path.parent) as tmp:
        packed = Path(tmp) / path.name
        run(compressor + ["--input", str(path), "--output", str(packed), "--compression", "lzma"], report)
        if expected or not is_unityfs(packed):
            raise RuntimeError(f"Convalida UnityBundleCompressor fallita per {path.name}.")
        os.replace(packed, path)


def replace_from(source: Path, target: Path):
    with tempfile.TemporaryDirectory(prefix=".newuafgj-", dir=target.parent) as tmp:
        staged = Path(tmp) / target.name
        shutil.copy2(source, staged)
        os.replace(staged, target)

def initialize_dll_state(game: Path, log):
    """Ripristina la DLL pulita usando il backup ORIGINAL, senza sovrascriverlo."""
    current = under(game, DLL_TO_PATCH)
    original = under(game, DLL_OG_BACKUP)
    patched = under(game, PATCHED_DLL)

    if current.is_symlink() or original.is_symlink() or patched.is_symlink():
        raise RuntimeError("I percorsi della DLL e dei relativi backup non possono essere collegamenti simbolici.")
    if not current.is_file():
        raise FileNotFoundError(f"Assembly-CSharp.dll non trovato:\n{current}")

    if not original.is_file():
        if patched.exists():
            raise RuntimeError(
                "Manca Assembly-CSharp.dll.ORIGINAL ma esiste già "
                "Assembly-CSharp.ENGLISHONLY.dll. Non creo un backup potenzialmente già patchato."
            )
        log("[DLL] ORIGINAL backup non trovato.")
        log("[DLL] Creo il backup ORIGINAL dalla DLL corrente...")
        shutil.copy2(current, original)
        log(f"[DLL] Backup ORIGINAL creato: {original}")
    else:
        log(f"[DLL] ORIGINAL backup trovato: {original}")

    if not filecmp.cmp(original, current, shallow=False):
        log("[DLL] Ripristino Assembly-CSharp.dll pulita per il patcher.")
        replace_from(original, current)


def run_dll_patcher(game: Path, patcher: list[str], patcher_path: Path,
                    after_dll: Path, log):
    """Genera la DLL English Only e la copia nello snapshot after."""
    generated = under(game, PATCHED_DLL)
    if generated.is_symlink():
        raise RuntimeError(f"Il DLL patchato non può essere un collegamento simbolico: {generated}")
    if generated.exists():
        if not generated.is_file():
            raise RuntimeError(f"Il percorso del DLL patchato non è un file: {generated}")
        # Evita di accettare per errore un output vecchio se il patcher fallisce.
        generated.unlink()

    log("[DLL] Avvio DllPatcher.exe...")
    try:
        run(
            patcher,
            log,
            cwd=patcher_path.parent,
            required_output=("Scrittura completata.", "PATCH COMPLETATA", "Getter systemData patchato"),
        )

        if not generated.is_file() or generated.stat().st_size == 0:
            raise RuntimeError(f"DllPatcher non ha creato una DLL valida: {generated}")
        with generated.open("rb") as stream:
            if stream.read(2) != b"MZ":
                raise RuntimeError(f"L'output di DllPatcher non sembra una DLL PE valida: {generated}")

        after_dll.parent.mkdir(parents=True, exist_ok=True)
        replace_from(generated, after_dll)
    except BaseException:
        generated.unlink(missing_ok=True)
        raise
    log(f"[DLL] DLL English Only inserita nello snapshot: {after_dll}")

def install(game: Path, build_dir: Path, files: list[Path]):
    lock = game / ".newuafgj-installing"
    try:
        lock.mkdir()
    except FileExistsError as error:
        raise RuntimeError(f"Installazione già in corso o interrotta. Controlla {lock}.") from error
    try:
        install_files(game, build_dir, files)
    finally:
        lock.rmdir()


def install_files(game: Path, build_dir: Path, files: list[Path]):
    before, after = build_dir / "before", build_dir / "after"
    targets = {name: under(game, str(name)) for name in files}
    filecmp.clear_cache()
    for name in files:
        current = targets[name]
        if current.is_symlink() or not filecmp.cmp(current, before / name, shallow=False):
            raise RuntimeError(f"Il file è cambiato durante la build: {current}")
    updated = []
    try:
        for name in files:
            replace_from(after / name, targets[name])
            updated.append(name)
    except BaseException:
        rollback_errors = []
        for name in reversed(updated):
            try:
                replace_from(before / name, targets[name])
            except OSError as error:
                rollback_errors.append(f"{name}: {error}")
        if rollback_errors:
            raise RuntimeError(f"Ripristino incompleto. Originali in {before}\n" + "\n".join(rollback_errors))
        raise


def validate_import_dependencies(base: Path, operations: list[Operation]) -> None:
    imports = [(op, relative_path(op.source)) for op in operations if op.action == "import"]
    keys = {(source, op.entry, op.path_id) for op, source in imports}
    errors = []
    for op, source in imports:
        missing = [pid for pid in op.requires if (source, op.entry, pid) not in keys]
        if missing:
            entry = f", voce {op.entry!r}" if op.entry else ""
            errors.append(f"{base}:{op.line} · {source}{entry} [PathID {op.path_id}] "
                          f"richiede anche i PathID {', '.join(missing)} nello stesso file serializzato.")
    if errors:
        raise ValueError("Seleziona insieme le importazioni associate.\n" + "\n".join(errors))


def build(config: Settings, operations: list[Operation], log=print) -> Path | None:
    chosen = selected(config, operations)
    dll_operations = [op for op in chosen if op.action == "dll-patch"]
    if len(dll_operations) > 1:
        raise ValueError("La selezione contiene più di una voce DLL_PATCH; deve essercene una sola.")
    if dll_operations and not NEEDS_DLL_PATCHES:
        raise ValueError("La voce DLL_PATCH è selezionata ma NEEDS_DLL_PATCHES è False.")
    dll_patch_requested = bool(dll_operations)

    requested = [op for op in chosen
                 if op.action not in {"remap-font-links", "dll-patch"}]
    ops = [op for op in requested if op.action != "copy"]
    validate_import_dependencies(config.base, ops)

    ids = {(relative_path(op.source), op.path_id) for op in ops if op.action == "import"}
    remaps = []
    if NEEDS_FRH:
        for op in operations:
            if op.action == "remap-font-links":
                name = relative_path(op.source)
                required = op.path_id.split()
                if all((name, pid) in ids for pid in required):
                    remaps.append((name, required))

    if not ops and not dll_patch_requested:
        raise ValueError("Nessuna operazione selezionata.")
    if config.game is None or not config.game.is_dir():
        raise ValueError("Imposta GAME_DIR alla directory Unity del gioco.")

    file_names = [relative_path(op.source) for op in ops]
    if dll_patch_requested:
        file_names.append(relative_path(DLL_TO_PATCH))
    files = list(dict.fromkeys(file_names))
    originals = {name: under(config.game, str(name)) for name in files}
    if len({path.resolve() for path in originals.values()}) != len(originals):
        raise ValueError("Più percorsi del manifest puntano allo stesso file del gioco.")
    if config.install and any(path.is_symlink() for path in originals.values()):
        raise ValueError("Per l'installazione, i file del gioco devono essere file effettivi.")

    jobs = []
    required_files = set(originals.values())
    for op in ops:
        replacement = under(config.project, op.replacement)
        tree = None
        if op.type_tree == "@classdata":
            tree = absolute(CLASSDATA_TPK, config.project)
        elif op.type_tree.startswith("@game/"):
            tree = under(config.game, op.type_tree.removeprefix("@game/"))
        elif op.type_tree:
            tree = under(config.project, op.type_tree)
        jobs.append((op, replacement, tree))
        required_files.add(replacement)
        if tree is not None:
            required_files.add(tree)
    missing = sorted(path for path in required_files if not path.is_file())
    if missing:
        raise FileNotFoundError("File mancanti:\n" + "\n".join(map(str, missing)))
    for root in config.type_tree_roots:
        if not root.is_dir():
            raise ValueError(f"Directory TypeTree non trovata: {root}")

    commands = command(config.tool) if any(op.action == "import" for op in ops) else []
    remapper_path = absolute(FONT_REMAPPER, config.project)
    remapper = command(remapper_path) if remaps else []
    compressor = command(absolute(BUNDLE_COMPRESSOR, config.project)) if ENABLE_COMPRESSION else []

    dll_patcher_path = None
    dll_patcher = None
    if dll_patch_requested:
        # Il sorgente C# di DllPatcher usa un percorso di gioco hardcoded.
        # Blocchiamo --game-dir alternativo, altrimenti patcherebbe un'altra installazione.
        configured_game = absolute(GAME_DIR, config.project)
        actual_game = config.game
        if os.path.normcase(str(configured_game.resolve())) != os.path.normcase(str(actual_game.resolve())):
            raise ValueError(
                "DllPatcher.exe usa un percorso di gioco hardcoded. "
                f"GAME_DIR deve essere {configured_game}, non {actual_game}."
            )
        dll_patcher_path = absolute(DLL_PATCHER, config.project)
        dll_patcher = command(dll_patcher_path)

    groups = {}
    for job in jobs:
        groups.setdefault(relative_path(job[0].source), []).append(job)
    bundles = {name for name in groups if is_unityfs(originals[name])}

    log("RIEPILOGO BUILD")
    log(f"File sorgente {len(files)} · Importazioni {len(jobs)} · Bundle UnityFS {len(bundles)}")
    log(f"Backup originali → {config.output / 'before'}")
    log(f"File elaborati → {config.output / 'after'}")
    if config.install:
        log(f"Destinazione installazione → {config.game}")
    if dll_patch_requested:
        log(f"[DLL] Verrà eseguito {dll_patcher_path} su {DLL_TO_PATCH}.")
    if config.dry_run:
        for name, batch in groups.items():
            log(f"{name} · {len(batch)} operazioni")
            for op, replacement, tree in batch:
                schema = f" [TypeTree {tree}]" if tree else ""
                file_id = f", FileID {op.file_id}" if op.file_id else ""
                log(f"  PathID {op.path_id or 'auto'}{file_id} ← {replacement}{schema}")
        for path, required in remaps:
            log(f"{path} ← FontReplacementHunter ({', '.join(required)})")
        if dll_patch_requested:
            log(f"[DLL] DllPatcher genererà {PATCHED_DLL} e lo includerà in after/{DLL_TO_PATCH}.")
        return None

    config.output.mkdir(parents=True, exist_ok=True)
    lock = config.output / ".newuafgj-building"
    try:
        lock.mkdir()
    except FileExistsError as error:
        raise RuntimeError(f"Build già in corso o interrotta. Controlla {lock}.") from error
    try:
        with tempfile.TemporaryDirectory(prefix=".build-", dir=config.output) as stage:
            apply_build(
                config, Path(stage), files, originals, groups, bundles, commands,
                remaps, remapper, remapper_path, compressor, log,
                dll_patcher=dll_patcher, dll_patcher_path=dll_patcher_path,
            )
    finally:
        lock.rmdir()
    return config.output


class BatchProgress:
    PREFIX = "[BATCH] "
    LOADING = "Bundle loading"
    APPLYING = "Applying replacements"
    PAUSE = "Same-source cooldown"
    SERIALIZING = "Asset serialization"
    WRITING = "Bundle writing"
    COMPRESSING = "Bundle compression"
    DECOMPRESSING = "Bundle decompression / LZ4 reads"
    ENCODING = "Texture encoding (including mipmaps)"
    VERIFYING = "Final validation"

    def __init__(self, log):
        self.log = log
        self.sources = {}
        self.totals = Counter()

    def __call__(self, line):
        if not line.startswith(self.PREFIX):
            self.log(line)
            return
        result = json.loads(line[len(self.PREFIX):])
        name = result["source"]
        timings = result["timings"]
        if result["operations"]:
            if name in self.sources:
                raise RuntimeError(f"Risultato batch duplicato per {name}.")
            self.sources[name] = result
        self.totals.update(timings)
        def seconds(*phases):
            return sum(timings.get(phase, 0) for phase in phases) / 1000

        status = "Verificato" if result["success"] else "Fallito"
        self.log(f"  {name} · {status} in {result['totalMs'] / 1000:.2f} s")
        self.log(f"    Caricamento {seconds(self.LOADING):.2f} s · "
                 f"Applicazione {seconds(self.APPLYING):.2f} s · Pausa {seconds(self.PAUSE):.2f} s · "
                 f"Scrittura {seconds(self.SERIALIZING, self.WRITING, self.COMPRESSING):.2f} s · "
                 f"Verifica {seconds(self.VERIFYING):.2f} s")
        if result.get("details") is not None:
            for detail in result["details"]:
                self.log(f"    {detail}")
            for stage, ms in timings.items():
                if ms:
                    self.log(f"    {stage} {ms:.2f} ms")

    def finish(self, started, failed, dll_completed):
        succeeded = sum(report["operations"] for report in self.sources.values() if report["success"])
        failures = sum(not report["success"] for report in self.sources.values())
        self.log(f"Build {time.perf_counter() - started:.2f} s · Operazioni verificate {succeeded} · "
                 f"Sorgenti elaborate {len(self.sources) + int(dll_completed)} · Fallimenti {failures or int(failed)}")
        self.log(f"  Codifica texture {self.totals[self.ENCODING] / 1000:.2f} s · "
                 f"Decompressione/letture LZ4 {self.totals[self.DECOMPRESSING] / 1000:.2f} s · "
                 f"Compressione {self.totals[self.COMPRESSING] / 1000:.2f} s · "
                 f"Verifica {self.totals[self.VERIFYING] / 1000:.2f} s")


def run_batches(config, build_dir, groups, originals, deferred, commands, report):
    sources = []
    snapshots = {path.resolve(): build_dir / "before" / name for name, path in originals.items()}
    for name, jobs in groups.items():
        operations = []
        for op, replacement, tree in jobs:
            operation = {
                "replacement": str(replacement),
                "pathId": int(op.path_id) if op.path_id else None,
                "fileId": op.file_id or None,
                "typeTreeSource": str(snapshots.get(tree.resolve(), tree)) if tree else None,
                "raw": "raw" in op.options,
                "resizeAtlas": "resize-atlas" in op.options,
                "syncAtlasMaterials": "sync-atlas-materials" in op.options,
                "entry": op.entry or None,
                "context": f"{config.base}:{op.line}\n{op.source}",
            }
            if "downscale" in op.options:
                operation["downscale"] = True
            operations.append(operation)
        sources.append({
            "name": name.as_posix(),
            "source": str(build_dir / "before" / name),
            "output": str(build_dir / "after" / name),
            "discoveryPath": str(originals[name].resolve()),
            "deferCompression": name in deferred,
            "operations": operations,
        })

    plan = build_dir / "batch.json"
    plan.write_text(json.dumps({
        "sources": sources,
        "typeTreeRoots": [str(config.game), *(str(root) for root in config.type_tree_roots)],
        "maxWorkers": config.max_workers,
        "sameSourceDelaySeconds": config.same_source_delay,
    }, ensure_ascii=False), encoding="utf-8")
    flags = ["--profile"] if config.profile else []
    try:
        run(commands + flags + ["batch", str(plan)], report)
    except RuntimeError as error:
        reasons = [item["error"] for item in report.sources.values()
                   if not item["success"] and item.get("error")]
        if reasons:
            raise RuntimeError("\n".join([*reasons, str(error)])) from error
        if len(sources) == 1 and len(sources[0]["operations"]) == 1 and not report.sources:
            operation = sources[0]["operations"][0]
            path_id = operation["pathId"] if operation["pathId"] is not None else "auto"
            raise RuntimeError(
                f"{operation['context']} [PathID {path_id}] ← {operation['replacement']}\n{error}"
            ) from error
        raise

    for source in sources:
        result = report.sources.get(source["name"])
        if (not result or not result["success"] or result["operations"] != len(source["operations"])
                or not Path(source["output"]).is_file()):
            raise RuntimeError(f"NewerUAFGJ non ha confermato tutte le importazioni per {source['name']}.")


def stage_legacy_dll(game, before, after, patcher, patcher_path, log):
    # The legacy executable reads and writes hard-coded paths. Serialize that access
    # with installs and restore the installed DLL before publishing any snapshot.
    current = under(game, DLL_TO_PATCH)
    lock = game / ".newuafgj-installing"
    try:
        lock.mkdir()
    except FileExistsError as error:
        raise RuntimeError(f"Installazione già in corso o interrotta. Controlla {lock}.") from error
    try:
        filecmp.clear_cache()
        if current.is_symlink() or not filecmp.cmp(current, before, shallow=False):
            raise RuntimeError(f"La DLL del gioco è cambiata durante la build: {current}")
        try:
            initialize_dll_state(game, log)
            run_dll_patcher(game, patcher, patcher_path, after, log)
        finally:
            filecmp.clear_cache()
            if current.is_symlink() or not current.is_file() or not filecmp.cmp(current, before, shallow=False):
                replace_from(before, current)
    finally:
        lock.rmdir()


def apply_build(config, build_dir, files, originals, groups, bundles, commands,
                remaps, remapper, remapper_path, compressor, log, *, dll_patcher, dll_patcher_path):
    start = time.perf_counter()
    report = BatchProgress(log)
    before, after = build_dir / "before", build_dir / "after"
    failed = True
    dll_completed = False
    try:
        for name, source in originals.items():
            (before / name).parent.mkdir(parents=True, exist_ok=True)
            (after / name).parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(source, before / name)

        if groups:
            deferred = bundles if compressor else {path for path, _ in remaps}
            run_batches(config, build_dir, groups, originals, deferred, commands, report)
        for path, required in remaps:
            target = after / path
            run(remapper + [str(target), *required], log, cwd=remapper_path.parent)
            if not is_unityfs(target):
                raise RuntimeError(f"FontReplacementHunter ha prodotto un file UnityFS non valido per {path}.")
            if not compressor:
                flags = ["--profile"] if config.profile else []
                run(commands + flags + ["repack", str(target), str(before / path)], report,
                    required_output=('"success":true',))
        if compressor:
            for name in sorted(bundles):
                recompress(after / name, compressor, log)

        if dll_patcher is not None:
            dll = relative_path(DLL_TO_PATCH)
            stage_legacy_dll(config.game, before / dll, after / dll, dll_patcher, dll_patcher_path, log)
            dll_completed = True

        publish_snapshots(config.output, build_dir, files, originals.values())
        log(f"Build completata: {config.output / 'after'}")
        if config.install:
            install(config.game, config.output, files)
            log(f"Installati {len(files)} file in {config.game}")
        failed = False
    finally:
        report.finish(start, failed, dll_completed)


def publish_snapshots(output: Path, stage: Path, files: list[Path], originals):
    targets = {}
    game_files = {path.resolve() for path in originals}
    for folder in ("before", "after"):
        for name in files:
            relative = Path(folder) / name
            target = under(output, str(relative))
            if target.is_symlink() or target.resolve() in game_files:
                raise ValueError(f"Percorso snapshot non valido: {target}")
            if target.exists() and not target.is_file():
                raise ValueError(f"Il percorso snapshot deve essere un file: {target}")
            if target.resolve() in targets:
                raise ValueError(f"Percorsi snapshot coincidenti: {target}")
            targets[target.resolve()] = (relative, target)

    # Preserve previous snapshots if publishing fails midway.
    backups = stage / "previous"
    for relative, target in targets.values():
        if target.is_file():
            backup = backups / relative
            backup.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(target, backup)
    updated = []
    try:
        for relative, target in targets.values():
            target.parent.mkdir(parents=True, exist_ok=True)
            replace_from(stage / relative, target)
            updated.append((relative, target))
    except BaseException:
        for relative, target in reversed(updated):
            backup = backups / relative
            if backup.is_file():
                replace_from(backup, target)
            else:
                target.unlink()
        raise


def is_unityfs(path: Path) -> bool:
    if not path.is_file():
        return False
    with path.open("rb") as stream:
        return stream.read(8) == b"UnityFS\0"


def main() -> int:
    if sys.platform == "win32":
        for stream in (sys.stdout, sys.stderr):
            if hasattr(stream, "reconfigure"):
                stream.reconfigure(encoding="utf-8", errors="replace")
    try:
        config, all_rows = settings()
        operations = read_manifest(config.base) if all_rows else generated_operations()
        build(config, operations, log=lambda message: print(message, flush=True))
        return 0
    except (OSError, RuntimeError, SyntaxError, ValueError) as error:
        print(f"Errore: {error}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    sys.exit(main())
