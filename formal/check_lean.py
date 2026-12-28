"""Verify bare-core Lean 4 proofs with zero warnings, zero sorry, and standard axioms only."""
import argparse
import re
import shutil
import subprocess
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent
DEFAULT_FILE = ROOT / "OutcomeRouterPricing.lean"
ALLOWED_AXIOMS = frozenset({"propext", "Classical.choice", "Quot.sound"})
FORBIDDEN_TOKENS = (
    "sorry",
    "sorryAx",
    "admit",
    "axiom",
    "unsafe",
    "implemented_by",
    "extern",
    "native_decide",
    "partial",
    "opaque",
    "import",
)
FORBIDDEN_QUALIFIED = (
    "Lean.ofReduceBool",
    "Lean.trustCompiler",
)


def resolve_lean_binary(requested: str) -> str:
    found = shutil.which(requested)
    if found:
        return found
    if requested == "lean":
        elan_lean = Path.home() / ".elan" / "bin" / "lean"
        if elan_lean.is_file():
            return str(elan_lean)
    raise SystemExit(f"Lean binary not found: {requested}")


def strip_comments_and_strings(source: str) -> str:
    """Strip Lean line comments, nested block comments, and string literals."""
    out: list[str] = []
    i = 0
    n = len(source)
    depth = 0
    in_str = False
    while i < n:
        if depth > 0:
            if source[i : i + 2] == "/-":
                depth += 1
                i += 2
            elif source[i : i + 2] == "-/":
                depth -= 1
                i += 2
            else:
                if source[i] == "\n":
                    out.append("\n")
                i += 1
        elif in_str:
            if source[i] == "\\" and i + 1 < n:
                if source[i + 1] == "\n":
                    out.append("\n")
                i += 2
            elif source[i] == '"':
                in_str = False
                i += 1
            else:
                if source[i] == "\n":
                    out.append("\n")
                i += 1
        else:
            if source[i : i + 2] == "/-":
                depth = 1
                i += 2
            elif source[i : i + 2] == "--":
                while i < n and source[i] != "\n":
                    i += 1
            elif source[i] == '"':
                in_str = True
                out.append('""')
                i += 1
            else:
                out.append(source[i])
                i += 1
    if depth != 0:
        raise SystemExit("Unterminated Lean block comment")
    if in_str:
        raise SystemExit("Unterminated Lean string literal")
    return "".join(out)


def check_static_hygiene(code: str, path: Path) -> None:
    violations: list[str] = []
    for token in FORBIDDEN_TOKENS:
        if re.search(rf"\b{re.escape(token)}\b", code):
            violations.append(token)
    for qual in FORBIDDEN_QUALIFIED:
        if qual in code:
            violations.append(qual)
    if violations:
        raise SystemExit(
            f"{path.name}: forbidden proof/trust token(s) in source: {', '.join(violations)}"
        )


def extract_theorems(code: str) -> list[str]:
    """Extract fully qualified theorem/lemma names while tracking namespace/section scopes."""
    scopes: list[tuple[str, list[str]]] = []
    theorems: list[str] = []

    ns_re = re.compile(r"^\s*namespace\s+([A-Za-z0-9_.']+)")
    sec_re = re.compile(r"^\s*section(?:\s+([A-Za-z0-9_.']+))?\s*$")
    end_re = re.compile(r"^\s*end(?:\s+([A-Za-z0-9_.']+))?\s*$")
    thm_re = re.compile(
        r"^\s*(?:@\[[^\]]*\]\s*)*(?:(?:private|protected|noncomputable)\s+)*"
        r"(?:theorem|lemma)\s+([A-Za-z0-9_.']+)"
    )

    for line in code.splitlines():
        if m := ns_re.match(line):
            scopes.append(("namespace", m.group(1).split(".")))
            continue
        if m := sec_re.match(line):
            parts = m.group(1).split(".") if m.group(1) else []
            scopes.append(("section", parts))
            continue
        if m := end_re.match(line):
            if not scopes:
                raise SystemExit(f"Unmatched `end` directive: {line.strip()}")
            scopes.pop()
            continue
        if m := thm_re.match(line):
            prefix: list[str] = []
            for kind, parts in scopes:
                if kind == "namespace":
                    prefix.extend(parts)
            name = m.group(1)
            qual = ".".join([*prefix, name]) if prefix else name
            theorems.append(qual)

    if not theorems:
        raise SystemExit("No theorems or lemmas found to verify")
    if len(set(theorems)) != len(theorems):
        raise SystemExit("Duplicate theorem/lemma names extracted")
    return theorems


def check_toolchain_version(lean_bin: str, workdir: Path, toolchain_file: Path) -> str:
    ver = subprocess.run(
        [lean_bin, "--version"],
        cwd=workdir,
        capture_output=True,
        text=True,
        timeout=30,
    )
    if ver.returncode != 0:
        raise SystemExit(f"Failed to run `{lean_bin} --version`: {ver.stdout}{ver.stderr}")
    version_line = (ver.stdout or ver.stderr).strip().splitlines()[0]
    if toolchain_file.is_file():
        pinned = toolchain_file.read_text(encoding="utf-8").strip()
        m = re.search(r":v?([0-9]+\.[0-9]+\.[0-9A-Za-z.-]+)$", pinned)
        if m:
            expected = m.group(1)
            if f"version {expected}" not in version_line:
                raise SystemExit(
                    f"Lean version mismatch: {toolchain_file.name} pins {pinned!r}, "
                    f"but `{lean_bin} --version` reported: {version_line}"
                )
    return version_line


def verify_axioms(
    lean_bin: str, lean_file: Path, source: str, theorems: list[str]
) -> tuple[int, int, set[str]]:
    print_cmds = "\n".join(f"#print axioms {name}" for name in theorems)
    with tempfile.TemporaryDirectory() as directory:
        audit_file = Path(directory) / f"audit_{lean_file.name}"
        audit_file.write_text(f"{source}\n\n{print_cmds}\n", encoding="utf-8")
        res = subprocess.run(
            [lean_bin, "-DwarningAsError=true", str(audit_file)],
            cwd=lean_file.parent,
            capture_output=True,
            text=True,
            timeout=180,
        )
    if res.returncode != 0 or res.stderr.strip():
        raise SystemExit(
            f"Lean axiom audit failed (exit {res.returncode}):\n{res.stdout}{res.stderr}"
        )

    axiom_map: dict[str, list[str]] = {}
    pattern = re.compile(
        r"'([^']+)' (?:(does not depend on any axioms)|depends on axioms: \[([^\]]*)\])",
        re.MULTILINE,
    )
    pos = 0
    for m in pattern.finditer(res.stdout):
        gap = res.stdout[pos : m.start()].strip()
        if gap:
            raise SystemExit(f"Unexpected Lean output during axiom audit:\n{gap}")
        pos = m.end()
        name = m.group(1)
        if m.group(2):
            axiom_map[name] = []
        else:
            raw = m.group(3)
            axioms = [item.strip() for item in raw.split(",") if item.strip()]
            axiom_map[name] = axioms
    trailing = res.stdout[pos:].strip()
    if trailing:
        raise SystemExit(f"Unexpected trailing Lean output during axiom audit:\n{trailing}")

    missing = [name for name in theorems if name not in axiom_map]
    if missing:
        raise SystemExit(f"Missing kernel axiom reports for: {', '.join(missing)}")

    used_axioms: set[str] = set()
    axiom_free = 0
    standard_only = 0
    for name in theorems:
        axioms = axiom_map[name]
        bad = [a for a in axioms if a not in ALLOWED_AXIOMS]
        if bad:
            raise SystemExit(
                f"{name} depends on disallowed axiom(s): {', '.join(bad)}"
            )
        if not axioms:
            axiom_free += 1
        else:
            standard_only += 1
            used_axioms.update(axioms)
    return axiom_free, standard_only, used_axioms


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("file", nargs="?", type=Path, default=DEFAULT_FILE)
    parser.add_argument("--lean", default="lean")
    parser.add_argument("--min-theorems", type=int, default=42)
    args = parser.parse_args()

    lean_file = args.file.resolve()
    if not lean_file.is_file():
        raise SystemExit(f"Lean file not found: {lean_file}")

    lean_bin = resolve_lean_binary(args.lean)
    toolchain_file = lean_file.parent / "lean-toolchain"
    version_line = check_toolchain_version(lean_bin, lean_file.parent, toolchain_file)

    source = lean_file.read_text(encoding="utf-8")
    code = strip_comments_and_strings(source)
    check_static_hygiene(code, lean_file)
    theorems = extract_theorems(code)
    if len(theorems) < args.min_theorems:
        raise SystemExit(
            f"Expected at least {args.min_theorems} theorems in {lean_file.name}, found {len(theorems)}"
        )

    # Direct strict compilation check (zero errors, zero warnings, zero output)
    compile_res = subprocess.run(
        [lean_bin, "-DwarningAsError=true", str(lean_file)],
        cwd=lean_file.parent,
        capture_output=True,
        text=True,
        timeout=180,
    )
    if compile_res.returncode != 0 or compile_res.stdout.strip() or compile_res.stderr.strip():
        raise SystemExit(
            f"Lean compilation failed or emitted warnings (exit {compile_res.returncode}):\n"
            f"{compile_res.stdout}{compile_res.stderr}"
        )

    # Dynamic kernel #print axioms audit on every theorem
    axiom_free, standard_only, used_axioms = verify_axioms(lean_bin, lean_file, source, theorems)
    axioms_desc = ", ".join(sorted(used_axioms)) if used_axioms else "none"
    print(
        f"{lean_file.name}: {version_line}; "
        f"{len(theorems)} theorems verified (0 errors, 0 warnings, 0 sorry/custom axioms); "
        f"kernel axioms = {{{axioms_desc}}} ({axiom_free} axiom-free, {standard_only} standard)"
    )


if __name__ == "__main__":
    main()
