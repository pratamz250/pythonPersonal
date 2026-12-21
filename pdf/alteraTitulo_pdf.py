import sys
from pypdf import PdfReader, PdfWriter

def changeTitle(arquivo, saida, novoTitulo):
    reader = PdfReader(arquivo)
    writer = PdfWriter()

    writer.append_pages_from_reader(reader)

    writer.add_metadata(reader.metadata)

    writer.add_metadata({
            "/Title": novoTitulo
            })

    with open(saida, "wb") as f:
            writer.write(f)

def verifyTitle(arquivo):
    reader = PdfReader(arquivo)

    print(reader.metadata.title)

def main():
    if len(sys.argv) != 4:
        print(f"Uso: {sys.argv[0]} <arquivo> <saida> <novoTitulo>")
        sys.exit(1)

    arquivo = sys.argv[1]
    saida = sys.argv[2]
    novoTitulo = sys.argv[3]

    changeTitle(arquivo, saida, novoTitulo)
    verifyTitle(saida)

if __name__ == "__main__":
    main()
