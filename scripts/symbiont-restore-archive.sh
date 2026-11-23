#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# SYMBIONT V6 GUESTHOUSE - BIZTONSÁGOS ZPAQ PROJEKT VISSZAÁLLÍTÓ (.archived stub)
# ==============================================================================

STUB_FILE="${1:?Használat: symbiont-restore-archive.sh <projekt.archived>}"
[[ -f "$STUB_FILE" ]] || { echo "HIBA: Nem található stub fájl: $STUB_FILE" >&2; exit 1; }

HEADER="$(head -n 1 "$STUB_FILE" | tr -d '\r')"
[[ "$HEADER" == "SYMBIONT_ZPAQ_STUB" ]] || { echo "HIBA: Érvénytelen stub formátum!" >&2; exit 1; }

ARCHIVE_PATH="$(awk -F= '$1=="ARCHIVE"{print substr($0,9); exit}' "$STUB_FILE" | tr -d '\r')"
PROJ_NAME="$(awk -F= '$1=="PROJECT"{print substr($0,9); exit}' "$STUB_FILE" | tr -d '\r')"
PROJECTS_DIR="$(dirname "$(realpath -m "$STUB_FILE")")"

if [[ -z "$ARCHIVE_PATH" || ! -f "$ARCHIVE_PATH" ]]; then
    echo "HIBA: Hiányzó ZPAQ archívum: $ARCHIVE_PATH" >&2
    exit 1
fi

if [[ -z "$PROJ_NAME" || "$PROJ_NAME" == *"/"* || "$PROJ_NAME" == "." || "$PROJ_NAME" == ".." ]]; then
    echo "HIBA: Érvénytelen projekt-azonosító a stubban: $PROJ_NAME" >&2
    exit 1
fi

zpaqfranz x "$ARCHIVE_PATH" -only "${PROJ_NAME}/*" -to "${PROJECTS_DIR}/"
if [[ -d "${PROJECTS_DIR}/${PROJ_NAME}" ]]; then
    find "${PROJECTS_DIR}/${PROJ_NAME}" -exec touch -m {} + 2>/dev/null || touch -m "${PROJECTS_DIR}/${PROJ_NAME}"
    rm -f "$STUB_FILE"
    echo "[OK] Visszaállítva: ${PROJECTS_DIR}/${PROJ_NAME}"
fi
