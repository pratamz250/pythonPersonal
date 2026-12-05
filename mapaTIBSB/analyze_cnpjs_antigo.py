#!/usr/bin/env python3
"""Identify repeated CNPJs and CNPJ roots with multiple establishments in an XLSX file.

Dependency: openpyxl (pip install openpyxl)
"""

from __future__ import annotations

import argparse
import re
import unicodedata
from collections import defaultdict
from itertools import chain
from pathlib import Path

from openpyxl import load_workbook

def cell_to_text(value: object) -> str:
    """Convert an Excel cell value to text without adding '.0' to integers."""
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))

    return str(value).strip()

def normalize_header(value: str) -> str:
    """Normalize a worksheet header to simplify column-name matching."""
    value = value.strip().replace("º", "o").replace("°", "o")
    value = unicodedata.normalize("NFKD", value)
    value = "".join(char for char in value if not unicodedata.combining(char))

    return re.sub(r"[^a-z0-9]", "", value.casefold())

def normalize_cnpj(value: str) -> str:
    """Remove punctuation and spaces for comparison, preserving letters."""
    return re.sub(r"[^A-Z0-9]", "", value.upper())

def get_cnpj_root(normalized_cnpj: str) -> str:
    """Return the 8-character CNPJ root when the normalized value has 14 chars.

    This checks the CNPJ's structural shape only; it does not validate check digits.
    """
    if re.fullmatch(r"[A-Z0-9]{12}\d{2}", normalized_cnpj):
        return normalized_cnpj[:8]

    return ""

def find_column(headers: list[str], candidates: set[str]) -> int | None:
    for index, header in enumerate(headers):
        if normalize_header(header) in candidates:
            return index

    return None

def read_xlsx_records(xlsx_path: Path) -> tuple[list[dict[str, str]], int]:
    """Read the first worksheet, detecting common headers or using columns A-C.

    With a header, the script looks for number, CNPJ and company-name columns.
    Without a header, it assumes columns A, B and C have that order.
    """
    workbook = load_workbook(xlsx_path, read_only=True, data_only=True)

    try:
        worksheet = workbook.active
        rows = worksheet.iter_rows(values_only=True)
        first_row = next(rows, None)

        if first_row is None:
            raise ValueError("A planilha está vazia.")

        first_values = [cell_to_text(value) for value in first_row]
        normalized_headers = [normalize_header(value) for value in first_values]
        has_header = any("cnpj" in header for header in normalized_headers)

        if has_header:
            number_index = find_column(
                first_values,
                {"n", "no", "numero", "registro", "registrosinfor"},
            )
            cnpj_index = find_column(first_values, {"cnpj"})
            name_index = find_column(
                first_values,
                {"razaosocial", "razaosocialsinfor", "nomeempresarial", "empresa"},
            )
            number_index = 0 if number_index is None else number_index
            cnpj_index = 1 if cnpj_index is None else cnpj_index
            name_index = 2 if name_index is None else name_index
            data_rows = rows
        else:
            number_index, cnpj_index, name_index = 0, 1, 2
            data_rows = chain((first_row,), rows)

        required_index = max(number_index, cnpj_index, name_index)
        records: list[dict[str, str]] = []
        total_rows = 0

        for row in data_rows:
            values = [cell_to_text(value) for value in row]

            if not any(values):
                continue

            total_rows += 1
            if len(values) <= required_index:
                continue

            number = values[number_index]
            cnpj = values[cnpj_index]
            company_name = values[name_index]
            normalized_cnpj = normalize_cnpj(cnpj)

            if not normalized_cnpj:
                continue

            records.append(
                {
                    "numero": number,
                    "cnpj": cnpj,
                    "cnpj_normalizado": normalized_cnpj,
                    "raiz_cnpj": get_cnpj_root(normalized_cnpj),
                    "razao_social": company_name,
                }
            )

        return records, total_rows
    finally:
        workbook.close()

def group_records(records: list[dict[str, str]]):
    """Group records by full CNPJ and by CNPJ root."""
    grouped_cnpjs: dict[str, list[dict[str, str]]] = defaultdict(list)
    grouped_roots: dict[str, dict[str, list[dict[str, str]]]] = defaultdict(
        lambda: defaultdict(list)
    )

    for record in records:
        full_cnpj = record["cnpj_normalizado"]
        grouped_cnpjs[full_cnpj].append(record)

        root = record["raiz_cnpj"]
        if root:
            grouped_roots[root][full_cnpj].append(record)

    duplicate_cnpjs = {
        cnpj: occurrences
        for cnpj, occurrences in grouped_cnpjs.items()
        if len(occurrences) > 1
    }

    # A root counts as having multiple establishments only when it is linked
    # to more than one distinct full CNPJ, not merely repeated spreadsheet rows.
    roots_with_multiple_establishments = {
        root: cnpj_groups
        for root, cnpj_groups in grouped_roots.items()
        if len(cnpj_groups) > 1
    }

    return (
        grouped_cnpjs,
        grouped_roots,
        duplicate_cnpjs,
        roots_with_multiple_establishments,
    )

def write_duplicate_report(
        records: list[dict[str, str]],
        total_rows: int,
        output_path: Path,
    ) -> None:

    (
        grouped_cnpjs,
        grouped_roots,
        duplicate_cnpjs,
        roots_with_multiple_establishments,
    ) = group_records(records)

    extra_occurrences = sum(len(items) - 1 for items in duplicate_cnpjs.values())
    invalid_root_count = sum(1 for record in records if not record["raiz_cnpj"])
    establishments_in_multi_roots = sum(
        len(cnpj_groups) for cnpj_groups in roots_with_multiple_establishments.values()
    )

    with output_path.open("w", encoding="utf-8") as file:
        file.write("RELATÓRIO DE CNPJs E RAÍZES DE CNPJ\n")
        file.write("=" * 42 + "\n\n")
        file.write(f"Linhas de dados na planilha: {total_rows}\n")
        file.write(f"Registros com CNPJ: {len(records)}\n")
        file.write(f"CNPJs completos únicos: {len(grouped_cnpjs)}\n")
        file.write(f"CNPJs completos que aparecem mais de uma vez: {len(duplicate_cnpjs)}\n")
        file.write(f"Ocorrências repetidas excedentes: {extra_occurrences}\n")
        file.write(f"Raízes de CNPJ identificadas: {len(grouped_roots)}\n")
        file.write(
            "Raízes associadas a mais de um CNPJ completo: "
            f"{len(roots_with_multiple_establishments)}\n"
        )
        file.write(
            "CNPJs completos associados a essas raízes: "
            f"{establishments_in_multi_roots}\n"
        )
        file.write(f"Registros com formato de CNPJ inesperado: {invalid_root_count}\n")

        file.write("\n" + "=" * 42 + "\n")
        file.write("RAÍZES COM MAIS DE UM CNPJ COMPLETO\n")
        file.write("=" * 42 + "\n")

        if not roots_with_multiple_establishments:
            file.write("Nenhuma raiz associada a múltiplos CNPJs completos foi encontrada.\n")
        else:
            for index, (root, cnpj_groups) in enumerate(
                roots_with_multiple_establishments.items(), start=1
            ):
                total_occurrences = sum(len(items) for items in cnpj_groups.values())
                file.write(
                    f"\n{index}. Raiz: {root} | "
                    f"CNPJs completos distintos: {len(cnpj_groups)} | "
                    f"Registros na planilha: {total_occurrences}\n"
                )

                for occurrences in cnpj_groups.values():
                    file.write(
                        f"   CNPJ: {occurrences[0]['cnpj']} | "
                        f"Ocorrências: {len(occurrences)}\n"
                    )
                    for occurrence in occurrences:
                        file.write(
                            f"      Número na planilha: {occurrence['numero']} | "
                            f"Razão social: {occurrence['razao_social']}\n"
                        )

        file.write("\n" + "=" * 42 + "\n")
        file.write("CNPJs COMPLETOS REPETIDOS\n")
        file.write("=" * 42 + "\n")

        if not duplicate_cnpjs:
            file.write("Nenhum CNPJ completo repetido foi encontrado.\n")
        else:
            for index, occurrences in enumerate(duplicate_cnpjs.values(), start=1):
                file.write(f"\n{index}. CNPJ: {occurrences[0]['cnpj']}\n")
                file.write(f"   Ocorrências: {len(occurrences)}\n")

                for occurrence in occurrences:
                    file.write(
                        f"   Número na planilha: {occurrence['numero']} | "
                        f"Razão social: {occurrence['razao_social']}\n"
                    )

def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Conta CNPJs completos repetidos e identifica raízes de CNPJ "
            "associadas a múltiplos estabelecimentos em uma planilha XLSX."
        )
    )
    parser.add_argument("xlsx", type=Path, help="Planilha XLSX exportada do PDF do SINFOR.")
    args = parser.parse_args()

    xlsx_path = args.xlsx.expanduser().resolve()
    if not xlsx_path.is_file():
        parser.error(f"Arquivo XLSX não encontrado: {xlsx_path}")
    if xlsx_path.suffix.lower() != ".xlsx":
        parser.error("O arquivo de entrada deve ter a extensão .xlsx.")

    # Always save the report in the same directory as this script.
    output_path = Path(__file__).resolve().parent / "cnpjs-repetidos.txt"

    try:
        records, total_rows = read_xlsx_records(xlsx_path)
        write_duplicate_report(records, total_rows, output_path)
        (
            grouped_cnpjs,
            grouped_roots,
            duplicate_cnpjs,
            roots_with_multiple_establishments,
        ) = group_records(records)
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"Erro: {error}\n")

    print(f"Linhas de dados na planilha: {total_rows}")
    print(f"Registros com CNPJ: {len(records)}")
    print(f"CNPJs completos únicos: {len(grouped_cnpjs)}")
    print(f"CNPJs completos repetidos: {len(duplicate_cnpjs)}")
    print(f"Raízes com múltiplos CNPJs completos: {len(roots_with_multiple_establishments)}")
    print(f"Relatório salvo em: {output_path}")

    return 0

if __name__ == "__main__":
    raise SystemExit(main())
