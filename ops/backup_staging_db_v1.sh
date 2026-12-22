#!/usr/bin/env bash
# KB-36: Staging-only PostgreSQL backup & pg_restore integrity verification.
# Strictly targets jason-os-knowledge-db-staging; refuses Production containers.
set -euo pipefail

FIXED_STAGING_DB_CONTAINER="jason-os-knowledge-db-staging"
DB_NAME="ai_knowledge"
DB_USER="ai_knowledge"
BACKUP_DIR="/var/backups/jason-os-staging"
DRY_RUN=0
TARGET_CONTAINER="${FIXED_STAGING_DB_CONTAINER}"

usage() {
  cat <<'EOF'
Usage: ops/backup_staging_db_v1.sh [--backup-dir DIR] [--dry-run]

Creates a verified PostgreSQL custom-format dump of the isolated Staging
Knowledge DB (jason-os-knowledge-db-staging) with a SHA-256 sidecar.
Never touches Production containers or mutates database state.
EOF
}

while [[ $# -gt 0 ]]; do
  case "$1" in
    --backup-dir)
      [[ $# -ge 2 ]] || { echo "BACKUP_REFUSED: missing_backup_dir_value" >&2; exit 2; }
      BACKUP_DIR="$2"
      shift 2
      ;;
    --container)
      [[ $# -ge 2 ]] || { echo "BACKUP_REFUSED: missing_container_value" >&2; exit 2; }
      TARGET_CONTAINER="$2"
      shift 2
      ;;
    --dry-run)
      DRY_RUN=1
      shift
      ;;
    -h|--help)
      usage
      exit 0
      ;;
    *)
      echo "BACKUP_REFUSED: unknown_argument: $1" >&2
      exit 2
      ;;
  esac
done

# Fail closed on any container other than the exact Staging Knowledge DB.
if [[ "${TARGET_CONTAINER}" != "${FIXED_STAGING_DB_CONTAINER}" ]]; then
  echo "BACKUP_REFUSED: staging_db_container_only (got ${TARGET_CONTAINER})" >&2
  exit 1
fi

if [[ "${TARGET_CONTAINER}" == *"production"* || "${TARGET_CONTAINER}" == "ai-knowledge-db-"* ]]; then
  echo "BACKUP_REFUSED: production_db_forbidden" >&2
  exit 1
fi

if [[ -L "${BACKUP_DIR}" ]]; then
  echo "BACKUP_REFUSED: backup_dir_symlink_forbidden" >&2
  exit 1
fi

TIMESTAMP="$(date -u +%Y%m%dT%H%M%SZ)"
DUMP_NAME="${FIXED_STAGING_DB_CONTAINER}-${TIMESTAMP}.dump"
DUMP_PATH="${BACKUP_DIR}/${DUMP_NAME}"
SHA_PATH="${DUMP_PATH}.sha256"

if [[ "${DRY_RUN}" -eq 1 ]]; then
  echo "BACKUP_PLAN_ONLY"
  echo "environment=staging"
  echo "production_write=false"
  echo "container=${FIXED_STAGING_DB_CONTAINER}"
  echo "database=${DB_NAME}"
  echo "backup_path=${DUMP_PATH}"
  echo "sha256_path=${SHA_PATH}"
  exit 0
fi

command -v docker >/dev/null 2>&1 || { echo "BACKUP_REFUSED: docker_not_found" >&2; exit 1; }
command -v sha256sum >/dev/null 2>&1 || { echo "BACKUP_REFUSED: sha256sum_not_found" >&2; exit 1; }

RUNNING="$(docker inspect -f '{{.State.Running}}' "${FIXED_STAGING_DB_CONTAINER}" 2>/dev/null || echo false)"
if [[ "${RUNNING}" != "true" ]]; then
  echo "BACKUP_REFUSED: staging_db_container_not_running" >&2
  exit 1
fi

umask 077
mkdir -p -m 0700 "${BACKUP_DIR}"
chmod 0700 "${BACKUP_DIR}"

TMP_DUMP="${DUMP_PATH}.tmp.$$"
TMP_SHA="${SHA_PATH}.tmp.$$"
trap 'rm -f "${TMP_DUMP}" "${TMP_SHA}"' EXIT

docker exec "${FIXED_STAGING_DB_CONTAINER}" \
  pg_dump -U "${DB_USER}" -d "${DB_NAME}" -Fc --no-owner --no-privileges \
  > "${TMP_DUMP}"

if [[ ! -s "${TMP_DUMP}" ]]; then
  echo "BACKUP_REFUSED: empty_dump_file" >&2
  exit 1
fi

# Verify archive readability via pg_restore --list (read-only, no DB write).
TABLE_COUNT="$(docker exec -i "${FIXED_STAGING_DB_CONTAINER}" pg_restore --list < "${TMP_DUMP}" | grep -c 'TABLE DATA' || true)"
if [[ "${TABLE_COUNT}" -lt 1 ]]; then
  echo "BACKUP_REFUSED: pg_restore_list_verification_failed" >&2
  exit 1
fi

chmod 0600 "${TMP_DUMP}"
mv -f "${TMP_DUMP}" "${DUMP_PATH}"

(
  cd "${BACKUP_DIR}"
  sha256sum "${DUMP_NAME}" > "${TMP_SHA}"
)
chmod 0600 "${TMP_SHA}"
mv -f "${TMP_SHA}" "${SHA_PATH}"
trap - EXIT

echo "STATUS: STAGING_DB_BACKUP_VERIFIED"
echo "environment=staging"
echo "production_write=false"
echo "container=${FIXED_STAGING_DB_CONTAINER}"
echo "backup_file=${DUMP_PATH}"
echo "sha256_file=${SHA_PATH}"
echo "table_data_entries=${TABLE_COUNT}"
cat "${SHA_PATH}"
