# QNAP HDD Sleep

QTS keeps waking HDDs from sleep. The fix:

1. **Disable swap** (`swapoff -a`) – swap accesses wake up disks.
2. **Remove HDDs from the system RAIDs md9 and md13** (`mdadm --fail`) – QTS
   then no longer touches these disks and they can spin down.
3. **Force the HDDs into standby** (`hdparm -Y`) – if a disk was woken up by a
   recent access, it is put back to sleep immediately, even when the RAID
   configuration is already correct.

SSDs and NVMe devices always **stay** in the RAIDs.

## Files

| File | Description |
|---|---|
| `hdd_sleep.py` | General script with `start` / `stop` / `status` (Python 2.7 + 3.x) |
| `hdd_sleep.conf.json` | Optional configuration (sample file) |

## Problem: changing device names

Scripts that hardcode device names (`/dev/sda`, `/dev/sdb`, …) break as soon as
these names change after reboots or OS updates. `hdd_sleep.py` **resolves the
names at every run**:

* **HDD detection** via `/sys/block/<dev>/queue/rotational == 1`
* **Exclusion** via model patterns (`ssd_model_patterns`, default: `SSD`, `NVME`)
* NVMe devices are never touched at all
* The partition per array comes from the configuration
  (`md9 → partition 1`, `md13 → partition 4` – the QTS system partition layout)

The script is therefore immune to renaming – no maintenance needed.

### Devices that are never touched

* NVMe devices
* Devices reporting `rotational=0` (SSDs)
* Devices matching `keep_models` – the default protects **`USB DISK MODULE`**,
  the QTS boot device. It reports `rotational=1` (and `hdparm -i` shows no
  info), is not part of any RAID, and must never be attacked.

## Usage

```sh
# Show the current state (no root required)
./hdd_sleep.py status

# Enable HDD sleep: swapoff -a + remove HDDs from md9/md13 + hdparm -Y (root!)
./hdd_sleep.py start

# Put the HDDs back into the RAIDs (root!)
# Note: swap stays disabled as intended
./hdd_sleep.py stop

# Only show what would be done
./hdd_sleep.py start --dry-run

# Use a custom config file
./hdd_sleep.py start -c /etc/config/hdd_sleep.conf.json
```

### Exit codes

| Code | `start`/`stop` | `status` |
|---|---|---|
| 0 | success | HDD sleep **active** |
| 1 | warnings/errors | HDD sleep **inactive** |
| 2 | fatal (e.g. not root) | – |

## Configuration (`hdd_sleep.conf.json`)

Searched in this order:

1. `--config` argument
2. `hdd_sleep.conf.json` next to the script
3. `/etc/config/hdd_sleep.conf.json` (persistent on QNAP)

```json
{
  "arrays": ["md9", "md13"],
  "partition_map": {"md9": 1, "md13": 4},
  "ssd_model_patterns": ["SSD", "NVME"],
  "keep_models": ["USB DISK MODULE"],
  "swapoff_on_start": true,
  "sleep_on_start": true
}
```

* `arrays` – which md arrays are cleaned up
* `partition_map` – which partition per array is removed / re-added
* `ssd_model_patterns` – model substrings that are never removed
* `keep_models` – extra model substrings that always stay in the RAIDs
  (case-insensitive, e.g. boot devices)
* `swapoff_on_start` – set to `false` if `start` should not touch swap
* `sleep_on_start` – default `true`: after the RAID cleanup each HDD is checked
  with `hdparm -C` and forced into standby with `hdparm -Y` if it is still
  active/idle. Disks already in standby are left alone.

> If you ship your own config file, keep `"USB DISK MODULE"` in `keep_models`
> so the boot device stays protected.

## Autostart on QTS

Put the script on a persistent share, e.g.:

```sh
mkdir -p /share/CACHEDEV1_DATA/hdd_sleep
cp hdd_sleep.py hdd_sleep.conf.json /share/CACHEDEV1_DATA/hdd_sleep/
chmod +x /share/CACHEDEV1_DATA/hdd_sleep/hdd_sleep.py
```

Then add it to `/etc/init.d/autorun.sh` (create the file if needed):

```sh
#!/bin/sh
/share/CACHEDEV1_DATA/hdd_sleep/hdd_sleep.py start
```

> Note: `/etc/init.d/autorun.sh` is lost on a QTS firmware update and must be
> recreated afterwards. After every reboot, run `status` to verify that HDD
> sleep is active.

## License

MIT – free to use, modify and redistribute (see [LICENSE](LICENSE)).

## Notes

* `start`/`stop` must run as **root** (except `--dry-run`).
* Step 3 of `start` needs `hdparm`. If it is missing, the RAID cleanup still
  runs, but `start` exits with code 1 so the problem is visible.
* `status` shows the current ATA power state of every HDD (`standby`, `active`,
  `idle` or `unknown`).
* After `stop` swap stays disabled as intended – run `swapon -a` manually if
  needed.
* `status` also warns about HDD partitions not covered by `partition_map`
  (safety net against configuration mistakes).
