#!/bin/bash
set -euo pipefail

# Weekly backup of casa to emo-server's data disk, which the cloud sync (IDrive)
# uploads.
#
# What it saves, in $BACKUP_ROOT/<date>/:
#   - codebase.tar.gz   the project folder, including .env and media/ (the video
#                       thumbnails, which exist only on the server)
#   - venv.tar.gz       the virtualenv
#   - one .sql.gz for each of casa's two databases
# After a successful backup, it deletes casa's backups older than $KEEP_DAYS days.
#
# Setup (once, as leo):
#   1. Add both databases to ~/.pgpass, with the passwords from casa's .env
#      (CASA_DB_PASS and AI_LAB_DB_PASS), then run: chmod 600 ~/.pgpass
#          localhost:5432:django_project2:django_user:<password>
#          localhost:5432:ai_lab:ai_lab_user:<password>
#   2. Run it once by hand: bash ~/workspace/casa/weekly_casa_backup.sh
#   3. Add to leo's crontab (04:00 every Sunday):
#      0 4 * * 0 bash /home/leo/workspace/casa/weekly_casa_backup.sh >> /home/leo/backup-casa.log 2>&1
#
# Restore a database (into a new, empty one; for ai_lab, first run
# CREATE EXTENSION vector; in it as the postgres user):
#   gunzip -c ai_lab_db.sql.gz | psql -h localhost -U ai_lab_user ai_lab

# CONFIGURATION
DATE=$(date +%F)
PROJECT_NAME="casa"
PROJECT_DIR="/home/leo/workspace/$PROJECT_NAME"
VENV_DIR="$PROJECT_DIR/.venv"
BACKUP_DIR="/tmp/${PROJECT_NAME}_backup_$DATE"
DATA_DISK="/mnt/server_backups"
# Keep this outside $DATA_DISK/file_share: that folder is the Samba share, which
# allows guests, and these backups contain .env and the databases.
BACKUP_ROOT="$DATA_DISK/casa_backups"
DEST_DIR="$BACKUP_ROOT/$DATE"
KEEP_DAYS=90
DB1_NAME="django_project2"
DB1_USER="django_user"
DB2_NAME="ai_lab"
DB2_USER="ai_lab_user"

# If the data disk isn't mounted, this path is a plain folder on the OS disk,
# which would fill up without the backups ever reaching the cloud.
mountpoint -q "$DATA_DISK" || { echo "$(date '+%F %T') Backup failed: $DATA_DISK is not mounted" >&2; exit 1; }

# Prepare, and remove the temporary copies however the script exits
umask 077   # only leo can read the copy in /tmp
rm -rf "$BACKUP_DIR"
mkdir -p "$BACKUP_DIR"
trap 'rm -rf "$BACKUP_DIR" "$DEST_DIR.partial"' EXIT
trap 'echo "$(date "+%F %T") Backup script failed at line $LINENO" >&2' ERR

# Backup codebase (excluding the venv, logs, and collected static files)
# The ./ limits an exclude to the top level: a plain 'static' would also drop
# the apps' own static folders (core/static, video_pipeline/static), which are
# source code. The --exclude options must come before -C and the folder.
tar -czf "$BACKUP_DIR/codebase.tar.gz" \
  --exclude='./.venv' \
  --exclude='./static' \
  --exclude='__pycache__' \
  --exclude='*.log' \
  -C "$PROJECT_DIR" .

# Backup virtualenv
tar -czf "$BACKUP_DIR/venv.tar.gz" -C "$VENV_DIR" .

# Backup PostgreSQL databases using .pgpass
# --no-password: fail if .pgpass has no matching entry, instead of asking.
pg_dump --no-password -U "$DB1_USER" --host=localhost "$DB1_NAME" | gzip > "$BACKUP_DIR/${DB1_NAME}_db.sql.gz"
pg_dump --no-password -U "$DB2_USER" --host=localhost "$DB2_NAME" | gzip > "$BACKUP_DIR/${DB2_NAME}_db.sql.gz"

# Copy to the data disk under a temporary name, then rename, so a dated folder
# is always a complete backup. Running it twice in a day replaces that day's.
mkdir -p "$BACKUP_ROOT"
rm -rf "$DEST_DIR.partial"
cp -r "$BACKUP_DIR" "$DEST_DIR.partial"
rm -rf "$DEST_DIR"
mv "$DEST_DIR.partial" "$DEST_DIR"

echo "Casa backup complete: $DATE" >> ~/backup.log

# Delete old backups. This runs only after a successful backup, so if backups
# start failing, the last good ones are kept. The age comes from the folder's
# name, and anything not named like a date is left alone.
CUTOFF=$(date -d "$KEEP_DAYS days ago" +%F)
for dir in "$BACKUP_ROOT"/[0-9][0-9][0-9][0-9]-[0-9][0-9]-[0-9][0-9]; do
  if [[ -d "$dir" && "$(basename "$dir")" < "$CUTOFF" ]]; then
    rm -rf "$dir"
    echo "$(date '+%F %T') Deleted old backup: $dir"
  fi
done
