# Repair the NetAlertX device database

Repair NetAlertX's `Devices` table when a device has a non-text `devName` (stored as SQLite floating-point infinity). That makes PHP emit bare `Infinity`, which breaks `table_devices.json` and leaves the WebUI stuck on its "Loading" spinner. `/diagnose-netalertx` Step 5.5 finds this condition; run that first if it hasn't been run.

This command **writes to the HA host**: it stops the NetAlertX add-on, replaces its database, and restarts it. Get the user's go-ahead before Step 3, naming those actions. Everything before Step 3 is read-only.

`sqlite3` and `python3` are not available on the HA SSH host, so the repair happens on a local copy and is uploaded back.

## Step 1 — Load connection details

Read `config.yaml` for `home_assistant.host` → `HA_HOST` and `home_assistant.ssh_key_path` → `SSH_KEY`.

```bash
DB=/app_configs/db21ed7f_netalertx_fa/db
SLUG=db21ed7f_netalertx_fa
SSH="ssh -i $SSH_KEY -o StrictHostKeyChecking=no root@$HA_HOST"
SCP="scp -i $SSH_KEY -o StrictHostKeyChecking=no"
```

## Step 2 — Confirm the problem (read-only)

```bash
curl -s "http://$HA_HOST:20211/php/server/query_json.php?file=table_devices.json&nocache=1" \
  | grep -c 'Infinity\|NaN'
```

A count of 0 means this is not the problem: stop and report back. Otherwise, show the user which devices are affected (`/diagnose-netalertx` Step 5.5 Check 2) and ask what each `devName` should become. `''` lets NetAlertX auto-name the device.

## Step 3 — Stop the add-on, then copy the database

Stop first so nothing writes to the database while it is copied. Copy the WAL too: it holds writes not yet merged into `app.db`. Keep an untouched copy of the originals for rollback.

```bash
$SSH "ha apps stop $SLUG"

WORK=$(mktemp -d -t netalertx-repair)
mkdir "$WORK/original"
$SCP root@$HA_HOST:$DB/app.db "$WORK/original/app.db"
$SCP root@$HA_HOST:$DB/app.db-wal "$WORK/original/app.db-wal" 2>/dev/null || true
cp -p "$WORK"/original/* "$WORK/"
echo "Originals kept in $WORK/original"
```

If the first copy fails, start the add-on again (`$SSH "ha apps start $SLUG"`) and stop here.

## Step 4 — Repair the local copy

Opening the copy with its WAL alongside merges those writes in; closing the connection checkpoints them into `app.db`.

```bash
python3 -c "
import sqlite3, sys
conn = sqlite3.connect(sys.argv[1])
cur = conn.cursor()
cur.execute(\"UPDATE Devices SET devName = '' WHERE typeof(devName) != 'text'\")
print('Fixed rows:', cur.rowcount)
conn.commit()
cur.execute('PRAGMA wal_checkpoint(TRUNCATE)')
print('Integrity:', cur.execute('PRAGMA integrity_check').fetchone()[0])
print('Remaining non-text devName:', cur.execute(\"SELECT count(*) FROM Devices WHERE typeof(devName) != 'text'\").fetchone()[0])
conn.close()
" "$WORK/app.db"
```

Replace `''` with the names the user chose (one `UPDATE … WHERE devMac = ?` per device) if they gave names. Continue only if integrity is `ok` and nothing non-text remains. Otherwise start the add-on with the untouched database and report back.

## Step 5 — Upload, clear the stale WAL/SHM, restart

The old `-wal`/`-shm` files on the host belong to the old database and must go; their contents are already in the repaired copy.

```bash
$SCP "$WORK/app.db" root@$HA_HOST:$DB/app.db.new
$SSH "mv $DB/app.db.new $DB/app.db && rm -f $DB/app.db-wal $DB/app.db-shm"
$SSH "ha apps start $SLUG"
```

## Step 6 — Verify

```bash
sleep 8
curl -s "http://$HA_HOST:20211/php/server/query_json.php?file=table_devices.json&nocache=1" \
  | python3 -c "import sys,json; d=json.loads(sys.stdin.read()); print(f'OK: {len(d[\"data\"])} devices')"
```

Then confirm the WebUI loads past the spinner.

## Rollback

If the add-on fails to start or the data looks wrong, restore the originals from Step 3:

```bash
$SSH "ha apps stop $SLUG"
$SSH "rm -f $DB/app.db-wal $DB/app.db-shm"
$SCP "$WORK/original/app.db" root@$HA_HOST:$DB/app.db
[ -f "$WORK/original/app.db-wal" ] && $SCP "$WORK/original/app.db-wal" root@$HA_HOST:$DB/app.db-wal
$SSH "ha apps start $SLUG"
```

Report what changed, the path of the kept originals (`$WORK/original`), and the verification result.
