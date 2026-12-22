#!/usr/bin/env python3
"""quixbugs_mutmut.py FILE OUT.json: every mutant mutmut makes of FILE, each as the whole mutated source.

Run by quixbugs.py with the interpreter mutmut is installed in, from a directory whose pyproject.toml names FILE. It uses
mutmut's own functions (mutmut 3.10.0; not a stable interface): `mutate_file_contents` to make the mutants, then the
steps of `mutmut apply` to write each one back into the source. Nothing is run."""
import json
import sys

import libcst as cst
from mutmut.mutation.diff_apply import find_function, read_mutant_function
from mutmut.mutation.file_mutation import mutate_file_contents
from mutmut.utils.format_utils import orig_function_and_class_names_from_key


def main(path, out):
    with open(path, encoding="utf-8") as fh:
        source = fh.read()
    mutated = mutate_file_contents(path, source)
    generated, original = cst.parse_module(mutated.code), cst.parse_module(source)
    module = path.removesuffix(".py").replace("/", ".")
    sources = []
    for name in mutated.mutant_names:
        function, class_name = orig_function_and_class_names_from_key(f"{module}.{name}")
        function = function.rpartition(".")[-1]
        target = find_function(original, function, class_name)
        if target is None:
            raise SystemExit(f"quixbugs_mutmut: no function for {name}")
        mutant = read_mutant_function(generated, name).with_changes(name=cst.Name(function))
        sources.append(original.deep_replace(target, mutant).code)
    with open(out, "w", encoding="utf-8") as fh:
        json.dump(sources, fh)


if __name__ == "__main__":
    main(*sys.argv[1:])
