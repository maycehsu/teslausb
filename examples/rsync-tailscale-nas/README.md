# TeslaUSB over Tailscale + rsync to a NAS (example)

> 繁體中文說明在下半部 / Traditional Chinese below.

This folder documents a real-world deployment of TeslaUSB that differs from the "standard" one, plus the hook
scripts that make it observable. **No file under `run/` or `setup/` was changed in this branch.** On the Pi,
only two upstream hook stubs were edited (see "What was modified"), and the branch ships them as examples.

## Why this setup differs from the default

| | Default scenario | This deployment |
|---|---|---|
| Hardware | Pi Zero W / Pi 4 / etc. | **Raspberry Pi Zero 2 W** (quad-core, 512 MB RAM; same size as the Zero W but much faster for hashing/ssh/rsync), 256 GB microSD, `CAM_SIZE=100G` |
| Wi-Fi | encrypted home network | **open (unencrypted) community SSID** while parked, plus an encrypted home network and a phone hotspot |
| Archive | `ARCHIVE_SYSTEM=cifs` (Samba share on the LAN) | **`ARCHIVE_SYSTEM=rsync` to a Synology NAS over Tailscale** |
| Sentry/awake | Tessie / TeslaFi / keep-awake options | BLE (`tesla-control`) with `SENTRY_CASE=2` |

### Why Tailscale + rsync instead of an SMB share
* On an **open Wi-Fi network nothing is encrypted at layer 2**. SMB/CIFS credentials and video would cross that network
  in a form that depends on SMB negotiation and the NAS configuration. rsync-over-SSH is encrypted end to end, and
  Tailscale (WireGuard) adds a second encrypted tunnel that does not care which network the Pi is on.
* The NAS only needs to be reachable at its Tailscale address. The same configuration works on the home Wi-Fi, the open
  community Wi-Fi and a phone hotspot, with no port forwarding and no VPN to the home router.
* rsync skips what is already on the NAS and can simply be restarted after a drop; weak
  Wi-Fi (about -80 dBm at the parking spot) and sudden power loss are normal here.
* The NAS side is a locked-down SSH key (`from=` + `command=` forced command), not a general login, which also lets the NAS
  log every connection (see the dashboard project).

### Non-secret `teslausb_setup_variables.conf` settings used
```
export CAM_SIZE=100G
export TIME_ZONE="Asia/Taipei"
export ARCHIVE_SYSTEM=rsync
export RSYNC_USER=<nas user>
export RSYNC_SERVER=<nas tailscale ip>
export RSYNC_PATH=/volume1/video/TeslaCam
export ARCHIVE_SAVEDCLIPS=true
export ARCHIVE_SENTRYCLIPS=true
export ARCHIVE_RECENTCLIPS=false
export SENTRY_CASE=2
export TESLA_BLE_VIN=<your VIN>      # keep private
```
Optional: to keep an already paired BLE key across a re-flash, put it on bootfs (next to `teslausb_setup_variables.conf`) as
`ble_key_private.pem` (plus optionally `ble_key_public.pem`). First-boot setup installs it into `/root/.ble/` (private key 0600)
and deletes the bootfs copies; it never replaces an existing `/root/.ble/key_private.pem`.
Wi-Fi passwords, the VIN, SSH/BLE keys and the NAS address belong in your own config only; never commit them.

## What was modified on the Pi relative to upstream (v5.2 / main-dev, image 2025-02-03)
* `/root/bin/connect-archive.sh` and `/root/bin/disconnect-archive.sh`. In upstream
  (`run/rsync_archive/connect-archive.sh`, `disconnect-archive.sh`) they are empty user hooks containing only
  `# Nothing to do.`. They now call `/mutable/teslausb-monitor/mark.sh`. Originals were backed up before the change.
  The versions used are in `hooks/`.
* Optional (added 2026-12-14): `/root/bin/archive-clips.sh` is upstream's file plus one line that calls
  `/mutable/teslausb-monitor/plan.sh` before each rsync (`hooks/archive-clips.sh`; the diff to upstream is that line only).
  `plan.sh` does a `--dry-run` of the same transfer and sends the planned file list to the NAS monitor (see "Upload plan" below).
* Everything else (`archiveloop`, `awake_start`, snapshot and archive scripts) is the stock upstream code. The setup file was
  edited for the settings above; BLE support was installed the same way upstream `configure.sh` does it.
* The extra tools live outside the upstream tree, in `/mutable/teslausb-monitor/` (the writable partition):
  `mark.sh`, `chime.sh`, `wifilog.sh`, `wifipush.sh` (copies in `pi/`).
  They talk to the NAS through a forced-command wrapper; see https://github.com/maycehsu/teslausb-monitor .

> Note: the Pi was offline when this branch was prepared, so the byte-for-byte comparison with upstream could not be
> re-run; the list above comes from the backups and notes made at the time of each change.

## Install on a Pi
```
/root/bin/remountfs_rw
install -m 755 examples/rsync-tailscale-nas/hooks/connect-archive.sh    /root/bin/connect-archive.sh
install -m 755 examples/rsync-tailscale-nas/hooks/disconnect-archive.sh /root/bin/disconnect-archive.sh
install -m 755 examples/rsync-tailscale-nas/hooks/archive-clips.sh      /root/bin/archive-clips.sh   # optional: upload plan
mkdir -p /mutable/teslausb-monitor
install -m 755 examples/rsync-tailscale-nas/pi/*.sh /mutable/teslausb-monitor/
# optional Wi-Fi logger: set NAS_IP in the unit, then
cp examples/rsync-tailscale-nas/pi/teslausb-wifilog.service /etc/systemd/system/ && systemctl enable --now teslausb-wifilog
```
The hooks are best-effort and always exit 0, so they cannot break archiving.

## Upload plan (what is about to be uploaded, and how complete it got)
Before every rsync, `plan.sh` runs the same rsync with `--dry-run --out-format='PLAN|%i|%l|%n'` (nothing is sent or removed),
and pushes a manifest `{"v":1,"created":<epoch>,"files":[[name,size,kind],...]}` to the NAS (`ssh <nas> "teslausb-plan push"`).
Kinds: `N` new on the NAS, `U` exists with a different size (both need data), `T` exists with the same size and only a different
time stamp. Every new snapshot has new file time stamps, so after an interrupted upload the retry lists the files that already
arrived as `T` (rsync re-reads them to compare, but sends no data). They are shown apart and are not counted as uploaded data.
The monitor compares the manifest with the files rsync finished (rsync logs a file only after all of its data arrived, so
the file that was in flight when the link dropped is never counted) and shows planned vs completed files and bytes.
The plan never blocks or fails the upload: a failed dry run simply means no plan for that attempt.

---

# 繁體中文

這個資料夾記錄一套與預設用法不同的 TeslaUSB 實際部署，以及讓它「看得見」的掛勾腳本。**這個分支沒有改動 `run/` 或 `setup/` 底下的任何上游檔案。**
Pi 上只改了兩個上游留給使用者自訂的空殼掛勾（見下方），本分支把它們放在 `hooks/` 當範例。

## 為什麼和預設情境不同
* **硬體：** Raspberry Pi Zero 2 W（四核心、512 MB，尺寸與 Zero W 相同但快很多），256 GB microSD。
* **網路：** 預設情境是加密的家用 Wi-Fi 搭配 Samba（CIFS）分享。我的車位只有**無加密的社區 Wi-Fi**，另外有加密的家用 Wi-Fi 與手機熱點。
* **為什麼用 Tailscale + rsync，不用 Samba：** 無加密網路上，SMB 的安全性取決於協商與 NAS 設定；rsync over SSH 本身就是端對端加密，
  Tailscale（WireGuard）再多一層隧道，不管 Pi 接在哪個網路都一樣能連到 NAS，不用開埠轉發。訊號弱（車位約 -80 dBm）又常斷時，
  rsync 只傳尚未存在的檔案、斷線後重跑即可；NAS 端用受限制的 SSH 金鑰（from= 加強制指令），可以順便記錄每次連線。
* **非機敏設定：** 見上方英文區的設定檔範例（ARCHIVE_SYSTEM=rsync、SENTRY_CASE=2 等）。Wi-Fi 密碼、VIN、金鑰請放在自己的設定，不要上傳。

## 相對上游改了什麼
* 只有 `/root/bin/connect-archive.sh`、`/root/bin/disconnect-archive.sh` 兩個空殼掛勾，改成呼叫 `/mutable/teslausb-monitor/mark.sh`。其他上游程式維持原樣。
* 額外工具都放在可寫分割區 `/mutable/teslausb-monitor/`，儀表板專案在 https://github.com/maycehsu/teslausb-monitor 。
* 準備這個分支時 Pi 離線，無法再做逐位元組的比對，清單來自當時修改前的備份與紀錄。
* 選用（2026-12-14 新增）：`/root/bin/archive-clips.sh` 為上游檔案加一行，在每次 rsync 前呼叫 `/mutable/teslausb-monitor/plan.sh`（見下方「上傳計畫」）。

## 上傳計畫（傳之前先回報「準備傳什麼」，傳完後看完整度）
`archive-clips.sh`（`hooks/archive-clips.sh`，與上游只差一行）在每次 rsync 前呼叫 `plan.sh`：用相同參數加 `--dry-run` 算出這次會傳哪些檔案
（不會傳資料、不會刪來源），整理成清單（檔名、大小、種類 N=NAS 沒有、U=大小不同、T=NAS 已有、只有時間戳不同）送到 NAS 的監控。
每次快照的檔案時間戳都是新的，所以中斷後重傳時，先前已傳完的檔案會以 T 出現（rsync 會讀檔比對但不重送資料），監控會另外標示、不算進上傳量。
監控把清單與 rsync 實際「完整收完」的檔案比對（rsync 在檔案收完後才記錄，被中斷的那一個不會算），顯示預計與完成的檔案數、容量與百分比。
計畫失敗不影響上傳。

## Resume and size-only (2026-12-14)
The real rsync in `hooks/archive-clips.sh` now also passes `--size-only --partial-dir="$PARTIAL_DIR"` (default `$(dirname "$RSYNC_PATH")/.teslausb-partial`, an absolute
path on the NAS outside the TeslaCam tree; override with `RSYNC_PARTIAL_DIR`). A cut-off file is resumed on the next run and never appears half-written in TeslaCam;
same-size files are skipped without a time-stamp re-check. `pi/plan.sh` uses the same flags in its dry run so the plan matches what is really sent.

