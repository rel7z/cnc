# CNC Workers

Program mandiri untuk deploy worker DigitalOcean, membagi file, upload Google
Drive, dan combine hasil. Semua file program ada dalam satu folder.

1. Edit **deploy.json** untuk jumlah worker, region, dan ukuran VPS.
2. Edit **cnc-drive-settings.json** untuk folder/file yang dipantau dan combine.
3. Klik dua kali **Deploy.command**, atau buka **CNC Workers.command**.

Satu alur deploy otomatis membuat VPS, memasang Drive beserta proteksi systemd,
memverifikasi upload/readback dummy, memasang SNMPv3, dan memuat dashboard Mac.
Ready hanya dicetak setelah seluruh worker mengirim metrik live. Patch/proteksi
tidak perlu dijalankan manual. SNMP mencoba TCP otomatis jika UDP timeout; kedua
transport tetap memakai authPriv SHA-256/AES. Layanan login Mac dicoba ulang jika
bootstrap launchd sementara belum siap.

**Apply-Settings.command** menerapkan JSON folder/combine ke worker yang sudah
ada. **Deploy.command** melakukan provisioning dan menerapkan JSON yang sama.
Setelah Apply-Settings atau Deploy berhasil, watcher login Mac menerapkan perubahan
JSON yang valid secara otomatis (poll 2 detik, dua pembacaan stabil). Mac harus
menyala dan memiliki koneksi SSH untuk menerapkan edit berikutnya; uploader VPS
terus berjalan memakai konfigurasi terakhir ketika Mac mati. Worker yang gagal
dihubungi dicoba lagi setiap 30 detik. JSON tidak valid tidak diterapkan.
Menu Preview tidak mengubah server.

Uploader memeriksa perubahan worker.json setiap 0,5 detik saat menunggu maupun
upload. Upload dengan konfigurasi lama dibatalkan, snapshot dibersihkan, lalu
siklus dimulai dengan konfigurasi baru. File sumber tetap disimpan. Penyalinan
snapshot dan penggabungan lokal yang sedang berjalan selesai sebelum reload;
transfer berikutnya selalu memeriksa konfigurasi lebih dulu.

Patch kode uploader pada fleet yang sudah ada tanpa provisioning:

```sh
python3 infra/worker_drive.py patch
python3 infra/worker_drive.py install-watch --watch-file cnc-drive-settings.json
```

Patch hanya mengganti worker_drive_agent.py dan restart cnc-drive.service;
konfigurasi, credential, monitoring, dan pekerjaan worker tidak diubah. Upload
yang terputus oleh restart pertama dicoba lagi pada siklus baru. Backup kode
lama disimpan di /etc/cnc-drive/backups/agent-<timestamp>/; SHA-256 kode terpasang
diverifikasi. Hasil per worker disimpan privat di Application Support.
Watcher settings hanya mengirim sources/combine, mempertahankan tujuan Drive
dan credential. Backup konfigurasi disimpan sebelum setiap penerapan.
Jika instalasi lama gagal dengan `invalid_client` / `The provided client secret
is invalid`, pulihkan kredensial dari profil privat tersimpan tanpa provisioning:

```sh
python3 infra/worker_drive.py repair-credentials
python3 infra/worker_drive.py verify-drive-dummy
```

Perintah ini memvalidasi profil dengan refresh Google, memperbarui hanya OAuth
client_id/client_secret/token, menyimpan backup privat, lalu restart uploader.
Folder tujuan, sources, dan remote lain tetap dipertahankan. Installer menulis
client_secret sebagai opsi string OAuth sesuai format rclone, tanpa `obscure`:
https://rclone.org/drive/#drive-client-secret

verify-drive-dummy mengunggah satu file CNC-DUMMY-*.txt per worker ke subfolder
_cnc_dummy_checks, kemudian membaca ulang hanya file dummy itu dan mencocokkan
SHA-256. Folder/file pantauan asli tidak dibuka. File dummy Drive dipertahankan
agar hasil dapat dilihat pemilik; sumber dummy temporary dibersihkan.

Log watcher ada di Application Support/CNC Workers/drive-settings-watcher.log.
LaunchAgent: ~/Library/LaunchAgents/com.cnc.workers-drive-settings.plist.


## Folder dan combine

```json
{
  "sources": [
    {"directory": "/root/hasil", "include": ["*.txt"], "prefix": "hasil"},
    {"directory": "/root/output", "include": ["x.txt"], "rename": {"x.txt": "apalah.txt"}}
  ],
  "combine": {
    "enabled": true,
    "publisher": "cnc-worker-01",
    "folder": "combine",
    "include": ["*.txt"],
    "deduplicate": false
  }
}
```

Folder harus ada di VPS. Hanya file langsung dalam folder yang dipantau, tanpa
symlink/subfolder. `prefix` menentukan subfolder Drive, bukan folder Linux.
`rename` mengubah nama upload, tanpa mengganti file lokal. `exclude` dapat
berisi pola seperti `*.tmp.txt`. Konfigurasi yang bertabrakan ditolak.

Combine berjalan pada satu worker yang dipilih, menggabungkan file bernama sama
dari semua worker menjadi `combine/<nama-file>`. Original tetap disimpan.
`deduplicate: true` menghapus baris sama dengan SQLite di disk. Setiap siklus
membangun ulang hasil; retry tidak menambahkan isi berulang. Jika pengambilan
dari satu worker gagal, hasil lama dipertahankan. Jika publisher mati, upload
original tetap berjalan; combine menunggu publisher pulih/diganti.

## Deploy dan credential

Dibutuhkan Python 3, OpenSSH, dan rclone (pada Mac tersedia melalui Homebrew).
Deploy memasang rclone lokal jika Homebrew tersedia, memakai key SSH tersimpan
atau membuat key bootstrap internal, mengaktifkan login password, dan memasang
uploader di VPS. Password root diminta sekali jika belum tersimpan, lalu dipakai
ulang untuk deployment berikutnya. Login diverifikasi tanpa key. Token DigitalOcean hanya
diminta jika belum tersimpan. Google memakai profil privat yang telah dihubungkan
sekali. Profil Google yang belum ada atau izinnya habis harus dipulihkan/login
sebelum deploy; program tidak menjanjikan akses Google yang tak bisa dicabut.

CSV berisi password dan disimpan dengan izin privat. File password asli di
`CNC Workers/worker-password.json` tidak masuk project atau Git.

Credential dan runtime tetap di `~/Library/Application Support/CNC Workers/`
dan profil Google di `~/Library/Application Support/CNC Manager/`, terpisah dari
folder project/Git. Jangan commit token, key SSH, rclone.conf, atau profil OAuth.
Pada Mac ini credential sebelumnya otomatis dipakai; cloning ke komputer lain
memerlukan credential privatnya sendiri.

`fleet: "current"` memakai state fleet yang sama, jadi retry tidak membuat VPS
ganda. Untuk fleet tambahan, pilih nama `fleet` baru secara eksplisit. VPS lama
tidak dihapus. Ukuran default 8 GB / 4 vCPU ditawarkan sekitar US$48/node/bulan;
provisioner menolak plan di atas US$48/node. Sepuluh node sekitar US$480/bulan.

Uploader berjalan dengan systemd pada worker, menyala saat boot dan restart
setelah proses gagal. Mac boleh mati setelah deploy. File distribusi tetap di
`/root/<nama-file>`; rollback dipertahankan. Folder Drive dipisahkan per worker
dan dipin berdasarkan ID agar tidak bertabrakan.

## Terminal

```sh
python3 infra/worker_app.py preview
python3 infra/worker_app.py deploy
python3 infra/worker_drive.py configure --watch-file cnc-drive-settings.json
python3 infra/worker_fleet.py send /path/wordpress.txt --split
python3 infra/worker_fleet.py resume TRANSFER_ID
python3 infra/worker_fleet.py termius
```

CSV Termius dan SecureCRT ada di `~/Downloads/CNC Workers/`.

Untuk Termius: **Hosts → New Host ▾ → Import → CSV → Skip download**, pilih
`cnc-workers.csv`, lalu **Continue**. Header mengikuti template Termius persis:
`Groups,Label,Tags,Hostname/IP,Protocol,Port,Username,Password`. Protocol berisi
`ssh`; Username/Password otomatis diisi dari preferensi privat. Pilih group
**CNC Workers Password** setelah impor; tidak perlu memilih key. CSV yang sama
juga diperbarui di `~/Desktop/termius_import.csv`. Jangan pilih sumber SecureCRT
untuk CSV Termius; sumber SecureCRT pada Termius meminta file XML.

Menu juga menyediakan cek koneksi dan Drive.

## Tests

```sh
PYTHONPATH=infra python3 -m unittest infra/test_worker_password.py infra/test_worker_app.py infra/test_worker_drive_combine.py infra/test_worker_drive.py infra/test_worker_fleet.py infra/test_worker_fleet_do.py infra/test_en_micro_source.py
```

Tes uploader/combine memakai backend rclone lokal dan direktori temporary,
tanpa akses Google maupun worker produksi. Jika rclone belum ada, tes khusus
backend lokal dilewati.

## Traffic UI di Mac

Buka **Traffic.command** untuk satu UI: total download/upload semua VPS, grafik
10 menit, rincian per worker, filter, urutan traffic tertinggi, dan satuan MB/s
atau Mbps. UI hanya bind ke localhost; port awal 8765 dan otomatis berpindah jika
sedang dipakai. Membuka launcher lagi memakai proses yang sudah berjalan.

Monitoring dipasang otomatis pada deploy berikutnya (`monitoring` default true
pada `deploy.json`). Agent memakai satu service `snmpd` per worker, enabled saat
boot, restart otomatis, SNMPv3 SHA-256/AES authPriv read-only di UDP/TCP 161. Password
monitoring acak disimpan privat di application support, bukan Git atau UI.
SNMP v1/v2 community tidak dipasang. Trafik live dibaca dari counter interface
rute default melalui satu sampler read-only; cache sampler satu detik.

```sh
python3 infra/worker_snmp.py                 # install/repair agents
python3 infra/worker_traffic.py install       # Mac login service + auto restart
python3 infra/worker_traffic.py start         # open UI / reuse instance
python3 infra/worker_traffic.py stop          # stop Mac UI, leave VPS agents on
```

Mac memantau lewat SNMP langsung, tanpa tunnel atau sesi SSH terus-menerus.
SSH hanya dipakai saat memasang agent. Jika ada firewall provider tambahan,
UDP/TCP 161 harus dapat dicapai dari Mac. Kredensial SNMPv3 tetap diperlukan untuk
membaca metrics. Service dan antrean kerja lain tidak direstart oleh installer.

RX adalah data masuk ke VPS; TX adalah data keluar. Angka mencakup seluruh
service yang melewati interface utama, bukan detail per program. Transfer di
UI dihitung sejak monitor mulai; histori grafik ada di memori dan direset saat
proses monitor restart. Counter reset/reboot diberi baseline baru tanpa spike.
Worker yang terputus ditandai stale/offline; agregat rate menghitung worker yang
mengirim data fresh. Ketika Mac mati, agent VPS tetap hidup tetapi UI tidak
mengumpulkan histori baru. Timestamp UI memakai WIB.

Combine aktif pada cnc-worker-01 dengan folder Drive `combine`. Folder dibuat
meskipun belum ada input; sources dan file asli tetap dipertahankan.
Perbaikan kode combiner pada fleet yang sudah ada dapat diterapkan tanpa
provisioning dengan `python3 infra/worker_drive.py patch-combiner`; backup kode
dan checksum tersimpan privat di Application Support/CNC Workers.

## Jump host untuk Drive

Jika SSH langsung ke worker tidak stabil, gunakan worker yang masih terhubung:

```sh
python3 infra/worker_drive.py set-jump-host --jump-host cnc-worker-02 --watch-file cnc-drive-settings.json
```

Installer, patch, penerapan settings, dan status Drive memakai rute SSH ini.
Jump host sendiri tetap diakses langsung sehingga tidak terjadi rekursi. Host key
kedua koneksi tetap diverifikasi. Pengaturan privat disimpan di Application
Support/CNC Workers/drive-ssh.json, terikat fleet_id dan bertahan saat pembaruan
worker/aplikasi. Kredensial tidak ditulis di argumen atau repository. Untuk
menonaktifkan: `python3 infra/worker_drive.py set-jump-host --jump-host none`.
Monitoring dan provisioning worker tetap memakai koneksi yang sudah ada.
Dengan --watch-file, watcher Mac dimuat ulang memakai rute baru tanpa menerapkan
ulang JSON pada startup, sehingga edit langsung di server dipertahankan. Edit
JSON Desktop berikutnya tetap diterapkan otomatis seperti biasa.

## Perlindungan layanan Drive

`python3 infra/worker_drive.py protect-service` memasang kode agent, unit systemd,
dan cncdrive.slice tanpa mengganti worker.json atau rclone.conf. Backup dipertahankan;
unit diverifikasi sebelum reload, lalu checksum, properti service, dan memory.low
kernel diperiksa. Validasi gagal mengembalikan artefak sebelumnya.

Drive memiliki slice tersendiri: CPU/IO weight 500, memory.min 64 MiB dan memory.low
128 MiB pada slice serta service, memory.high 512 MiB dan memory.max 1 GiB.
OOMScoreAdjust -500 mengurangi peluang dipilih kernel OOM killer; cgroup OOM
mematikan grup Drive lalu systemd memulai ulang. Restart=always tidak dibatasi
StartLimit. Service enabled saat boot. Sumber tetap tersedia untuk retry.

Filesystem read-only di luar /etc/cnc-drive, /var/lib/cnc-drive dan private /tmp.
Home hanya bisa dibaca; tidak ada privilege escalation, akses kernel/control group
atau perangkat fisik. Capability dibatasi untuk membaca sumber yang diizinkan.

SIGTERM menyelesaikan transfer aktif sebelum keluar dan tidak memulai transfer
berikutnya. KillMode=mixed dan TimeoutStopSec=660 memberi waktu untuk transfer
berbatas 600 detik beserta cleanup; systemd tetap dapat menghentikan proses macet.
Kegagalan jaringan/Google tetap dilaporkan dan dicoba ulang tanpa menghapus sumber.

`python3 infra/worker_drive.py verify-service` membuat unit systemd terisolasi
berproperti sama untuk memeriksa: upload/readback dummy ke Google, penolakan
write di /etc, restart setelah crash, dan drain SIGTERM. Timer cleanup independen
membatasi unit tes jika SSH putus. Service produksi tidak dimatikan oleh tes.
Hanya sumber dummy yang dibuka, hasil checksum disimpan privat di Application Support.

Pemulihan: file sumber yang hilang/tidak terbaca dicatat sebagai source_unavailable
dan file berikutnya tetap diproses. Konfigurasi client SNMP ditulis atomik dengan
mode 0600. Layanan SNMP restart otomatis tanpa batas start-rate, termasuk setelah
OOM, dan menunggu network-online. SNMPv3 authPriv SHA-256/AES tetap wajib.

Pada deploy, Drive dipasang sebelum verifikasi SNMP agar timeout monitoring tidak
menghalangi pemulihan Drive. Status ready tetap menunggu pemeriksaan monitoring.

Runtime dashboard dipasang otomatis ke Application Support/CNC Workers/traffic-runtime/
dengan versi berbasis isi. LaunchAgent memakai salinan mandiri ini sehingga penghapusan
folder distribusi Desktop tidak memutus halaman atau startup berikutnya. HTML dimuat
sekali ke memori; /health mengembalikan 503 jika aset tidak tersedia saat startup.
Versi runtime sebelumnya tetap disimpan untuk rollback.
