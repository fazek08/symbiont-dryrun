#!/usr/bin/env bash
set -euo pipefail

# ==============================================================================
# SYMBIONT V6 GUESTHOUSE - 100% PRODUCTION VERIFIED ZERO-INTERACTION BOOTSTRAP
# - Rolling linux-cachyos-zfs branch + pinned nvidia-open-dkms (615/620 gate)
# - 2x 128 GB NVMe + 8x 900 GB 10.5K SAS HDD (SATA SSD szándékosan kizárva)
# ==============================================================================

USERNAME="${SYM_USER:-developer}"
USER_PASS="${SYM_PASS:-symbiont}"
ROOT_PASS="${SYM_ROOT_PASS:-symbiont}"

HOSTNAME="symbiont-v6"
TARGET="/mnt"
SYSTEM_HOSTID="0x594d4236" # Determinisztikus hostid: "SYMB"

echo "=== [1/7] Előfeltételek és Lemezszám Ellenőrzése ==="
if [[ ! -d /sys/firmware/efi/efivars ]]; then
    echo "FATÁLIS HIBA: A rendszer nem UEFI módban indult el! Kapcsold ki a CSM-et a BIOS-ban."
    exit 1
fi

# 2x 128 GB KingSpec NVMe szűrés (100G - 140G)
mapfile -t RAW_NVMES < <(
    lsblk -dpno NAME,TYPE,TRAN,SIZE -b | \
    awk '$2=="disk" && $3=="nvme" && $4 >= 100*1024^3 && $4 <= 140*1024^3 {print $1}' | \
    sort
)

# 8x 900 GB 10.5K SAS HDD szűrés (ROTA=1)
mapfile -t RAW_SAS < <(
    lsblk -dpno NAME,TYPE,ROTA,SIZE -b | \
    awk '$2=="disk" && $3=="1" && $4 >= 800*1024^3 && $4 <= 950*1024^3 {print $1}' | \
    sort
)

if [[ ${#RAW_NVMES[@]} -ne 2 ]] || [[ ${#RAW_SAS[@]} -ne 8 ]]; then
    echo "HIBA: Nem megfelelő lemezszám! Talált NVMe: ${#RAW_NVMES[@]}/2, SAS: ${#RAW_SAS[@]}/8"
    exit 1
fi

swapoff -a 2>/dev/null || true
umount -R "$TARGET" 2>/dev/null || true
zpool export -af 2>/dev/null || true

pacman -Sy --noconfirm archlinux-keyring cachyos-keyring || true
mkdir -p /etc/zfs
zgenhostid -f "$SYSTEM_HOSTID"

echo "=== [2/7] Meghajtók felderítése (disk/by-id) ==="
resolve_by_id() {
    local dev_node="$1"
    local prefix="$2"
    local real_node
    real_node=$(readlink -f "$dev_node")

    for link in /dev/disk/by-id/"${prefix}"*; do
        [[ -e "$link" && ! "$link" =~ -part[0-9]+$ ]] || continue
        if [[ "$(readlink -f "$link")" == "$real_node" ]]; then
            echo "$link"
            return 0
        fi
    done
    return 1
}

NVME0_BY_ID=$(resolve_by_id "${RAW_NVMES[0]}" "nvme" || resolve_by_id "${RAW_NVMES[0]}" "eui" || echo "${RAW_NVMES[0]}")
NVME1_BY_ID=$(resolve_by_id "${RAW_NVMES[1]}" "nvme" || resolve_by_id "${RAW_NVMES[1]}" "eui" || echo "${RAW_NVMES[1]}")

SAS_BY_ID=()
for dev in "${RAW_SAS[@]}"; do
    id=$(resolve_by_id "$dev" "wwn" 2>/dev/null || resolve_by_id "$dev" "scsi" 2>/dev/null || echo "$dev")
    SAS_BY_ID+=("$id")
done

echo "NVMe 0: $NVME0_BY_ID"
echo "NVMe 1: $NVME1_BY_ID"
echo "SAS lemezek: 8 darab azonosítva. Automatikus indítás..."

echo "=== [3/7] Particionálás és 17.6% Over-Provisioning ==="
ALL_DISKS=("$NVME0_BY_ID" "$NVME1_BY_ID" "${SAS_BY_ID[@]}")
for disk in "${ALL_DISKS[@]}"; do
    zpool labelclear -f "$disk" 2>/dev/null || true
    wipefs -af "$disk"
    sgdisk -Z "$disk"
done

# 2x NVMe particionálás (p1=512M EFI_ZBM, p2=100G NITRO_SPECIAL, p3=2560M POOL_METADATA, p4=2560M ZRAM_WB; 13.74 GiB user OP a flash végén)
for nvme in "$NVME0_BY_ID" "$NVME1_BY_ID"; do
    sgdisk \
        -n 1:1M:+512M -t 1:EF00 -c 1:"EFI_ZBM" \
        -n 2:0:+100G -t 2:BF00 -c 2:"NITRO_SPECIAL" \
        -n 3:0:+2560M -t 3:BF00 -c 3:"POOL_METADATA" \
        -n 4:0:+2560M -t 4:8300 -c 4:"ZRAM_WB" \
        "$nvme"
done

# 8x SAS HDD particionálás (p1=200G nitro stripe külső sáv, p2=maradék pool raidz1 belső sáv)
for sas in "${SAS_BY_ID[@]}"; do
    sgdisk \
        -n 1:1M:+200G -t 1:BF00 -c 1:"NITRO_STRIPE" \
        -n 2:0:0 -t 2:BF00 -c 2:"POOL_RAIDZ1" \
        "$sas"
done

partprobe "${ALL_DISKS[@]}" 2>/dev/null || true
udevadm settle

echo "=== [4/7] ZFS Poolok és Immutable Adathalmazok Létrehozása ==="
NITRO_PARTS=()
for sas in "${SAS_BY_ID[@]}"; do NITRO_PARTS+=("${sas}-part1"); done

# NITRO: ashift=12, normalization=none a Linux Root integritásához
zpool create -f -o ashift=12 \
    -o cachefile=/etc/zfs/zpool.cache \
    -O acltype=posixacl -O xattr=sa -O dnodesize=auto \
    -O normalization=none -O canmount=off \
    -O sync=disabled -O logbias=throughput -O compression=zstd-3 \
    -R "$TARGET" nitro "${NITRO_PARTS[@]}" \
    special mirror "${NVME0_BY_ID}-part2" "${NVME1_BY_ID}-part2"

POOL_PARTS=()
for sas in "${SAS_BY_ID[@]}"; do POOL_PARTS+=("${sas}-part2"); done

# POOL: ashift=12, 7+1 RAIDZ1, Metadata Special VDEV (special_small_blocks=0)
zpool create -f -o ashift=12 \
    -o cachefile=/etc/zfs/zpool.cache \
    -O acltype=posixacl -O xattr=sa -O dnodesize=auto \
    -O normalization=none -O canmount=off -O mountpoint=/pool \
    -O sync=disabled -O logbias=throughput -O compression=zstd-3 \
    -R "$TARGET" pool raidz1 "${POOL_PARTS[@]}" \
    special mirror "${NVME0_BY_ID}-part3" "${NVME1_BY_ID}-part3"

# 1. Host Root létrehozása, csatolása és bootfs rögzítése
zfs create -o mountpoint=none nitro/root
zfs create -o mountpoint=/ -o canmount=noauto -o recordsize=128k -o special_small_blocks=128k nitro/root/cachyos

zfs mount nitro/root/cachyos
zpool set bootfs=nitro/root/cachyos nitro

# 2. Vékony Guest C:\ és Leválasztott Tárolók
zfs create -o mountpoint=/nitro/vm_os -o canmount=on -o recordsize=64k -o compression=zstd-1 -o special_small_blocks=64k nitro/vm_os

# Kizárólag az Adobe Windows-megosztások kapnak formD-t és casesensitivity=insensitive-t
zfs create -o mountpoint=/nitro/win_apps -o canmount=on -o casesensitivity=insensitive -o normalization=formD -o recordsize=128k -o special_small_blocks=128k nitro/win_apps
zfs create -o mountpoint=/nitro/win_appdata_static -o canmount=on -o casesensitivity=insensitive -o normalization=formD -o recordsize=1M -o special_small_blocks=128k nitro/win_appdata_static
zfs create -o mountpoint=/nitro/adobe_scratch -o canmount=on -o casesensitivity=insensitive -o normalization=formD -o recordsize=1M -o compression=zstd-1 -o special_small_blocks=0 nitro/adobe_scratch
zfs create -o mountpoint=/nitro/render_cache -o canmount=on -o casesensitivity=insensitive -o normalization=formD -o recordsize=1M -o compression=lz4 -o special_small_blocks=0 nitro/render_cache
zfs create -o mountpoint=/nitro/creative_projects -o canmount=on -o casesensitivity=insensitive -o normalization=formD -o recordsize=1M -o special_small_blocks=128k nitro/creative_projects
zfs create -o mountpoint=/nitro/downloads -o canmount=on -o recordsize=1M -o special_small_blocks=0 nitro/downloads

# 3. Pool Cold Tier adathalmazok
zfs create -o mountpoint=/pool/creative_projects -o canmount=on -o recordsize=1M -o special_small_blocks=0 pool/creative_projects
zfs create -o mountpoint=/pool/creative_assets -o canmount=on -o casesensitivity=insensitive -o normalization=formD -o recordsize=1M -o special_small_blocks=0 pool/creative_assets
zfs create -o mountpoint=/pool/vault_zpaq -o canmount=on -o recordsize=1M -o special_small_blocks=0 pool/vault_zpaq
zfs create -o mountpoint=/pool/backup_nitro -o canmount=on -o recordsize=1M -o special_small_blocks=0 -o primarycache=metadata pool/backup_nitro
zfs create -o mountpoint=/pool/cold_downloads -o canmount=on -o recordsize=1M -o compression=lz4 -o special_small_blocks=0 pool/cold_downloads

# EFI formázás és csatolás
mkfs.vfat -F32 -n "EFI_ZBM0" "${NVME0_BY_ID}-part1"
mkfs.vfat -F32 -n "EFI_ZBM1" "${NVME1_BY_ID}-part1"
mkdir -p "${TARGET}/boot/efi"
mount "${NVME0_BY_ID}-part1" "${TARGET}/boot/efi"

# ZFSBootMenu kernel paraméterek (nincs globális max_cstate=1, így a fókusz-vezérelt C6-zár működik)
zfs set org.zfsbootmenu:commandline="quiet loglevel=3 spl.spl_hostid=${SYSTEM_HOSTID} split_lock_detect=off intel_iommu=on iommu=pt tsc=reliable clocksource=tsc pcie_aspm=off nvme_core.default_ps_max_latency_us=0 transparent_hugepage=madvise zswap.enabled=0 msr.allow_writes=on nvidia_drm.modeset=1 nvidia_drm.fbdev=1" nitro/root/cachyos

echo "=== [5/7] Csomagtelepítés és Rendszerkonfiguráció ==="
# TBU VÉDELEM: intel-ucode szándékosan kihagyva!
# Rolling ZFS branch: linux-cachyos + linux-cachyos-zfs szabadon rollol, nvidia-open-dkms 615/620 ágra pinnelve.
pacstrap -K "$TARGET" \
    base base-devel linux-cachyos linux-cachyos-headers \
    linux-cachyos-zfs zfs-utils linux-firmware \
    dkms nvidia-open-dkms nvidia-utils \
    efibootmgr mkinitcpio sudo zsh git curl msr-tools ntfs-3g pciutils \
    python rust clang wayland wayland-protocols libxkbcommon libdrm \
    desktop-file-utils gtk-update-icon-cache kdialog libnotify \
    inotify-tools sg3_utils smartmontools rsync rclone psmisc ffmpeg sdparm nut \
    networkmanager plasma-desktop sddm kwin dolphin \
    konsole systemsettings plasma-nm plasma-pa powerdevil \
    polkit-kde-agent zram-generator xdg-user-dirs \
    xorg-xwayland qt6-wayland cdrtools pipewire pipewire-pulse pipewire-alsa wireplumber virtiofsd edk2-ovmf

NV_VER="$(pacman --root "$TARGET" -Q nvidia-utils 2>/dev/null | awk '{print $2}' || true)"
if [[ -n "$NV_VER" && ! "$NV_VER" =~ ^(615|620)\. ]]; then
    echo "FIGYELEM: A telepített nvidia-utils verzió ($NV_VER) nem a 615-ös vagy 620-as branch — a guesthouse-daemon elutasíthatja az indulást!"
fi

# ZFS Cachefile és HostID szinkron
mkdir -p "${TARGET}/etc/zfs"
cp /etc/zfs/zpool.cache "${TARGET}/etc/zfs/zpool.cache"
cp /etc/hostid "${TARGET}/etc/hostid"
genfstab -U "$TARGET" | grep -vE '^\s*(#\s*)?(nitro|pool)(/|\s)|[[:space:]]zfs[[:space:]]' >> "${TARGET}/etc/fstab"

# Pacman NVIDIA driver-branch védelem az [options] blokkban (a ZFS kernel branch szabadon rollol)
sed -i '/^\[options\]/a IgnorePkg = nvidia-open-dkms nvidia-utils opencl-nvidia lib32-nvidia-utils' "${TARGET}/etc/pacman.conf"

# Sysctl optimális 4K ZRAM + 96 GiB ZFS L1ARC viselkedéshez + KSM tiltás + SHMEM 2 MiB THP (memfd RAM!)
mkdir -p "${TARGET}/etc/sysctl.d" "${TARGET}/etc/tmpfiles.d"
cat << 'EOF' > "${TARGET}/etc/sysctl.d/99-symbiont.conf"
vm.page-cluster = 0
vm.swappiness = 100
vm.vfs_cache_pressure = 50
vm.watermark_boost_factor = 0
vm.watermark_scale_factor = 125
EOF
cat << 'EOF' > "${TARGET}/etc/tmpfiles.d/99-symbiont-ksm.conf"
w /sys/kernel/mm/ksm/run - - - - 0
w /sys/kernel/mm/transparent_hugepage/shmem_enabled - - - - advise
EOF

# KWin VRAM-diéta (<=650 MB Host VRAM keret: blur/kontraszt/animációk tiltása)
mkdir -p "${TARGET}/etc/xdg"
cat << 'EOF' > "${TARGET}/etc/xdg/kwinrc"
[Plugins]
blurEnabled=false
contrastEnabled=false
kwin4_effect_fadeEnabled=false
kwin4_effect_scaleEnabled=false
kwin4_effect_glideEnabled=false
slideEnabled=false
EOF

# PipeWire 2.66 ms alacsony késleltetésű audió profil (128/48000)
mkdir -p "${TARGET}/etc/pipewire/pipewire.conf.d"
cat << 'EOF' > "${TARGET}/etc/pipewire/pipewire.conf.d/99-symbiont-lowlatency.conf"
context.properties = {
    default.clock.rate = 48000
    default.clock.quantum = 128
    default.clock.min-quantum = 128
    default.clock.max-quantum = 256
}
EOF

# Ring 1 I/O magok (14-15, 30-31) védelme és cgroup v2 cpuset delegálás a host démonnak
mkdir -p "${TARGET}/etc/systemd/system/user.slice.d" "${TARGET}/etc/systemd/system/user@.service.d"
cat << 'EOF' > "${TARGET}/etc/systemd/system/user.slice.d/10-symbiont-io-shield.conf"
[Slice]
AllowedCPUs=0-13,16-29
EOF

cat << 'EOF' > "${TARGET}/etc/systemd/system/user@.service.d/delegate.conf"
[Service]
Delegate=cpu cpuset io memory
EOF

mkdir -p "${TARGET}/etc/systemd/user/app.slice.d" "${TARGET}/etc/systemd/user/background.slice.d"
cat << 'EOF' > "${TARGET}/etc/systemd/user/app.slice.d/10-symbiont-compute.conf"
[Slice]
AllowedCPUs=8-13,24-29
CPUWeight=50
EOF

cat << 'EOF' > "${TARGET}/etc/systemd/user/background.slice.d/10-symbiont-compute.conf"
[Slice]
AllowedCPUs=8-13,24-29
CPUWeight=50
EOF

# MKINITCPIO: mpt3sas, nvme és nvidia Early Modules + ZFS hook
sed -i -E 's/^\s*MODULES=\((.*)\)/MODULES=(\1 mpt3sas nvme nvidia nvidia_modeset nvidia_uvm nvidia_drm)/' "${TARGET}/etc/mkinitcpio.conf"
sed -i -E 's/\bfsck\b//g' "${TARGET}/etc/mkinitcpio.conf"

if grep -E '^\s*HOOKS=.*\bsystemd\b' "${TARGET}/etc/mkinitcpio.conf"; then
    if [[ -f "${TARGET}/usr/lib/initcpio/install/sd-zfs" ]]; then
        sed -i -E 's/\bblock\b/block sd-zfs/' "${TARGET}/etc/mkinitcpio.conf"
    else
        sed -i -E 's/\bsystemd\b/udev/; s/\bblock\b/block zfs/' "${TARGET}/etc/mkinitcpio.conf"
    fi
else
    sed -i -E 's/\bblock\b/block zfs/' "${TARGET}/etc/mkinitcpio.conf"
fi

# Modprobe hardveres profilok (ZFS ARC 96 GiB, TXG 8 GiB, Queues, KVM, ZRAM, NVIDIA)
cat << 'EOF' > "${TARGET}/etc/modprobe.d/symbiont-v6.conf"
options spl spl_taskq_thread_dynamic=0

options zfs zfs_arc_max=103079215104
options zfs zfs_arc_min=17179869184
options zfs zfs_arc_sys_free=12884901888
options zfs zfs_dirty_data_max_max=8589934592
options zfs zfs_dirty_data_max=8589934592
options zfs zfs_delay_min_dirty_percent=75
options zfs zfs_txg_timeout=15
options zfs zfs_special_class_metadata_reserve_pct=20
options zfs zfetch_max_distance=67108864

options zfs zfs_vdev_sync_read_min_active=10
options zfs zfs_vdev_sync_read_max_active=32
options zfs zfs_vdev_async_read_min_active=4
options zfs zfs_vdev_async_read_max_active=32
options zfs zfs_vdev_sync_write_min_active=10
options zfs zfs_vdev_sync_write_max_active=32
options zfs zfs_vdev_async_write_min_active=4
options zfs zfs_vdev_async_write_max_active=32
options zfs zfs_vdev_max_active=64
options zfs zfs_vdev_scrub_min_active=1
options zfs zfs_vdev_scrub_max_active=4

options kvm ignore_msrs=1
options kvm_intel nested=0 ple_gap=0 ple_window=0 enable_apicv=1

options nvidia_drm modeset=1 fbdev=1
options zram num_devices=4
EOF

printf 'zram\nmsr\nvhost_vsock\n' > "${TARGET}/etc/modules-load.d/symbiont-modules.conf"
echo "KWIN_DRM_USE_MODIFIERS=1" >> "${TARGET}/etc/environment"

# 2-Tier ZRAM systemd drop-in & Udev szabály (recomp_algorithm a disksize ELŐTT, különben -EBUSY)
mkdir -p "${TARGET}/etc/udev/rules.d" "${TARGET}/etc/systemd/system/systemd-zram-setup@.service.d"
printf '\133Service\135\nExecStartPre=-/bin/sh -c '\''echo "algo=zstd priority=1" > /sys/block/%%i/recomp_algorithm'\''\n' > "${TARGET}/etc/systemd/system/systemd-zram-setup@.service.d/recomp.conf"
printf '\133zram0\135\nzram-size = 16384\ncompression-algorithm = lz4\nwriteback-device = %s-part4\nswap-priority = 32767\n\n\133zram1\135\nzram-size = 16384\ncompression-algorithm = lz4\nwriteback-device = %s-part4\nswap-priority = 32767\n' "${NVME0_BY_ID}" "${NVME1_BY_ID}" > "${TARGET}/etc/systemd/zram-generator.conf"
cat << 'EOF' > "${TARGET}/etc/udev/rules.d/99-symbiont-zram.rules"
ACTION=="add", KERNEL=="zram[23]", ATTR{disksize}=="0", ATTR{comp_algorithm}="lz4", ATTR{recomp_algorithm}="algo=zstd priority=1", ATTR{disksize}="10737418240", ATTR{queue/read_ahead_kb}="0"
EOF

echo "=== [6/7] ZFSBootMenu és Dupla Fallback EFI Telepítés ==="
mkdir -p "${TARGET}/boot/efi/EFI/ZBM"
mkdir -p "${TARGET}/boot/efi/EFI/BOOT"

curl -f -sSL "https://get.zfsbootmenu.org/efi" -o "${TARGET}/boot/efi/EFI/ZBM/VMLINUZ.EFI"
if [[ $(stat -c%s "${TARGET}/boot/efi/EFI/ZBM/VMLINUZ.EFI") -lt 10000000 ]]; then
    echo "HIBA: A letöltött ZFSBootMenu bináris érvénytelen méretű!"
    exit 1
fi

# Jingsha X99 NVRAM-felejtés védelem az 1. meghajtón
cp "${TARGET}/boot/efi/EFI/ZBM/VMLINUZ.EFI" "${TARGET}/boot/efi/EFI/BOOT/BOOTX64.EFI"

# Tükrözés a 2. NVMe EFI partíciójára is
mkdir -p /tmp/efi_mirror
mount "${NVME1_BY_ID}-part1" /tmp/efi_mirror
mkdir -p /tmp/efi_mirror/EFI/ZBM
mkdir -p /tmp/efi_mirror/EFI/BOOT
cp "${TARGET}/boot/efi/EFI/ZBM/VMLINUZ.EFI" /tmp/efi_mirror/EFI/ZBM/VMLINUZ.EFI
cp "${TARGET}/boot/efi/EFI/ZBM/VMLINUZ.EFI" /tmp/efi_mirror/EFI/BOOT/BOOTX64.EFI
umount /tmp/efi_mirror

# Chroot alapbeállítások, szolgáltatások engedélyezése és zpaqfranz AVX2 natív fordítás
arch-chroot "$TARGET" /bin/bash -e << CHROOT_EOF
echo "$HOSTNAME" > /etc/hostname
echo "en_US.UTF-8 UTF-8" >> /etc/locale.gen
locale-gen

echo "LANG=en_US.UTF-8" > /etc/locale.conf
useradd -m -U -G wheel,video,render,kvm -s /bin/zsh "${USERNAME}"
printf '%s:%s\n' "root" "${ROOT_PASS}" "${USERNAME}" "${USER_PASS}" | chpasswd

touch "/home/${USERNAME}/.zshrc"
chown "${USERNAME}:${USERNAME}" "/home/${USERNAME}/.zshrc"

echo "%wheel ALL=(ALL:ALL) ALL" > /etc/sudoers.d/wheel
chmod 0440 /etc/sudoers.d/wheel

systemctl enable NetworkManager sddm zfs.target zfs-import-cache.service zfs-mount.service

# zpaqfranz natív AVX2 fordítása közvetlenül az upstream C++ forrásból (AUR-független)
git clone --depth 1 https://github.com/fcorbelli/zpaqfranz.git /tmp/zpaqfranz
make -C /tmp/zpaqfranz ENABLE_SFTP=no && install -m 0755 /tmp/zpaqfranz/zpaqfranz /usr/local/bin/zpaqfranz
rm -rf /tmp/zpaqfranz

mkinitcpio -P

efibootmgr -c -d "${RAW_NVMES[0]}" -p 1 -L "ZFSBootMenu Primary" -l "\\EFI\\ZBM\\VMLINUZ.EFI" || true
efibootmgr -c -d "${RAW_NVMES[1]}" -p 1 -L "ZFSBootMenu Mirror" -l "\\EFI\\ZBM\\VMLINUZ.EFI" || true
CHROOT_EOF

# 64 GiB vékony Guest lemez előre allokálása (reduced hiberfil.sys 19.2 GiB kompatibilis)
truncate -s 64G "${TARGET}/nitro/vm_os/win11_ltsc.raw"
mkdir -p "${TARGET}/nitro/render_cache/export_queue"
mkdir -p "${TARGET}/nitro/creative_projects/Exports"

# Munkaterületek átadása a felhasználónak (UID 1000 : GID 1000)
chown -R 1000:1000 "${TARGET}/nitro" "${TARGET}/pool"

echo "=== [7/7] Tiszta leválasztás és Pool Export ==="
cd /
fuser -mk "$TARGET" 2>/dev/null || true
sleep 1

umount -R "${TARGET}/boot/efi" 2>/dev/null || true
umount -R "$TARGET" 2>/dev/null || true
udevadm settle
zfs unmount -a 2>/dev/null || true
zpool export -a

echo "=================================================================="
echo " A telepítés sikeresen lefutott! A gép azonnal újraindítható."
echo " Felhasználó: ${USERNAME} | Jelszó: ${USER_PASS}"
echo "=================================================================="
