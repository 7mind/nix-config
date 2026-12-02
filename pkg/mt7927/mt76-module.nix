# Out-of-tree MediaTek MT7927 (Filogic 380, internally MT6639) kernel modules.
#
# Based on jetm/mediatek-mt7927-dkms v2.18-2. Linux 7.3.7 mt76 includes
# both join-ROC fixes; carry the AP-mode patches and compatibility shims.
#
# Built against the *running* kernel's headers. Compat shims cover host
# kernels back through 7.0. Modules install into `.../updates/`, which
# depmod/modprobe prefer over the identically-named in-tree modules.
#
# Bluetooth: MT6639 is native from linux 7.1. The out-of-tree btusb/btmtk
# modules add HP EliteMini ID 0489:e156 and firmware/PM fixes, but replace
# the stack for every BT device, so they are skipped on 7.1+ (same default as
# jetm 2.18-2). Firmware for the in-tree BT driver is still the ASUS blob
# — see ./firmware.nix.
{
  lib,
  stdenv,
  fetchurl,
  kernel,
  kmodigest,
}:

let
  mt76Kver = "7.3.7";
  # The pre-7.1 Bluetooth backport still uses jetm's 7.3.5 btusb.c layout.
  bluetoothKver = "7.3.5";
  kernelSource = version: hash: fetchurl {
    url = "https://cdn.kernel.org/pub/linux/kernel/v${lib.versions.major version}.x/linux-${version}.tar.xz";
    inherit hash;
  };
  mt76Src = kernelSource mt76Kver "sha256-xMu5DBL5DVnkkyC5qwtee33gwV3Vbt5bwMgboWsw5Z0=";
  bluetoothSrc = kernelSource bluetoothKver "sha256-jyk/g9VPC3ub5Whj68Xk6nnXPlMLSuVcVyvpfvOfCZA=";

  # jetm 2.18-2: skip out-of-tree btusb/btmtk once the host has native MT6639.
  buildBluetooth = lib.versionOlder (lib.versions.majorMinor kernel.version) "7.1";
in
stdenv.mkDerivation {
  pname = "mt7927-mt76";
  # Tie the version to the kernel: extraModulePackages must be rebuilt per
  # kernel, and this keeps the store path distinct across kernel bumps.
  version = "2.18-${kernel.version}";

  src = ./.;

  nativeBuildInputs = kernel.moduleBuildDependencies ++ [ kmodigest ];

  # Apply the patches in jetm's order, from each respective subtree root.
  buildPhase = ''
    runHook preBuild

    mkdir -p build/mt76
    tar -xf ${mt76Src} --strip-components=6 -C build/mt76 \
      linux-${mt76Kver}/drivers/net/wireless/mediatek/mt76

    echo "==> Applying WiFi (mt76) patches"
    for p in patches/mt7927-wifi-*.patch; do
      echo "  $(basename "$p")"
      patch -d build/mt76 -p1 < "$p" || exit 1
    done

    ${lib.optionalString buildBluetooth ''
      mkdir -p build/bluetooth
      tar -xf ${bluetoothSrc} --strip-components=3 -C build/bluetooth \
        linux-${bluetoothKver}/drivers/bluetooth
      echo "==> Applying Bluetooth (btusb/btmtk) patches"
      for p in patches/mt6639-bt-[0-9]*.patch patches/mt6639-bt-compat-*.patch; do
        echo "  $(basename "$p")"
        patch -d build/bluetooth -p1 < "$p" || exit 1
      done
      cp bluetooth.Makefile build/bluetooth/Makefile
    ''}

    echo "==> Installing Kbuild + compat glue"
    cp mt76.Kbuild   build/mt76/Kbuild
    cp mt7921.Kbuild build/mt76/mt7921/Kbuild
    cp mt7925.Kbuild build/mt76/mt7925/Kbuild
    mkdir -p build/mt76/compat/include/linux/soc/airoha
    cp compat-airoha-offload.h \
      build/mt76/compat/include/linux/soc/airoha/airoha_offload.h

    kdir=${kernel.dev}/lib/modules/${kernel.modDirVersion}/build
    ${lib.optionalString buildBluetooth ''
      echo "==> Building bluetooth modules"
      make -C "$kdir" M="$(pwd)/build/bluetooth" modules
    ''}
    echo "==> Building mt76 modules"
    make -C "$kdir" M="$(pwd)/build/mt76" modules

    runHook postBuild
  '';

  installPhase = ''
    runHook preInstall
    instdir="$out/lib/modules/${kernel.modDirVersion}/updates"
    mkdir -p "$instdir"
    find build \( -name 'btusb.ko' -o -name 'btmtk.ko' -o -path '*mt76*.ko' \) \
      -exec cp -v {} "$instdir/" \;
    # nixpkgs' kernel signs modules at `modules_install` (cmd_sign overridden
    # to kmodigest) and the kmod aggregator concatenates the per-module
    # `*.ko.cer` certificates into modules.cer. This package installs the
    # modules manually, bypassing modinst, so sign them here explicitly.
    for ko in "$instdir"/*.ko; do
      kmodigest "$ko"
    done
    runHook postInstall
  '';

  meta = {
    description = "Out-of-tree MediaTek MT7927/MT6639 (Filogic 380) WiFi 7 + Bluetooth kernel modules";
    homepage = "https://github.com/jetm/mediatek-mt7927-dkms";
    license = lib.licenses.gpl2Only;
    platforms = [ "x86_64-linux" ];
    maintainers = [ ];
  };
}
