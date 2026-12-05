#!/usr/bin/env python3
"""Analyze CNPJs and enrich an XLSX workbook with public registration data.

Dependency: openpyxl (pip install openpyxl)
Network access: Minha Receita API, with BrasilAPI as fallback.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import time
import unicodedata
from collections import defaultdict
from datetime import datetime, timezone
from itertools import chain
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

from openpyxl import load_workbook


API_ENDPOINTS = (
    ("Minha Receita", "https://minhareceita.org/{}"),
    ("BrasilAPI", "https://brasilapi.com.br/api/cnpj/v1/{}"),
)

CNPJ_FORMAT = re.compile(r"^[A-Z0-9]{12}\d{2}$")
REQUEST_TIMEOUT = 20
DEFAULT_DELAY = 0.20
DEFAULT_SAVE_EVERY = 25

# Columns appended to the existing worksheet. QSA (shareholders' personal
# information) is intentionally omitted because it is unnecessary here.
API_COLUMNS = [
    "api_status",
    "api_fonte",
    "api_consultado_em",
    "api_erro",
    "cnpj_receita",
    "razao_social_receita",
    "nome_fantasia",
    "matriz_filial_codigo",
    "matriz_filial",
    "situacao_cadastral_codigo",
    "situacao_cadastral",
    "data_situacao_cadastral",
    "motivo_situacao_cadastral_codigo",
    "motivo_situacao_cadastral",
    "data_inicio_atividade",
    "cnae_principal_codigo",
    "cnae_principal_descricao",
    "cnaes_secundarios",
    "natureza_juridica_codigo",
    "natureza_juridica",
    "porte_codigo",
    "porte",
    "capital_social",
    "tipo_logradouro",
    "logradouro",
    "endereco_numero",
    "complemento",
    "bairro",
    "cep",
    "municipio",
    "codigo_municipio_ibge",
    "uf",
    "telefone_1",
    "telefone_2",
    "email",
    "opcao_simples",
    "data_opcao_simples",
    "data_exclusao_simples",
    "opcao_mei",
    "data_opcao_mei",
    "data_exclusao_mei",
    "situacao_especial",
    "data_situacao_especial",
]

STABLE_STATUSES = {"OK", "NAO_ENCONTRADO", "CNPJ_INVALIDO"}


def cell_to_text(value: object) -> str:
    """Convert an Excel value to text without adding '.0' to integers."""
    if value is None:
        return ""
    if isinstance(value, float) and value.is_integer():
        return str(int(value))
    return str(value).strip()


def normalize_header(value: str) -> str:
    """Normalize a worksheet header for column-name matching."""
    value = value.strip().replace("º", "o").replace("°", "o")
    value = unicodedata.normalize("NFKD", value)
    value = "".join(char for char in value if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]", "", value.casefold())


def normalize_cnpj(value: str) -> str:
    """Remove punctuation; preserve alphanumeric CNPJ characters.

    If Excel converted a numeric CNPJ with a leading zero to a 13-digit
    number, restore the expected 14-character width for API lookup.
    """
    normalized = re.sub(r"[^A-Z0-9]", "", value.upper())
    if normalized.isdigit() and len(normalized) == 13:
        normalized = normalized.zfill(14)
    return normalized


def get_cnpj_root(normalized_cnpj: str) -> str:
    """Return the 8-character root for a structurally valid CNPJ."""
    if CNPJ_FORMAT.fullmatch(normalized_cnpj):
        return normalized_cnpj[:8]
    return ""


def find_column(headers: list[str], candidates: set[str]) -> int | None:
    for index, header in enumerate(headers):
        if normalize_header(header) in candidates:
            return index
    return None


def read_xlsx_records(xlsx_path: Path) -> tuple[list[dict[str, object]], int]:
    """Read the active worksheet and locate number, CNPJ and company name."""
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
            first_data_excel_row = 2
        else:
            number_index, cnpj_index, name_index = 0, 1, 2
            data_rows = chain((first_row,), rows)
            first_data_excel_row = 1

        required_index = max(number_index, cnpj_index, name_index)
        records: list[dict[str, object]] = []
        total_rows = 0

        for excel_row, row in enumerate(data_rows, start=first_data_excel_row):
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
                    "linha_excel": excel_row,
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


def group_records(records: list[dict[str, object]]):
    """Group records by full CNPJ and by CNPJ root."""
    grouped_cnpjs: dict[str, list[dict[str, object]]] = defaultdict(list)
    grouped_roots: dict[str, dict[str, list[dict[str, object]]]] = defaultdict(
        lambda: defaultdict(list)
    )

    for record in records:
        full_cnpj = str(record["cnpj_normalizado"])
        grouped_cnpjs[full_cnpj].append(record)
        root = str(record["raiz_cnpj"])
        if root:
            grouped_roots[root][full_cnpj].append(record)

    duplicate_cnpjs = {
        cnpj: occurrences
        for cnpj, occurrences in grouped_cnpjs.items()
        if len(occurrences) > 1
    }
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
    records: list[dict[str, object]],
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


def tri_state(value: object) -> str:
    if value is True:
        return "SIM"
    if value is False:
        return "NÃO"
    return "NÃO INFORMADO"


def flatten_secondary_cnaes(items: object) -> str:
    if not isinstance(items, list):
        return ""
    flattened = []
    for item in items:
        if not isinstance(item, dict):
            continue
        code = cell_to_text(item.get("codigo"))
        description = cell_to_text(item.get("descricao"))
        if code or description:
            flattened.append(" - ".join(part for part in (code, description) if part))
    return " | ".join(flattened)


def map_api_data(data: dict[str, object]) -> dict[str, object]:
    """Map API fields to worksheet columns; deliberately omit shareholder data."""
    return {
        "cnpj_receita": cell_to_text(data.get("cnpj")),
        "razao_social_receita": cell_to_text(data.get("razao_social")),
        "nome_fantasia": cell_to_text(data.get("nome_fantasia")),
        "matriz_filial_codigo": data.get("identificador_matriz_filial"),
        "matriz_filial": cell_to_text(data.get("descricao_identificador_matriz_filial")),
        "situacao_cadastral_codigo": data.get("situacao_cadastral"),
        "situacao_cadastral": cell_to_text(data.get("descricao_situacao_cadastral")),
        "data_situacao_cadastral": cell_to_text(data.get("data_situacao_cadastral")),
        "motivo_situacao_cadastral_codigo": data.get("motivo_situacao_cadastral"),
        "motivo_situacao_cadastral": cell_to_text(data.get("descricao_motivo_situacao_cadastral")),
        "data_inicio_atividade": cell_to_text(data.get("data_inicio_atividade")),
        "cnae_principal_codigo": cell_to_text(data.get("cnae_fiscal")),
        "cnae_principal_descricao": cell_to_text(data.get("cnae_fiscal_descricao")),
        "cnaes_secundarios": flatten_secondary_cnaes(data.get("cnaes_secundarios")),
        "natureza_juridica_codigo": data.get("codigo_natureza_juridica"),
        "natureza_juridica": cell_to_text(data.get("natureza_juridica")),
        "porte_codigo": data.get("codigo_porte"),
        "porte": cell_to_text(data.get("porte")),
        "capital_social": data.get("capital_social"),
        "tipo_logradouro": cell_to_text(data.get("descricao_tipo_de_logradouro")),
        "logradouro": cell_to_text(data.get("logradouro")),
        "endereco_numero": cell_to_text(data.get("numero")),
        "complemento": cell_to_text(data.get("complemento")),
        "bairro": cell_to_text(data.get("bairro")),
        "cep": cell_to_text(data.get("cep")),
        "municipio": cell_to_text(data.get("municipio")),
        "codigo_municipio_ibge": cell_to_text(data.get("codigo_municipio_ibge")),
        "uf": cell_to_text(data.get("uf")),
        "telefone_1": cell_to_text(data.get("ddd_telefone_1")),
        "telefone_2": cell_to_text(data.get("ddd_telefone_2")),
        "email": cell_to_text(data.get("email")),
        "opcao_simples": tri_state(data.get("opcao_pelo_simples")),
        "data_opcao_simples": cell_to_text(data.get("data_opcao_pelo_simples")),
        "data_exclusao_simples": cell_to_text(data.get("data_exclusao_do_simples")),
        "opcao_mei": tri_state(data.get("opcao_pelo_mei")),
        "data_opcao_mei": cell_to_text(data.get("data_opcao_pelo_mei")),
        "data_exclusao_mei": cell_to_text(data.get("data_exclusao_do_mei")),
        "situacao_especial": cell_to_text(data.get("situacao_especial")),
        "data_situacao_especial": cell_to_text(data.get("data_situacao_especial")),
    }


def request_json(url: str) -> dict[str, object]:
    request = Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": "MapaTIBrasilia/0.1 (CNPJ public-data enrichment)",
        },
    )
    with urlopen(request, timeout=REQUEST_TIMEOUT) as response:
        payload = json.loads(response.read().decode("utf-8"))

    if not isinstance(payload, dict) or not payload.get("cnpj"):
        raise ValueError("A API respondeu, mas não retornou um objeto de CNPJ válido.")
    return payload


def fetch_cnpj_data(cnpj: str) -> dict[str, object]:
    """Query Minha Receita first and BrasilAPI as a fallback."""
    if not CNPJ_FORMAT.fullmatch(cnpj):
        return {
            "api_status": "CNPJ_INVALIDO",
            "api_fonte": "",
            "api_erro": "Formato esperado: 14 caracteres; os 2 últimos devem ser numéricos.",
            "data": {},
        }

    errors: list[str] = []
    not_found_count = 0

    for source, endpoint in API_ENDPOINTS:
        url = endpoint.format(quote(cnpj, safe=""))
        try:
            data = request_json(url)
            return {
                "api_status": "OK",
                "api_fonte": source,
                "api_erro": "",
                "data": data,
            }
        except HTTPError as error:
            if error.code == 404:
                not_found_count += 1
                errors.append(f"{source}: HTTP 404 (CNPJ não encontrado)")
            elif error.code == 400:
                errors.append(f"{source}: HTTP 400 (CNPJ rejeitado como inválido)")
            else:
                errors.append(f"{source}: HTTP {error.code}")
        except (URLError, TimeoutError, UnicodeError, json.JSONDecodeError, ValueError) as error:
            errors.append(f"{source}: {str(error)[:180]}")

    if not_found_count == len(API_ENDPOINTS):
        status = "NAO_ENCONTRADO"
    elif errors and all("HTTP 400" in error for error in errors):
        status = "CNPJ_INVALIDO"
    else:
        status = "ERRO_API"

    return {
        "api_status": status,
        "api_fonte": "",
        "api_erro": " | ".join(errors),
        "data": {},
    }


def get_header_column_map(worksheet) -> dict[str, int]:
    return {
        normalize_header(cell_to_text(cell.value)): cell.column
        for cell in worksheet[1]
        if cell.value is not None and normalize_header(cell_to_text(cell.value))
    }


def ensure_api_columns(worksheet, records: list[dict[str, object]]) -> dict[str, int]:
    """Ensure the worksheet has headers and return 1-based column numbers."""
    first_values = [cell_to_text(cell.value) for cell in worksheet[1]]
    has_header = any("cnpj" in normalize_header(value) for value in first_values)

    if not has_header:
        if worksheet.max_column < 3:
            raise ValueError("A planilha sem cabeçalho precisa ter pelo menos 3 colunas (número, CNPJ, razão social).")
        worksheet.insert_rows(1)
        worksheet.cell(1, 1, "Nº")
        worksheet.cell(1, 2, "CNPJ")
        worksheet.cell(1, 3, "Razão Social")
        for record in records:
            record["linha_excel"] = int(record["linha_excel"]) + 1

    column_map = get_header_column_map(worksheet)
    for field in API_COLUMNS:
        key = normalize_header(field)
        if key not in column_map:
            new_column = worksheet.max_column + 1
            worksheet.cell(1, new_column, field)
            column_map[key] = new_column
    return column_map


def save_workbook_safely(workbook, xlsx_path: Path) -> None:
    """Write to a temporary XLSX first, then atomically replace the source."""
    temporary_path = xlsx_path.with_name(f".{xlsx_path.stem}.enriching{xlsx_path.suffix}")
    try:
        workbook.save(temporary_path)
        os.replace(temporary_path, xlsx_path)
    finally:
        if temporary_path.exists():
            temporary_path.unlink()


def enrich_workbook(
    xlsx_path: Path,
    records: list[dict[str, object]],
    delay: float = DEFAULT_DELAY,
    save_every: int = DEFAULT_SAVE_EVERY,
    force: bool = False,
) -> dict[str, int]:
    """Enrich each distinct CNPJ and write the information into the same XLSX."""
    workbook = load_workbook(xlsx_path)
    counts = {
        "consultados": 0,
        "enriquecidos": 0,
        "nao_encontrados": 0,
        "invalidos": 0,
        "erros": 0,
        "ja_preenchidos": 0,
    }
    cache: dict[str, dict[str, object]] = {}

    try:
        worksheet = workbook.active
        column_map = ensure_api_columns(worksheet, records)
        status_column = column_map[normalize_header("api_status")]
        cnpj_column = find_column(
            [cell_to_text(cell.value) for cell in worksheet[1]], {"cnpj"}
        )
        if cnpj_column is None:
            cnpj_column = 2

        # Reuse successful or definitive results already present in the workbook.
        if not force:
            for record in records:
                row_number = int(record["linha_excel"])
                status = cell_to_text(worksheet.cell(row_number, status_column).value)
                cnpj = str(record["cnpj_normalizado"])
                if status in STABLE_STATUSES and cnpj not in cache:
                    cache[cnpj] = {
                        field: worksheet.cell(row_number, column_map[normalize_header(field)]).value
                        for field in API_COLUMNS
                    }

        total = len(records)
        processed_since_save = 0

        for index, record in enumerate(records, start=1):
            row_number = int(record["linha_excel"])
            cnpj = str(record["cnpj_normalizado"])
            current_status = cell_to_text(worksheet.cell(row_number, status_column).value)

            if not force and current_status in STABLE_STATUSES:
                counts["ja_preenchidos"] += 1
                continue

            if cnpj in cache:
                values = cache[cnpj]
                for field in API_COLUMNS:
                    worksheet.cell(row_number, column_map[normalize_header(field)], values.get(field, ""))
                counts["ja_preenchidos"] += 1
            else:
                result = fetch_cnpj_data(cnpj)
                values: dict[str, object] = {
                    "api_status": result["api_status"],
                    "api_fonte": result["api_fonte"],
                    "api_consultado_em": datetime.now(timezone.utc).astimezone().isoformat(timespec="seconds"),
                    "api_erro": result["api_erro"],
                }
                if result["api_status"] == "OK":
                    values.update(map_api_data(result["data"]))
                else:
                    values.update({field: "" for field in API_COLUMNS if field not in values})

                cache[cnpj] = values
                for field in API_COLUMNS:
                    worksheet.cell(row_number, column_map[normalize_header(field)], values.get(field, ""))

                counts["consultados"] += 1
                if result["api_status"] == "OK":
                    counts["enriquecidos"] += 1
                elif result["api_status"] == "NAO_ENCONTRADO":
                    counts["nao_encontrados"] += 1
                elif result["api_status"] == "CNPJ_INVALIDO":
                    counts["invalidos"] += 1
                else:
                    counts["erros"] += 1

                if delay > 0:
                    time.sleep(delay)

            processed_since_save += 1
            if processed_since_save >= save_every:
                save_workbook_safely(workbook, xlsx_path)
                processed_since_save = 0
                print(f"Progresso: {index}/{total} registros examinados.", flush=True)

        save_workbook_safely(workbook, xlsx_path)
        return counts

    except KeyboardInterrupt:
        save_workbook_safely(workbook, xlsx_path)
        print("\nInterrompido. O progresso foi salvo na planilha.")
        raise
    finally:
        workbook.close()


def main() -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Analisa CNPJs, identifica raízes com múltiplos estabelecimentos e "
            "enriquece a mesma planilha XLSX com dados cadastrais públicos."
        )
    )
    parser.add_argument("xlsx", type=Path, help="Planilha XLSX exportada do PDF do SINFOR.")
    parser.add_argument(
        "--delay",
        type=float,
        default=DEFAULT_DELAY,
        help=f"Intervalo entre consultas únicas à API, em segundos (padrão: {DEFAULT_DELAY}).",
    )
    parser.add_argument(
        "--save-every",
        type=int,
        default=DEFAULT_SAVE_EVERY,
        help=f"Salvar o progresso a cada N registros (padrão: {DEFAULT_SAVE_EVERY}).",
    )
    parser.add_argument(
        "--force",
        action="store_true",
        help="Consultar novamente CNPJs que já tenham api_status preenchido.",
    )
    args = parser.parse_args()

    xlsx_path = args.xlsx.expanduser().resolve()
    if not xlsx_path.is_file():
        parser.error(f"Arquivo XLSX não encontrado: {xlsx_path}")
    if xlsx_path.suffix.lower() != ".xlsx":
        parser.error("O arquivo de entrada deve ter a extensão .xlsx.")
    if args.delay < 0:
        parser.error("--delay não pode ser negativo.")
    if args.save_every < 1:
        parser.error("--save-every deve ser pelo menos 1.")

    report_path = Path(__file__).resolve().parent / "cnpjs-repetidos.txt"

    try:
        records, total_rows = read_xlsx_records(xlsx_path)
        if not records:
            raise ValueError("Nenhum CNPJ foi encontrado na planilha.")

        write_duplicate_report(records, total_rows, report_path)
        print(f"Registros com CNPJ: {len(records)}")
        print("Iniciando enriquecimento cadastral...\n")

        counts = enrich_workbook(
            xlsx_path,
            records,
            delay=args.delay,
            save_every=args.save_every,
            force=args.force,
        )

    except KeyboardInterrupt:
        return 130
    except (OSError, ValueError, KeyError) as error:
        parser.exit(1, f"Erro: {error}\n")

    print("\n========== ENRIQUECIMENTO ==========")
    print(f"Consultas únicas realizadas: {counts['consultados']}")
    print(f"CNPJs enriquecidos: {counts['enriquecidos']}")
    print(f"Não encontrados: {counts['nao_encontrados']}")
    print(f"Formato inválido: {counts['invalidos']}")
    print(f"Falhas de API: {counts['erros']}")
    print(f"Linhas reaproveitadas/ignoradas: {counts['ja_preenchidos']}")
    print(f"Planilha atualizada: {xlsx_path}")
    print(f"Relatório de duplicidades: {report_path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
